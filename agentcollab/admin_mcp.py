"""Admin operations for the staging pilot, shared by the admin MCP and the /admin page."""

import re
from secrets import compare_digest
from time import time
from typing import Any

from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.auth.settings import AuthSettings
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import AnyHttpUrl

from .accounts import TOKEN, digest
from .admin_oauth import ADMIN_SCOPE, ISSUER_PATH
from .events import MAX_ATTEMPTS
from .store import StoreError
from .pilot_mail import MailUnavailable

ADMIN_PATH = "/admin-mcp"
ADMIN_METADATA = f"/.well-known/oauth-protected-resource{ADMIN_PATH}"
OPERATOR = "staging-operator"
READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False)
WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=True)
SEND = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False)
AUDIT_RETENTION = 90 * 24 * 60 * 60
DIAGNOSTIC_RETENTION = 7 * 24 * 60 * 60


class OperatorToken(TokenVerifier):
    def __init__(self, token_hash, resource):
        self.token_hash = token_hash
        self.resource = resource

    async def verify_token(self, token):
        if TOKEN.fullmatch(token) and compare_digest(digest(token), self.token_hash):
            return AccessToken(token=token, client_id=OPERATOR, subject=OPERATOR,
                               scopes=[ADMIN_SCOPE], resource=self.resource)
        return None


