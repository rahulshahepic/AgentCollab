"""Persistent owner-approved grants for the MCP SDK's OAuth server."""

import json
import re
from base64 import b64decode, urlsafe_b64decode, urlsafe_b64encode
from hmac import compare_digest, digest as hmac_digest
from secrets import token_bytes, token_urlsafe
from time import time
from urllib.parse import parse_qsl, quote_plus, unquote

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import BaseModel
from starlette.concurrency import run_in_threadpool

from .staging import STAGING_WORKSPACE
from .store import StoreError

SCOPE = "message"
ACCESS_SECONDS = 15 * 60
GRANT_SECONDS = 30 * 24 * 60 * 60
# A host whose refresh response is lost, or that races two refreshes, may
# retry with the token it already spent. For this long after rotation that
# retry returns the same replacement pair; later reuse fails.
REFRESH_GRACE_SECONDS = 60
# The staging boundary rejects token requests over 8 KiB. This middleware
# sits in front of it, so it enforces the same limit while reading instead
# of buffering an unbounded body first.
MAX_FORM_BODY_BYTES = 8192
CHATGPT_REDIRECT = re.compile(
    r"https://chatgpt\.com/(?:connector_platform_oauth_redirect|connector/oauth/[A-Za-z0-9_-]{1,128})"
)
CHATGPT_EVENT_CALLBACK_HOST = "connectors.api.openai.com"
EXACT_REDIRECT_PROVIDERS = {
    "https://agent.meta.ai/api/hatch/oauth/callback": "muse",
    "https://claude.ai/api/mcp/auth_callback": "claude",
}


class BasicClientIdMiddleware:
    """Copy Basic-auth credentials into the form for the SDK OAuth handlers.

    The MCP SDK's client authenticator requires client_id in the form body
    and raises "Missing client_id" before it reads the Authorization header,
    and its token and revocation request models require both client_id and
    client_secret as form fields. A client_secret_basic client follows
    RFC 6749 section 2.3.1 and sends both only in that header, so it could
    never exchange a code, refresh or revoke. For the token and revocation
    paths, copy each credential from a well-formed Basic header into the
    form when the body carries none. Authentication is unchanged: the SDK
    still verifies the secret against the registered client.

    Normalization is restricted to the client the request names. The
    resolver for a path returns the client that path's issuer registered,
    and credentials are copied only when that client registered
    client_secret_basic, so a client registered for another method is
    never translated into it. The SDK also reads a Basic header natively
    once a form client_id names the client, so a header the middleware
    cannot normalize, because the client registered another method, is
    unknown, or its credentials conflict with the body's, is refused with
    invalid_client instead of being passed through.

    The body is read only up to the staging boundary's 8 KiB token-request
    limit: a request past the limit is refused with 413 as soon as the
    limit is crossed, without reading or parsing the rest.
    """

    def __init__(self, app, paths, resolvers=None):
        self.app = app
        self.paths = frozenset(paths)
        self.resolvers = resolvers or {}

    async def __call__(self, scope, receive, send):
        if (scope["type"] != "http" or scope["method"] != "POST"
                or scope["path"] not in self.paths
                or not self._form_content(scope)):
            await self.app(scope, receive, send)
            return
        body = b""
        while True:
            message = await receive()
            if message["type"] != "http.request":
                await self.app(scope, self._replay(message), send)
                return
            body += message.get("body", b"")
            if len(body) > MAX_FORM_BODY_BYTES:
                payload = b"Request too large"
                await send({"type": "http.response.start", "status": 413, "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(payload)).encode()),
                ]})
                await send({"type": "http.response.body", "body": payload})
                return
            if not message.get("more_body"):
                break
        credentials = self._header_credentials(scope, body)
        if credentials is None:
            payload = b'{"error": "invalid_client"}'
            await send({"type": "http.response.start", "status": 401, "headers": [
                (b"content-type", b"application/json"), (b"content-length", str(len(payload)).encode()),
            ]})
            await send({"type": "http.response.body", "body": payload})
            return
        if credentials:
            additions = b"&".join(
                name.encode() + b"=" + quote_plus(value).encode() for name, value in credentials.items()
            )
            body += (b"&" if body else b"") + additions
            scope = {**scope, "headers": [
                (name, value) for name, value in scope["headers"] if name != b"content-length"
            ] + [(b"content-length", str(len(body)).encode())]}
        await self.app(scope, self._replay({"type": "http.request", "body": body}), send)

    @staticmethod
    def _replay(message):
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                return {"type": "http.request", "body": b""}
            sent = True
            return message

        return receive

    @staticmethod
    def _form_content(scope):
        headers = {name.decode("latin-1"): value.decode("latin-1") for name, value in scope["headers"]}
        return headers.get("content-type", "").startswith("application/x-www-form-urlencoded")

    def _header_credentials(self, scope, body):
        form = {}
        for name, value in parse_qsl(body.decode("utf-8", "replace")):
            form.setdefault(name, value)
        headers = {name: value for name, value in scope["headers"]}
        authorization = headers.get(b"authorization", b"").decode("latin-1")
        if authorization[:6].lower() != "basic ":
            return {}
        try:
            decoded = b64decode(authorization[6:], validate=True).decode("utf-8")
        except ValueError:
            return {}
        client_id, separator, client_secret = decoded.partition(":")
        if not separator:
            return {}
        header = {"client_id": unquote(client_id), "client_secret": unquote(client_secret)}
        for name in ("client_id", "client_secret"):
            if form.get(name) and header[name] and form[name] != header[name]:
                return None
        effective_id = form.get("client_id") or header["client_id"]
        if not effective_id:
            return {}
        resolver = self.resolvers.get(scope["path"])
        if resolver is not None:
            client = resolver(effective_id)
            if client is None or client.token_endpoint_auth_method != "client_secret_basic":
                return None
        return {name: header[name] for name in ("client_id", "client_secret")
                if not form.get(name) and header[name]}


