"""Configuration and browser authentication for the private Railway pilot."""

import re
from base64 import b64decode
from binascii import Error
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import parse_qs, urlencode

from contextvars import ContextVar

from cryptography.fernet import Fernet
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers
from starlette.requests import Request
from starlette.responses import JSONResponse, PlainTextResponse, RedirectResponse

from .accounts import SESSION_COOKIE, return_path
from .connector_docs import CONNECTOR_DOC_PATHS

STAGING_WORKSPACE = "railway-staging"
# Extra main-navigation items for the signed-in account: Settings, and Admin for admins.
ACCOUNT_NAV = ContextVar("account_nav", default=())
# Signed-out account pages (sign-in, invitation) show no main navigation.
SIGNED_OUT = ContextVar("signed_out", default=False)
RAILWAY_HEALTH_HOST = "healthcheck.railway.app"
DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
EMAIL = re.compile(r"[^\s@,]{1,64}@[a-z0-9.-]{1,190}\.[a-z]{2,}")
DNS_HOST = re.compile(rf"(?:{DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?")
PUBLIC_PATHS = {
    *CONNECTOR_DOC_PATHS, "/health", "/mcp", "/.well-known/oauth-protected-resource/mcp",
    "/.well-known/oauth-authorization-server", "/register", "/token", "/revoke",
    "/auth/google/login", "/auth/google/callback",
}
# Signed-out pages of the single sign-in flow.
SIGN_IN_PATHS = {"/login", "/login/code", "/pilot/invite", "/pilot/login", "/static/app.css", "/static/signin.js"}


