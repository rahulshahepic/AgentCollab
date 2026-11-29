"""OAuth authorization for individual staging administrators."""

from secrets import token_urlsafe
from time import time

from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken, TokenError, construct_redirect_uri
from mcp.shared.auth import OAuthToken
from starlette.concurrency import run_in_threadpool

from .accounts import TOKEN
from .oauth import ACCESS_SECONDS, GRANT_SECONDS, PendingConsent, StagingOAuth
from .store import StoreError

ADMIN_SCOPE = "admin"
ISSUER_PATH = "/admin-oauth"
CONSENT_PATH = "/oauth/admin-consent"


class AdminRoles:
    """Store authorization against internal principals, regardless of login provider."""

    def __init__(self, store, pilot_emails, configured_admin=""):
        self.store = store
        self.pilot_emails = frozenset(pilot_emails)
        # AGENTCOLLAB_ADMIN_EMAIL: startup re-grants it, so a revoke must not pretend to succeed.
        self.configured_admin = configured_admin.strip().lower()

    @staticmethod
    def active(db, principal):
        return bool(db.execute("SELECT 1 FROM admin_roles WHERE principal = ?", (principal,)).fetchone())

    def permits(self, db, principal):
        if not self.active(db, principal):
            return False
        account = db.execute("SELECT email FROM pilot_accounts WHERE workspace = ?", (principal,)).fetchone()
        return bool(account and account["email"] in self.pilot_emails)

    def allows(self, principal):
        with self.store.session() as db:
            return self.permits(db, principal)

    def require_replacement(self, db, principal):
        if not self.permits(db, principal):
            return
        others = db.execute("SELECT principal FROM admin_roles WHERE principal != ?", (principal,))
        if not any(self.permits(db, row["principal"]) for row in others):
            raise StoreError("Grant another admin role before removing the last administrator.")

    def set_role(self, login, enabled, *, actor=None, audit=None):
        login = login.strip().lower()
        with self.store.session(write=True) as db:
            if actor is not None and not self.permits(db, actor):
                raise StoreError("An active admin role is required.")
            account = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?", (login,)).fetchone()
            if not account or (enabled and login not in self.pilot_emails):
                raise StoreError("Choose an enrolled account.")
            if not enabled and login == self.configured_admin:
                raise StoreError("This admin is set by AGENTCOLLAB_ADMIN_EMAIL. Change that setting to remove it.")
            principal = account["workspace"]
            if enabled:
                db.execute("INSERT OR IGNORE INTO admin_roles VALUES (?)", (principal,))
                # An explicit grant outlives a later change to AGENTCOLLAB_ADMIN_EMAIL.
                db.execute("UPDATE admin_bootstrap SET from_setting = 0 WHERE principal = ?", (principal,))
            else:
                self.require_replacement(db, principal)
                self.revoke(db, principal, role=True)
            if audit:
                audit(db, "set_admin_role", principal, "granted" if enabled else "revoked")
            return principal

    @staticmethod
    def revoke(db, principal, *, role=False):
        db.execute("DELETE FROM admin_oauth_grants WHERE principal = ?", (principal,))
        db.execute("""DELETE FROM oauth_codes WHERE json_extract(data, '$.subject') = ?
                      AND json_extract(data, '$.resource') LIKE '%/admin-mcp'""", (principal,))
        if role:
            db.execute("DELETE FROM admin_roles WHERE principal = ?", (principal,))


