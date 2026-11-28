"""Operator-only MCP tools for the disposable staging pilot."""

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

    def set_sender_address(self, address):
        domain = self.mail.sender_address.split("@", 1)[1]
        address = address.strip()
        local, _, candidate_domain = address.partition("@")
        if (candidate_domain.lower() != domain
                or not re.fullmatch(r"[A-Za-z0-9_+-]+(?:\.[A-Za-z0-9_+-]+)*", local)
                or len(local) > 64):
            self.record("set_sender_address", "transactional-mail", "invalid_address")
            raise ToolError(f"Enter a bare sender address on {domain}.")
        normalized = f"{local}@{domain}"
        with self.store.session(write=True) as db:
            db.execute("""
                INSERT INTO pilot_mail_settings VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET sender_address = excluded.sender_address
            """, (normalized,))
            self.audit(db, "set_sender_address", normalized, "updated")
        return normalized

    @staticmethod
    def audit(db, action, target, outcome):
        token = get_access_token()
        if token is None or token.subject is None:
            raise ToolError("An admin credential is required.")
        now = int(time())
        db.execute("DELETE FROM pilot_admin_audit WHERE created < ?", (now - AUDIT_RETENTION,))
        db.execute("INSERT INTO pilot_admin_audit (created, actor, action, target, outcome) VALUES (?, ?, ?, ?, ?)",
                   (now, token.subject, action, target, outcome))

    def record(self, action, target, outcome):
        with self.store.session(write=True) as db:
            self.audit(db, action, target, outcome)

    def mail_status(self, email, purpose, status):
        with self.store.session(write=True) as db:
            now = int(time())
            db.execute("DELETE FROM pilot_mail_status WHERE updated < ?", (now - DIAGNOSTIC_RETENTION,))
            db.execute("""
                INSERT INTO pilot_mail_status VALUES (?, ?, ?, ?)
                ON CONFLICT (email, purpose) DO UPDATE SET status = excluded.status, updated = excluded.updated
            """, (email, purpose, status, now))

    def deliver(self, email, purpose, token):
        """Share the persisted sender and safe diagnostics with browser self-service recovery."""
        try:
            self.mail.send_link(email, purpose, token, sender_address=self.sender_address())
        except MailUnavailable as exc:
            self.mail_status(email, purpose, exc.category)
            raise
        self.mail_status(email, purpose, "accepted_by_provider")

    def fixture_email(self, email, action):
        email = email.strip().lower()
        if email not in self.test_account_emails:
            self.record(action, "outside_fixture_allowlist", "rejected")
            raise ToolError("This address is outside the staging test-account allowlist.")
        return email

    def send_code(self, email, purpose):
        action = f"send_test_{purpose}"
        email = self.fixture_email(email, action)
        path = "/pilot/invitations" if purpose == "invite" else "/pilot/reset/request"
        retry = self.limits.consume(path + "/email", digest(email), 1, 6)
        if retry:
            self.record(action, email, "rate_limited")
            raise ToolError(f"Try again in {retry} seconds.")
        issue = self.pilot.issue_invite if purpose == "invite" else self.pilot.issue_reset
        try:
            token = issue(email, self.deliver)
        except MailUnavailable as exc:
            self.record(action, email, exc.category)
            raise ToolError("Transactional email failed. Check get_pilot_operations for details.") from None
        if token is None:
            self.record(action, email, "account_state_conflict")
            raise ToolError("No active code was created. Check the account state and retry if eligible.")
        self.record(action, email, "sent")
        return {"email": email, "purpose": purpose, "status": "sent"}

    def remove_account(self, email):
        action = "remove_test_account"
        email = self.fixture_email(email, action)
        with self.store.session(write=True) as db:
            try:
                removed = self.pilot.remove_fixture(db, email)
            except StoreError as exc:
                raise ToolError(str(exc)) from exc
            self.audit(db, action, email, "removed" if removed else "absent")
        return {"email": email, "removed": removed}

    def snapshot(self):
        accounts = self.pilot.fixture_status(self.test_account_emails)
        with self.store.session() as db:
            status = db.execute("""
                SELECT email, purpose, status, updated FROM pilot_mail_status
                WHERE updated >= ? ORDER BY updated DESC
            """, (int(time()) - DIAGNOSTIC_RETENTION,)).fetchall()
            audit = db.execute("""
                SELECT created, actor, action, target, outcome FROM pilot_admin_audit
                WHERE created >= ? ORDER BY id DESC LIMIT 25
            """, (int(time()) - AUDIT_RETENTION,)).fetchall()
        outcomes = [dict(row) for row in status if row["email"] in self.test_account_emails]
        return {
            "environment": "staging",
            "sender_address": self.sender_address(),
            "test_accounts": accounts,
            "metrics": {
                "allowed_test_accounts": len(accounts),
                "registered_test_accounts": sum(row["registered"] for row in accounts),
                "failing_mail_flows": sum(row["status"] != "accepted_by_provider" for row in outcomes),
            },
            "latest_mail_outcomes": outcomes,
            "recent_admin_actions": [dict(row) for row in audit],
        }


def create_admin_mcp(config, operations, oauth=None):
    resource = f"{config.origin}{ADMIN_PATH}"
    server = FastMCP(
        "AgentCollab Admin",
        instructions="Operate disposable staging accounts and transactional mail settings.",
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
        """List test accounts, sender address, metrics, latest mail outcomes and recent admin actions."""
        return operations.snapshot()

    @server.tool(annotations=WRITE)
    def set_email_sender_address(address: str) -> dict[str, str]:
        """Set the From address for subsequent pilot invite and password-reset email."""
        return {"sender_address": operations.set_sender_address(address)}

    @server.tool(annotations=SEND)
    def send_test_invite(email: str) -> dict[str, str]:
        """Send or replace an invite for an allowlisted staging test address that has not registered."""
        return operations.send_code(email, "invite")

    @server.tool(annotations=SEND)
    def send_test_password_reset(email: str) -> dict[str, str]:
        """Send or replace a password reset for a registered staging test account."""
        return operations.send_code(email, "reset")

    @server.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False))
    def remove_test_account(email: str) -> dict[str, Any]:
        """Remove a synthetic account and its workspace data and revoke all related credentials."""
        return operations.remove_account(email)

    if oauth:
        @server.tool(annotations=WRITE)
        def set_admin_role(login: str, enabled: bool) -> dict[str, Any]:
            """Grant or revoke admin access for an enrolled account by its current login."""
            actor = get_access_token().subject
            if not 3 <= len(login) <= 254:
                raise ToolError("Choose an enrolled account.")
            try:
                target = oauth.roles.set_role(login, enabled, actor=actor, audit=operations.audit)
            except StoreError as exc:
                operations.record("set_admin_role", "unavailable_principal", "rejected")
                raise ToolError(str(exc)) from exc
            return {"principal": target, "admin": enabled}

    return server