@dataclass(frozen=True)
class StagingConfig:
    origin: str
    port: int
    database: Path
    owner_password_hash: str = field(repr=False)
    local_accounts: bool = False
    event_key: str = field(default="", repr=False)
    event_discovery_only: bool = False
    trust_railway_edge: bool = False
    pilot_emails: tuple[str, ...] = ()
    resend_api_key: str = field(default="", repr=False)
    admin_token_hash: str = field(default="", repr=False)
    test_account_emails: tuple[str, ...] = ()
    admin_oauth: bool = False
    google_client_id: str = ""
    google_client_secret: str = field(default="", repr=False)
    admin_email: str = ""

    @property
    def google_sign_in(self):
        return bool(self.google_client_id and self.google_client_secret)

    @property
    def host(self):
        return self.origin.removeprefix("https://")

    def browser_peer(self, request):
        if self.trust_railway_edge:
            addresses = request.headers.getlist("x-real-ip")
            if len(addresses) == 1 and "%" not in addresses[0]:
                try:
                    return str(ip_address(addresses[0]))
                except ValueError:
                    pass
        return request.client.host if request.client and request.client.host else "unknown"

    @classmethod
    def from_environment(cls, env):
        public_domain = env.get("RAILWAY_PUBLIC_DOMAIN", "")
        origin = env.get("AGENTCOLLAB_STAGING_ORIGIN")
        if origin is None:
            if not re.fullmatch(rf"{DNS_LABEL}\.up\.railway\.app", public_domain):
                raise ValueError("A generated Railway HTTPS domain is required.")
            origin = f"https://{public_domain}"
        else:
            host = origin.removeprefix("https://")
            if (not origin.startswith("https://") or len(host) > 253
                    or not DNS_HOST.fullmatch(host) or host == RAILWAY_HEALTH_HOST):
                raise ValueError("AGENTCOLLAB_STAGING_ORIGIN must be an HTTPS origin with an exact DNS hostname.")
        try:
            port = int(env.get("PORT", ""))
        except ValueError:
            port = 0
        if not 1 <= port <= 65535:
            raise ValueError("Railway must provide a valid PORT.")
        volume = Path(env.get("RAILWAY_VOLUME_MOUNT_PATH", ""))
        if not volume.is_absolute() or volume == Path("/") or not volume.is_dir():
            raise ValueError("Attach a persistent Railway volume before starting staging.")
        if env.get("RAILWAY_ENVIRONMENT_NAME") != "staging":
            raise ValueError("This entry point requires the Railway staging environment.")
        password_hash = env.get("AGENTCOLLAB_OWNER_PASSWORD_SHA256", "")
        # The retired owner setup code (AGENTCOLLAB_OWNER_SETUP_*) is ignored.
        local_accounts = env.get("AGENTCOLLAB_LOCAL_ACCOUNTS") == "1"
        if not local_accounts and not re.fullmatch(r"[a-f0-9]{64}", password_hash):
            raise ValueError("Configure the SHA-256 hash of a randomly generated owner password.")
        event_key = env.get("AGENTCOLLAB_EVENT_ENCRYPTION_KEY", "")
        event_discovery_only = env.get("AGENTCOLLAB_EVENT_DISCOVERY_ONLY") == "1"
        if event_key:
            try:
                Fernet(event_key)
            except (ValueError, Error) as exc:
                raise ValueError("Configure a Fernet key for MCP Events signing secrets.") from exc
        pilot_emails = tuple(dict.fromkeys(email.strip().lower() for email in
            env.get("AGENTCOLLAB_PILOT_EMAILS", "").split(",") if email.strip()))
        resend_api_key = env.get("AGENTCOLLAB_PILOT_RESEND_KEY", "")
        admin_email = env.get("AGENTCOLLAB_ADMIN_EMAIL", "").strip().lower()
        pilot_emails = tuple(email for email in pilot_emails if email != admin_email)
        if pilot_emails and (not local_accounts or not resend_api_key or len(pilot_emails) > 3
                             or any(not EMAIL.fullmatch(email) for email in pilot_emails)):
            raise ValueError("Configure local accounts, a pilot sending key, and up to three valid pilot emails.")
        if admin_email and (not local_accounts or not resend_api_key or not EMAIL.fullmatch(admin_email)):
            raise ValueError("The admin email needs local accounts, a sending key, and a valid address.")
        google_client_id = env.get("AGENTCOLLAB_GOOGLE_CLIENT_ID", "")
        google_client_secret = env.get("AGENTCOLLAB_GOOGLE_CLIENT_SECRET", "")
        if bool(google_client_id) != bool(google_client_secret):
            raise ValueError("Configure both the Google client ID and its secret, or neither.")
        if google_client_id and (not google_client_id.endswith(".apps.googleusercontent.com")
                                 or len(google_client_id) > 128 or len(google_client_secret) > 256):
            raise ValueError("Configure a valid Google OAuth client ID and secret.")
        admin_oauth = env.get("AGENTCOLLAB_ADMIN_OAUTH") == "1"
        admin_token_hash = "" if admin_oauth else env.get("AGENTCOLLAB_ADMIN_TOKEN_SHA256", "")
        test_account_emails = tuple(dict.fromkeys(email.strip().lower() for email in
            env.get("AGENTCOLLAB_TEST_ACCOUNT_EMAILS", "").split(",") if email.strip()))
        if not set(test_account_emails).issubset(pilot_emails):
            raise ValueError("Test account addresses must be explicitly listed in the staging pilot allowlist.")
        if (admin_oauth or admin_token_hash) and not test_account_emails:
            raise ValueError("Admin MCP requires explicitly designated test accounts.")
        if admin_token_hash and not re.fullmatch(r"[a-f0-9]{64}", admin_token_hash):
            raise ValueError("Admin MCP requires explicitly designated test accounts and a SHA-256 operator token digest.")
        # The public HTTP edge overwrites X-Real-IP. A public TCP proxy bypasses
        # that edge. Private staging peers are trusted under the deployment contract.
        trust_railway_edge = bool(DNS_HOST.fullmatch(public_domain)) and not (
            env.get("RAILWAY_TCP_PROXY_DOMAIN") or env.get("RAILWAY_TCP_PROXY_PORT")
        )
        return cls(origin, port, volume / "agentcollab-staging.sqlite3", password_hash,
                   local_accounts, event_key, event_discovery_only,
                   trust_railway_edge=trust_railway_edge, pilot_emails=pilot_emails,
                   resend_api_key=resend_api_key, admin_token_hash=admin_token_hash,
                   test_account_emails=test_account_emails, admin_oauth=admin_oauth,
                   google_client_id=google_client_id, google_client_secret=google_client_secret,
                   admin_email=admin_email)

    def allows(self, authorization):
        scheme, _, encoded = authorization.partition(" ")
        if scheme.lower() != "basic" or len(encoded) > 256:
            return False
        try:
            username, _, password = b64decode(encoded, validate=True).partition(b":")
        except (ValueError, Error):
            return False
        valid_password = compare_digest(sha256(password).hexdigest(), self.owner_password_hash)
        return username == b"owner" and len(password) >= 32 and valid_password