class AdminOAuth(StagingOAuth):
    scope = ADMIN_SCOPE
    consent_path = CONSENT_PATH

    def __init__(self, store, resource, roles):
        self.roles = roles
        super().__init__(store, resource)

    def retire_old_grants(self, db):
        grants = db.execute("SELECT client_id, principal FROM admin_oauth_grants").fetchall()
        db.executemany("DELETE FROM admin_oauth_grants WHERE client_id = ?", (
            (row["client_id"],) for row in grants
            if self.registered_client(row["client_id"]) is None or not self.roles.permits(db, row["principal"])
        ))

    def approve(self, handle, principal, approved):
        digest = self.store.hash_token(handle)
        with self.store.session(write=True) as db:
            row = self.unexpired(db, "oauth_requests", digest)
            if not row:
                raise StoreError("This admin consent request has expired.")
            pending = PendingConsent.model_validate_json(row["data"])
            params = pending.params
            if params.resource != self.resource or not self.registered_client(pending.client_id):
                raise StoreError("This admin consent request has expired.")
            if not self.roles.permits(db, principal):
                raise StoreError("An active admin role is required.")
            db.execute("DELETE FROM oauth_requests WHERE digest = ?", (digest,))
            if not approved:
                return construct_redirect_uri(str(params.redirect_uri), state=params.state, error="access_denied")
            code = token_urlsafe(32)
            record = AuthorizationCode(
                code="", client_id=pending.client_id, code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri, redirect_uri_provided_explicitly=True,
                resource=self.resource, scopes=[self.scope], expires_at=time() + 90, subject=principal,
            )
            db.execute("DELETE FROM oauth_codes WHERE expires <= ?", (time(),))
            db.execute("INSERT INTO oauth_codes VALUES (?, ?, ?)",
                       (self.store.hash_token(code), record.model_dump_json(), record.expires_at))
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def exchange_authorization_code(self, client, authorization_code):
        def exchange():
            now = int(time())
            digest = self.store.hash_token(authorization_code.code)
            with self.store.session(write=True) as db:
                if not self.unexpired(db, "oauth_codes", digest) or not self.roles.permits(db, authorization_code.subject):
                    raise TokenError("invalid_grant", "Admin authorization is no longer valid.")
                db.execute("DELETE FROM oauth_codes WHERE digest = ?", (digest,))
                return self.issue(db, client.client_id, authorization_code.subject, now, now + GRANT_SECONDS)
        return await run_in_threadpool(exchange)

    def issue(self, db, client_id, principal, now, grant_expires):
        access, refresh = token_urlsafe(32), token_urlsafe(32)
        lifetime = min(ACCESS_SECONDS, grant_expires - now)
        db.execute("DELETE FROM admin_oauth_grants WHERE grant_expires <= ?", (now,))
        prior = db.execute("SELECT principal FROM admin_oauth_grants WHERE client_id = ?", (client_id,)).fetchone()
        if prior and prior["principal"] != principal:
            raise TokenError("invalid_grant", "Register a separate connection for this account.")
        db.execute("""
            INSERT INTO admin_oauth_grants VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(client_id) DO UPDATE SET access_digest = excluded.access_digest,
                refresh_digest = excluded.refresh_digest, access_expires = excluded.access_expires,
                grant_expires = excluded.grant_expires
        """, (client_id, principal, self.store.hash_token(access), self.store.hash_token(refresh),
              now + lifetime, grant_expires))
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=lifetime, scope=self.scope)

    def grant(self, db, digest, *, refresh=False):
        column = "refresh_digest" if refresh else "access_digest"
        expiry = "grant_expires" if refresh else "access_expires"
        row = db.execute(f"SELECT * FROM admin_oauth_grants WHERE {column} = ? AND {expiry} > ?",
                         (digest, time())).fetchone()
        if row and self.roles.permits(db, row["principal"]) and self.registered_client(row["client_id"]):
            return row
        return None

    async def load_access_token(self, token):
        if not TOKEN.fullmatch(token):
            return None

        def read():
            with self.store.session() as db:
                row = self.grant(db, self.store.hash_token(token))
            if row:
                return AccessToken(token=token, client_id=row["client_id"], subject=row["principal"],
                                   resource=self.resource, scopes=[self.scope], expires_at=row["access_expires"])
            return None
        return await run_in_threadpool(read)

    async def load_refresh_token(self, client, refresh_token):
        def read():
            with self.store.session() as db:
                row = self.grant(db, self.store.hash_token(refresh_token), refresh=True)
            if row and row["client_id"] == client.client_id:
                return RefreshToken(token=refresh_token, client_id=row["client_id"], subject=row["principal"],
                                    scopes=[self.scope], expires_at=row["grant_expires"])
            return None
        return await run_in_threadpool(read)

    async def exchange_refresh_token(self, client, refresh_token, scopes):
        def rotate():
            with self.store.session(write=True) as db:
                row = self.grant(db, self.store.hash_token(refresh_token.token), refresh=True)
                if not row or row["client_id"] != client.client_id:
                    raise TokenError("invalid_grant", "Refresh token is no longer valid.")
                if scopes != [self.scope]:
                    raise TokenError("invalid_scope", "Request the admin scope.")
                now = int(time())
                # Policy (owner decision, Nov 29, 2026): admin grants slide
                # exactly like agent grants (#37). A refresh extends the
                # grant to 30 days from that use; only 30 days idle expires
                # it. Role removal and token revocation still cut access
                # immediately, independent of the grant clock.
                return self.issue(db, client.client_id, row["principal"], now, now + GRANT_SECONDS)
        return await run_in_threadpool(rotate)

    async def revoke_token(self, token):
        def revoke():
            digest = self.store.hash_token(token.token)
            with self.store.session(write=True) as db:
                db.execute("""DELETE FROM admin_oauth_grants WHERE client_id = ?
                             AND (access_digest = ? OR refresh_digest = ?)""", (token.client_id, digest, digest))
        await run_in_threadpool(revoke)

    async def verify_token(self, token):
        return await self.load_access_token(token)