def redirect_provider(uri):
    if CHATGPT_REDIRECT.fullmatch(uri):
        return "chatgpt"
    return EXACT_REDIRECT_PROVIDERS.get(uri)


class AgentRefresh(RefreshToken):
    agent_id: str


class PendingConsent(BaseModel):
    client_id: str
    params: AuthorizationParams


class StagingOAuth:
    scope = SCOPE
    consent_path = "/oauth/consent"

    def __init__(self, store, resource, pilot=None):
        self.store = store
        self.resource = resource
        self.pilot = pilot
        with store.session(write=True) as db:
            db.execute("INSERT OR IGNORE INTO oauth_issuer (id, signing_key) VALUES (1, ?)", (token_bytes(32),))
            self.signing_key = db.execute("SELECT signing_key FROM oauth_issuer WHERE id = 1").fetchone()[0]
            self.retire_old_grants(db)

    def retire_old_grants(self, db):
        # Client IDs are signed for the issuing resource, including on older databases.
        # Deleting old-origin grants also removes their subscriptions and queued events.
        grants = db.execute("SELECT client_id FROM oauth_grants").fetchall()
        db.executemany("DELETE FROM oauth_grants WHERE client_id = ?", (
            (row["client_id"],) for row in grants if self.registered_client(row["client_id"]) is None
        ))
    def sign(self, purpose, value):
        message = f"{self.resource} {purpose} {value}".encode()
        return urlsafe_b64encode(hmac_digest(self.signing_key, message, "sha256")).decode().rstrip("=")

    async def get_client(self, client_id):
        return self.registered_client(client_id)

    def registered_client(self, client_id):
        if len(client_id) > 1024:
            return None
        payload, _, signature = client_id.partition(".")
        if not signature.isascii() or not compare_digest(signature, self.sign("client", payload)):
            return None
        redirects, method, issued_at, _ = json.loads(urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        return OAuthClientInformationFull(
            client_id=client_id, client_id_issued_at=issued_at, redirect_uris=redirects,
            token_endpoint_auth_method=method,
            client_secret=None if method == "none" else self.sign("secret", client_id),
            grant_types=["authorization_code", "refresh_token"], response_types=["code"], scope=self.scope,
        )

    async def register_client(self, client):
        redirects = [str(uri) for uri in client.redirect_uris or []]
        providers = {redirect_provider(uri) for uri in redirects}
        if not redirects or len(redirects) > 2 or None in providers or len(providers) != 1:
            raise RegistrationError("invalid_redirect_uri", "Use a supported callback for one provider.")
        method = client.token_endpoint_auth_method
        if method not in {"none", "client_secret_post", "client_secret_basic"}:
            raise RegistrationError("invalid_client_metadata", "Unsupported client authentication method.")

        # Registration has no durable cost. Only the owner's authorization can create a grant.
        payload = json.dumps([redirects, method, client.client_id_issued_at, token_urlsafe(16)], separators=(",", ":"))
        encoded = urlsafe_b64encode(payload.encode()).decode().rstrip("=")
        client.client_id = f"{encoded}.{self.sign('client', encoded)}"
        if method != "none":
            client.client_secret = self.sign("secret", client.client_id)

    async def authorize(self, client, params):
        if (params.resource != self.resource or params.scopes not in (None, [self.scope])
                or not params.redirect_uri_provided_explicitly
                or not re.fullmatch(r"[A-Za-z0-9_-]{43}", params.code_challenge)):
            raise AuthorizeError("invalid_request", f"Request the {self.scope} scope with S256 for this MCP endpoint.")
        pending = PendingConsent(client_id=client.client_id, params=params)
        handle = token_urlsafe(32)
        await run_in_threadpool(self.save_pending, handle, pending)
        return f"{self.consent_path}?request={handle}"

    def save_pending(self, handle, pending):
        now = time()
        with self.store.session(write=True) as db:
            db.execute("DELETE FROM oauth_requests WHERE expires <= ?", (now,))
            db.execute("INSERT INTO oauth_requests VALUES (?, ?, ?)",
                       (self.store.hash_token(handle), pending.model_dump_json(), now + 300))

    @staticmethod
    def unexpired(db, table, digest):
        # Table names are fixed at each internal call site.
        return db.execute(f"SELECT data FROM {table} WHERE digest = ? AND expires > ?", (digest, time())).fetchone()

    def pending(self, handle):
        with self.store.session() as db:
            row = self.unexpired(db, "oauth_requests", self.store.hash_token(handle))
        if row:
            pending = PendingConsent.model_validate_json(row["data"])
            if pending.params.resource == self.resource and self.registered_client(pending.client_id):
                return pending
        return None

    def compatible_agent(self, db, agent, provider):
        if agent["provider"] not in ("", "other", provider):
            return False
        grants = db.execute(
            "SELECT client_id FROM oauth_grants WHERE agent_id = ? AND grant_expires > ?",
            (agent["id"], time()),
        )
        for grant in grants:
            client = self.registered_client(grant["client_id"])
            if client is None or {redirect_provider(str(uri)) for uri in client.redirect_uris} != {provider}:
                return False
        return True

    def compatible_agents(self, workspace, provider):
        agents = self.store.list_agents(workspace)
        with self.store.session() as db:
            return [agent for agent in agents if self.compatible_agent(db, agent, provider)]

    def permits_workspace(self, db, workspace):
        return workspace == STAGING_WORKSPACE or (self.pilot is not None and self.pilot.permits_workspace(db, workspace))

    def consent(self, handle, agent_id, approved, name="", *, workspace=STAGING_WORKSPACE):
        digest = self.store.hash_token(handle)
        with self.store.session(write=True) as db:
            row = self.unexpired(db, "oauth_requests", digest)
            if not row:
                raise StoreError("This consent request has expired. Reconnect from your agent provider.")
            pending = PendingConsent.model_validate_json(row["data"])
            params = pending.params
            if params.resource != self.resource or self.registered_client(pending.client_id) is None:
                raise StoreError("This consent request has expired. Reconnect from your agent provider.")
            db.execute("DELETE FROM oauth_requests WHERE digest = ?", (digest,))
            if not approved:
                return construct_redirect_uri(str(params.redirect_uri), state=params.state, error="access_denied")
            if not self.permits_workspace(db, workspace):
                raise StoreError("This workspace is unavailable.")
            provider = redirect_provider(str(params.redirect_uri))
            if provider is None:
                raise StoreError("This OAuth callback is unavailable.")
            if agent_id and name.strip():
                raise StoreError("Choose an existing agent or name a new one.")
            if agent_id:
                agent = self.store.active_agent(db, workspace, agent_id)
                if not self.compatible_agent(db, agent, provider):
                    raise StoreError("Choose an agent for this provider.")
                db.execute("UPDATE agents SET provider = ? WHERE id = ?", (provider, agent_id))
            else:
                agent_id = self.store.insert_agent(db, workspace, name, provider)
            code = token_urlsafe(32)
            now = time()
            record = AuthorizationCode(
                code="", client_id=pending.client_id, code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=True,
                resource=self.resource, scopes=[SCOPE], expires_at=now + 90, subject=agent_id,
            )
            db.execute("DELETE FROM oauth_codes WHERE expires <= ?", (now,))
            db.execute("INSERT INTO oauth_codes VALUES (?, ?, ?)",
                       (self.store.hash_token(code), record.model_dump_json(), record.expires_at))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client, code):
        def read():
            with self.store.session() as db:
                row = self.unexpired(db, "oauth_codes", self.store.hash_token(code))
            if row:
                record = AuthorizationCode.model_validate_json(row["data"])
                if record.client_id == client.client_id and record.resource == self.resource:
                    return record.model_copy(update={"code": code})
            return None
        return await run_in_threadpool(read)

    async def exchange_authorization_code(self, client, authorization_code):
        def exchange():
            digest = self.store.hash_token(authorization_code.code)
            now = int(time())
            try:
                with self.store.session(write=True) as db:
                    if not self.unexpired(db, "oauth_codes", digest):
                        raise StoreError("Authorization code is no longer valid.")
                    agent = db.execute("SELECT * FROM agents WHERE id = ? AND disconnected = 0",
                                       (authorization_code.subject,)).fetchone()
                    if agent is None or not self.permits_workspace(db, agent["workspace"]):
                        raise StoreError("Agent is no longer available.")
                    provider = redirect_provider(str(authorization_code.redirect_uri))
                    if provider is None or not self.compatible_agent(db, agent, provider):
                        raise StoreError("Agent is no longer available for this provider.")
                    db.execute("DELETE FROM oauth_codes WHERE digest = ?", (digest,))
                    db.execute("DELETE FROM oauth_grants WHERE grant_expires <= ?", (now,))
                    if agent["provider"] != provider:
                        db.execute("UPDATE agents SET provider = ? WHERE id = ?", (provider, agent["id"]))
                    return self.issue(db, client.client_id, agent["id"], now, now + GRANT_SECONDS)
            except StoreError as exc:
                raise TokenError("invalid_grant", str(exc)) from exc
        return await run_in_threadpool(exchange)

    def issue(self, db, client_id, agent_id, now, grant_expires, *, previous_refresh=None, previous_expires=0,
              tokens=None):
        previous = db.execute("""SELECT a.workspace FROM oauth_grants g JOIN agents a ON a.id = g.agent_id
                                WHERE g.client_id = ?""", (client_id,)).fetchone()
        current = db.execute("SELECT workspace FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if previous and previous["workspace"] != current["workspace"]:
            raise TokenError("invalid_grant", "Reconnect with a separate provider registration for this workspace.")
        db.execute("DELETE FROM event_subscriptions WHERE client_id = ? AND agent_id != ?", (client_id, agent_id))
        access, refresh = tokens or (token_urlsafe(32), token_urlsafe(32))
        lifetime = min(ACCESS_SECONDS, grant_expires - now)
        db.execute("""
            INSERT INTO oauth_grants (client_id, agent_id, access_digest, refresh_digest, access_expires,
                                      grant_expires, previous_refresh_digest, previous_refresh_expires)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET
                agent_id = excluded.agent_id, access_digest = excluded.access_digest,
                refresh_digest = excluded.refresh_digest, access_expires = excluded.access_expires,
                grant_expires = excluded.grant_expires,
                previous_refresh_digest = excluded.previous_refresh_digest,
                previous_refresh_expires = excluded.previous_refresh_expires
        """, (client_id, agent_id, self.store.hash_token(access), self.store.hash_token(refresh),
              now + lifetime, grant_expires, previous_refresh, previous_expires))
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=lifetime, scope=SCOPE)

    def grant(self, db, digest, *, refresh=False):
        now = time()
        if refresh:
            match = ("(g.refresh_digest = ? OR (g.previous_refresh_digest = ? AND g.previous_refresh_expires > ?))"
                     " AND g.grant_expires > ?")
            parameters = (digest, digest, now, now)
        else:
            match, parameters = "g.access_digest = ? AND g.access_expires > ?", (digest, now)
        row = db.execute(f"""
            SELECT g.*, a.workspace FROM oauth_grants g JOIN agents a ON a.id = g.agent_id
            WHERE {match} AND a.disconnected = 0
        """, parameters).fetchone()
        if row and self.permits_workspace(db, row["workspace"]) and self.registered_client(row["client_id"]) is not None:
            return row
        return None

    async def load_access_token(self, token):
        def read():
            with self.store.session() as db:
                row = self.grant(db, self.store.hash_token(token))
            if row:
                return AccessToken(
                    token=token, client_id=row["client_id"], subject=row["workspace"], resource=self.resource,
                    scopes=[SCOPE], expires_at=row["access_expires"], claims={"agent_id": row["agent_id"]},
                )
            # The private pilot still accepts its separate agent-scoped smoke test credentials.
            identity = self.store.identity(token)
            if identity is not None:
                with self.store.session() as db:
                    if self.permits_workspace(db, identity[1]):
                        return AccessToken(token=token, client_id=identity[0], subject=identity[1],
                                           resource=self.resource, scopes=[SCOPE])
            return None
        return await run_in_threadpool(read)

    async def load_refresh_token(self, client, refresh_token):
        def read():
            with self.store.session() as db:
                row = self.grant(db, self.store.hash_token(refresh_token), refresh=True)
            if row and row["client_id"] == client.client_id:
                return AgentRefresh(
                    token=refresh_token, client_id=row["client_id"], subject=row["workspace"],
                    resource=self.resource, scopes=[SCOPE], expires_at=row["grant_expires"], agent_id=row["agent_id"],
                )
            return None
        return await run_in_threadpool(read)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        def rotate():
            now = int(time())
            with self.store.session(write=True) as db:
                row = self.grant(db, self.store.hash_token(refresh_token.token), refresh=True)
                if not row or row["client_id"] != client.client_id:
                    raise TokenError("invalid_grant", "Refresh token is no longer valid.")
                if scopes != [SCOPE]:
                    raise TokenError("invalid_scope", "Request the message scope.")
                digest = self.store.hash_token(refresh_token.token)
                # The replacement pair is derived from the spent token with the
                # issuer key, so a retry can return exactly the same pair.
                replacement = (self.sign("rotated-access", refresh_token.token),
                               self.sign("rotated-refresh", refresh_token.token))
                if digest == row["refresh_digest"]:
                    # The grant slides on use (#37): an active agent keeps its
                    # connection; only 30 days without a refresh expires it.
                    return self.issue(db, client.client_id, row["agent_id"], now, now + GRANT_SECONDS,
                                      previous_refresh=digest, previous_expires=now + REFRESH_GRACE_SECONDS,
                                      tokens=replacement)
                # A retry inside the grace window: only valid while the grant
                # still holds this token's replacement. Nothing is written.
                if (row["refresh_digest"] != self.store.hash_token(replacement[1])
                        or row["access_digest"] != self.store.hash_token(replacement[0])):
                    raise TokenError("invalid_grant", "Refresh token is no longer valid.")
                return OAuthToken(access_token=replacement[0], refresh_token=replacement[1],
                                  expires_in=max(1, row["access_expires"] - now), scope=SCOPE)
        return await run_in_threadpool(rotate)

    async def revoke_token(self, token):
        def revoke():
            digest = self.store.hash_token(token.token)
            with self.store.session(write=True) as db:
                db.execute("""DELETE FROM oauth_grants WHERE client_id = ?
                             AND (access_digest = ? OR refresh_digest = ? OR previous_refresh_digest = ?)""",
                           (token.client_id, digest, digest, digest))
        await run_in_threadpool(revoke)