class StagingBoundary:
    """Require a signed-in account on web routes and leave MCP auth to the MCP SDK."""

    def __init__(self, app, config, accounts, admin_paths=(), roles=None):
        self.app = app
        self.config = config
        self.accounts = accounts
        self.admin_paths = admin_paths
        self.roles = roles

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        headers = Headers(scope=scope)
        if headers.get("host", "").split(":")[0] == RAILWAY_HEALTH_HOST and path != "/health":
            response = PlainTextResponse("Not found", status_code=404)
        elif (path == "/token" or (self.config.admin_oauth and path == "/admin-oauth/token")) and scope["method"] == "POST":
            resource_path = "/mcp" if path == "/token" else "/admin-mcp"
            await self.exchange(scope, headers, receive, send, resource_path)
            return
        elif path in PUBLIC_PATHS or path in self.admin_paths or (self.accounts and path in SIGN_IN_PATHS):
            signed_out = SIGNED_OUT.set(bool(self.accounts) and path in SIGN_IN_PATHS)
            try:
                await self.app(scope, receive, send)
            finally:
                SIGNED_OUT.reset(signed_out)
            return
        elif self.accounts:
            request = Request(scope)
            workspace = await run_in_threadpool(self.accounts.workspace, request.cookies.get(SESSION_COOKIE, ""))
            if workspace:
                request.state.workspace = workspace
                request.state.principal = workspace
                request.state.admin = bool(self.roles) and await run_in_threadpool(self.roles.allows, workspace)
                nav = ACCOUNT_NAV.set((("/settings", "Settings"),)
                                      + ((("/admin", "Admin"),) if request.state.admin else ()))
                try:
                    await self.app(scope, receive, send)
                finally:
                    ACCOUNT_NAV.reset(nav)
                return
            if scope["method"] in {"GET", "HEAD"}:
                destination = return_path(request.url.path + ("?" + request.url.query if request.url.query else ""))
                response = RedirectResponse("/login?" + urlencode({"next": destination}), status_code=303,
                                            headers={"Cache-Control": "no-store"})
            else:
                response = PlainTextResponse("Sign in first", status_code=401, headers={"Cache-Control": "no-store"})
        elif self.config.allows(headers.get("authorization", "")):
            await self.app(scope, receive, send)
            return
        else:
            response = PlainTextResponse("Owner sign-in required", status_code=401, headers={
                "WWW-Authenticate": 'Basic realm="Aigent Collab staging"',
                "Cache-Control": "no-store",
            })
        await response(scope, receive, send)

    async def exchange(self, scope, headers, receive, send, resource_path):
        # The current MCP SDK does not validate RFC 8707's token-request resource.
        content = bytearray()
        while True:
            event = await receive()
            if event["type"] == "http.disconnect":
                return
            content.extend(event.get("body", b""))
            if len(content) > 8192:
                response = PlainTextResponse("Request too large", status_code=413)
                await response(scope, receive, send)
                return
            if not event.get("more_body"):
                break
        try:
            fields = parse_qs(content.decode(), keep_blank_values=True, max_num_fields=16)
        except ValueError:
            fields = {}
        content_type = headers.get("content-type", "").partition(";")[0].strip().lower()
        if content_type != "application/x-www-form-urlencoded" or fields.get("resource") != [
            f"{self.config.origin}{resource_path}"
        ]:
            response = JSONResponse({"error": "invalid_target"}, status_code=400, headers={"Cache-Control": "no-store"})
            await response(scope, receive, send)
            return

        async def replay():
            return {"type": "http.request", "body": bytes(content), "more_body": False}

        await self.app(scope, replay, send)