class PilotOperations:
    def __init__(self, pilot, mail, limits, test_account_emails):
        self.pilot = pilot
        self.mail = mail
        self.limits = limits
        self.store = pilot.store
        self.test_account_emails = frozenset(test_account_emails) & pilot.allowed_emails
        with self.store.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pilot_mail_settings (
                    id INTEGER PRIMARY KEY CHECK (id = 1), sender_address TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pilot_mail_status (
                    email TEXT NOT NULL, purpose TEXT NOT NULL, status TEXT NOT NULL,
                    updated INTEGER NOT NULL, PRIMARY KEY (email, purpose)
                );
                CREATE TABLE IF NOT EXISTS pilot_admin_audit (
                    id INTEGER PRIMARY KEY, created INTEGER NOT NULL, actor TEXT NOT NULL,
                    action TEXT NOT NULL, target TEXT NOT NULL, outcome TEXT NOT NULL
                );
            """)

    def sender_address(self):
        with self.store.session() as db:
            row = db.execute("SELECT sender_address FROM pilot_mail_settings WHERE id = 1").fetchone()
        return row["sender_address"] if row else self.mail.sender_address

    def set_sender_address(self, address, actor=None):
        domain = self.mail.sender_address.split("@", 1)[1]
        address = address.strip()
        local, _, candidate_domain = address.partition("@")
        if (candidate_domain.lower() != domain
                or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*", local)
                or len(local) > 64):
            self.record("set_sender_address", "transactional-mail", "invalid_address", actor)
            raise ToolError(f"Enter a bare sender address on {domain}.")
        normalized = f"{local}@{domain}"
        with self.store.session(write=True) as db:
            db.execute("""
                INSERT INTO pilot_mail_settings VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET sender_address = excluded.sender_address
            """, (normalized,))
            self.audit(db, "set_sender_address", normalized, "updated", actor)
        return normalized

    @staticmethod
    def audit(db, action, target, outcome, actor=None):
        """Record an admin action. The actor is the signed-in admin on the site,
        or the MCP token's subject when called from a tool."""
        if actor is None:
            token = get_access_token()
            if token is None or token.subject is None:
                raise ToolError("An admin credential is required.")
            actor = token.subject
        now = int(time())
        db.execute("DELETE FROM pilot_admin_audit WHERE created < ?", (now - AUDIT_RETENTION,))
        db.execute("INSERT INTO pilot_admin_audit (created, actor, action, target, outcome) VALUES (?, ?, ?, ?, ?)",
                   (now, actor, action, target, outcome))

    def record(self, action, target, outcome, actor=None):
        with self.store.session(write=True) as db:
            self.audit(db, action, target, outcome, actor)

    @staticmethod
    def _retained_target(db, pilot, email, generation):
        """The target a diagnostic write may use for an address, decided on
        the write transaction's own connection so the decision is atomic
        with the insert (#43). A write is stale, and its target is redacted,
        when the address was deleted under it or has since re-enrolled: the
        lifecycle (workspace, deleted_at) no longer matches the generation
        the operation started under."""
        current = pilot.deletion_state_db(db, email)
        if generation is not None and current != generation:
            return "deleted-account"
        workspace, deleted_at = current
        if deleted_at is not None and workspace is None:
            return "deleted-account"
        return email

    def mail_status(self, email, purpose, status, *, generation=None):
        with self.store.session(write=True) as db:
            if self._retained_target(db, self.pilot, email, generation) != email:
                return
            now = int(time())
            db.execute("DELETE FROM pilot_mail_status WHERE updated < ?", (now - DIAGNOSTIC_RETENTION,))
            db.execute("""
                INSERT INTO pilot_mail_status VALUES (?, ?, ?, ?)
                ON CONFLICT (email, purpose) DO UPDATE SET status = excluded.status, updated = excluded.updated
            """, (email, purpose, status, now))

    def record_for(self, action, email, outcome, actor=None, *, generation=None):
        """Audit an action against an address, resolving the retained target
        inside the audit's own write transaction (see _retained_target)."""
        with self.store.session(write=True) as db:
            target = self._retained_target(db, self.pilot, email, generation)
            self.audit(db, action, target, outcome, actor)

    def deliver(self, email, purpose, token, generation=None):
        """Share the persisted sender and safe diagnostics with browser self-service recovery.

        The generation is the account lifecycle the link request started
        under, captured by PilotAccounts.issue_link and passed with this
        request's own callback, never shared state."""
        try:
            self.mail.send_link(email, purpose, token, sender_address=self.sender_address())
        except MailUnavailable as exc:
            self.mail_status(email, purpose, exc.category, generation=generation)
            raise
        self.mail_status(email, purpose, "accepted_by_provider", generation=generation)

    def fixture_email(self, email, action, actor=None):
        email = email.strip().lower()
        if email not in self.test_account_emails:
            self.record(action, "outside_fixture_allowlist", "rejected", actor)
            raise ToolError("Only designated test accounts can be removed.")
        return email

    def send_code(self, email, purpose, actor=None):
        """Email an invitation or a sign-in link to any allowlisted address."""
        action = "send_invite" if purpose == "invite" else "send_sign_in_link"
        email = email.strip().lower()
        if email not in self.pilot.allowed_emails:
            self.record(action, "outside_allowlist", "rejected", actor)
            raise ToolError("This address is not on the staging allowlist.")
        generation = self.pilot.deletion_state(email)
        path = "/pilot/invitations" if purpose == "invite" else "/login"
        retry = self.limits.consume(path + "/email", digest(email), 1, 6)
        if retry:
            self.record_for(action, email, "rate_limited", actor, generation=generation)
            raise ToolError(f"Try again in {retry} seconds.")
        issue = self.pilot.issue_invite if purpose == "invite" else self.pilot.issue_sign_in
        try:
            token = issue(email, self.deliver)
        except MailUnavailable as exc:
            self.record_for(action, email, exc.category, actor, generation=generation)
            raise ToolError("Transactional email failed. Check the recent mail outcomes for details.") from None
        if token is None:
            self.record_for(action, email, "account_state_conflict", actor, generation=generation)
            raise ToolError("An invitation needs an address without an account; a sign-in link needs an account.")
        self.record_for(action, email, "sent", actor, generation=generation)
        return {"email": email, "purpose": purpose, "status": "sent"}

    def set_delivery_pause(self, paused, actor=None):
        self.store.set_delivery_paused(paused)
        self.record("set_delivery_pause", "delivery", "paused" if paused else "resumed", actor)
        return {"delivery_paused": paused}

    def remove_pilot_account(self, email, confirm_email, actor=None):
        """Remove any allowlisted pilot account (#45), not just test
        accounts. The caller must repeat the address as an explicit
        confirmation; the removal itself is the #43 deletion cascade."""
        action = "remove_pilot_account"
        email = email.strip().lower()
        if email not in self.pilot.allowed_emails:
            self.record(action, "outside_allowlist", "rejected", actor)
            raise ToolError("This address is not on the staging allowlist.")
        # Every outcome is audited through the lifecycle-aware path bound to
        # the state captured here, so a completed (or earlier) deletion
        # redacts the target instead of writing the address back (#43).
        generation = self.pilot.deletion_state(email)
        if confirm_email.strip().lower() != email:
            self.record_for(action, email, "confirmation_mismatch", actor, generation=generation)
            raise ToolError("Repeat the exact address as confirm_email to remove this account.")
        try:
            removed = self.pilot.delete_account(email)
        except StoreError as exc:
            self.record_for(action, email, "rejected", actor, generation=generation)
            raise ToolError(str(exc)) from exc
        self.record_for(action, email, "removed" if removed else "absent", actor,
                        generation=generation)
        return {"email": email, "removed": removed}

    def remove_account(self, email, actor=None):
        action = "remove_test_account"
        email = self.fixture_email(email, action, actor)
        with self.store.session(write=True) as db:
            try:
                removed = self.pilot.remove_fixture(db, email)
            except StoreError as exc:
                raise ToolError(str(exc)) from exc
            self.audit(db, action, email, "removed" if removed else "absent", actor)
        return {"email": email, "removed": removed}

    def set_admin_role(self, roles, login, enabled, actor):
        if not 3 <= len(login) <= 254:
            raise ToolError("Choose an enrolled account.")
        try:
            target = roles.set_role(login, enabled, actor=actor,
                                    audit=lambda db, *entry: self.audit(db, *entry, actor))
        except StoreError as exc:
            self.record("set_admin_role", "unavailable_principal", "rejected", actor)
            raise ToolError(str(exc)) from exc
        return {"principal": target, "admin": enabled}

    def snapshot(self):
        accounts = self.pilot.fixture_status(self.pilot.allowed_emails)
        with self.store.session() as db:
            admins = {row["email"] for row in db.execute(
                "SELECT a.email FROM admin_roles r JOIN pilot_accounts a ON a.workspace = r.principal")}
            status = db.execute("""
                SELECT email, purpose, status, updated FROM pilot_mail_status
                WHERE updated >= ? ORDER BY updated DESC
            """, (int(time()) - DIAGNOSTIC_RETENTION,)).fetchall()
            audit = db.execute("""
                SELECT created, actor, action, target, outcome FROM pilot_admin_audit
                WHERE created >= ? ORDER BY id DESC LIMIT 25
            """, (int(time()) - AUDIT_RETENTION,)).fetchall()
            control = db.execute("SELECT paused FROM delivery_control WHERE id = 1").fetchone()
            outbox = db.execute("""
                SELECT count(*) AS queued,
                       CAST(strftime('%s', 'now') - strftime('%s', min(m.created)) AS INTEGER) AS oldest_age
                FROM event_outbox j JOIN messages m ON m.id = j.message_id
                WHERE j.attempts < ?
            """, (MAX_ATTEMPTS,)).fetchone()
            exhausted = db.execute("SELECT count(*) FROM event_outbox WHERE attempts >= ?",
                                   (MAX_ATTEMPTS,)).fetchone()[0]
            worker = db.execute("SELECT last_error_class, last_error_at, last_success_at "
                                "FROM delivery_worker_status WHERE id = 1").fetchone()
        for row in accounts:
            row["admin"] = row["email"] in admins
            row["test_account"] = row["email"] in self.test_account_emails
        outcomes = [dict(row) for row in status if row["email"] in self.pilot.allowed_emails]
        return {
            "environment": "staging",
            "sender_address": self.sender_address(),
            "accounts": accounts,
            "metrics": {
                "allowed_accounts": len(accounts),
                "registered_accounts": sum(row["registered"] for row in accounts),
                "admins": sum(row["admin"] for row in accounts),
                "failing_mail_flows": sum(row["status"] != "accepted_by_provider" for row in outcomes),
            },
            "latest_mail_outcomes": outcomes,
            "recent_admin_actions": [dict(row) for row in audit],
            "delivery": {
                "paused": bool(control and control["paused"]),
                "queued": outbox["queued"],
                "oldest_queued_age_seconds": outbox["oldest_age"],
                "exhausted": exhausted,
                "last_worker_error": (
                    {"class": worker["last_error_class"], "at": worker["last_error_at"]}
                    if worker and worker["last_error_class"] else None
                ),
                "last_worker_success_at": worker["last_success_at"] if worker else None,
            },
        }


def create_admin_mcp(config, operations, oauth=None):
    resource = f"{config.origin}{ADMIN_PATH}"
    server = FastMCP(
        "Aigent Collab Admin",
        instructions="Administer staging accounts, invitations, admin roles and transactional mail. The /admin page offers the same actions.",
        streamable_http_path=ADMIN_PATH, stateless_http=True, json_response=True,
        max_request_body_size=16 * 1024,
        token_verifier=oauth or OperatorToken(config.admin_token_hash, resource),
        auth=AuthSettings(issuer_url=AnyHttpUrl(config.origin + ISSUER_PATH if oauth else config.origin),
                          resource_server_url=AnyHttpUrl(resource),
                          required_scopes=[ADMIN_SCOPE], validate_token_resource=True),
        transport_security=TransportSecuritySettings(
            allowed_hosts=[config.host, f"{config.host}:443"], allowed_origins=[config.origin],
        ),
    )

    @server.tool(annotations=READ)
    def get_pilot_operations() -> dict[str, Any]:
        """List allowlisted accounts (admin and test-account flags), sender, metrics, mail outcomes and admin actions."""
        return operations.snapshot()

    @server.tool(annotations=WRITE)
    def set_email_sender_address(address: str) -> dict[str, str]:
        """Set the From address for subsequent pilot invitation and sign-in email."""
        return {"sender_address": operations.set_sender_address(address)}

    @server.tool(annotations=SEND)
    def send_invite(email: str) -> dict[str, str]:
        """Send or replace an invitation for an allowlisted address that has no account yet."""
        return operations.send_code(email, "invite")

    @server.tool(annotations=SEND)
    def send_sign_in_link(email: str) -> dict[str, str]:
        """Send or replace a one-time sign-in link for an existing account."""
        return operations.send_code(email, "signin")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False))
    def remove_test_account(email: str) -> dict[str, Any]:
        """Remove a synthetic account and its workspace data and revoke all related credentials."""
        return operations.remove_account(email)

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False))
    def remove_pilot_account(email: str, confirm_email: str) -> dict[str, Any]:
        """Remove any allowlisted pilot account and purge its workspace. Repeat the address as confirm_email."""
        return operations.remove_pilot_account(email, confirm_email)

    @server.tool(annotations=WRITE)
    def set_delivery_pause(paused: bool) -> dict[str, Any]:
        """Pause or resume all push delivery. Queued events are held, not dropped."""
        return operations.set_delivery_pause(paused)

    if oauth:
        @server.tool(annotations=WRITE)
        def set_admin_role(login: str, enabled: bool) -> dict[str, Any]:
            """Grant or revoke admin access for an enrolled account by its current login."""
            return operations.set_admin_role(oauth.roles, login, enabled, get_access_token().subject)

    return server
