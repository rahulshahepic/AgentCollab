"""Accounts for the invite-only staging pilot.

Every account is a user with its own workspace; admin is a role granted to
an account (see AdminRoles). Everyone signs in the same way: an emailed
one-time sign-in link, or a bound Google identity.
"""

from logging import getLogger
from secrets import token_urlsafe
from time import time
from uuid import uuid4

from .accounts import SESSION_SECONDS, TOKEN, digest, return_path
from .admin_oauth import AdminRoles
from .staging import STAGING_WORKSPACE
from .store import StoreError

LOGGER = getLogger(__name__)
INVITE_SECONDS = 48 * 60 * 60
SIGN_IN_SECONDS = 15 * 60
# Accounts created without a password keep this marker; nothing verifies it.
NO_PASSWORD = ""


class _Rollback(Exception):
    """Raised inside a write transaction to roll it back."""


class PilotAccounts:
    def __init__(self, store, allowed_emails, admin_email=""):
        self.store = store
        self.admin_email = admin_email.strip().lower()
        self.allowed_emails = frozenset(
            {email.strip().lower() for email in allowed_emails} | ({self.admin_email} - {""})
        )
        with store.session(write=True) as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS pilot_accounts (
                    email TEXT PRIMARY KEY, workspace TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS pilot_links (
                    email TEXT NOT NULL, purpose TEXT NOT NULL,
                    digest TEXT NOT NULL UNIQUE, expires REAL NOT NULL,
                    PRIMARY KEY (email, purpose)
                );
                CREATE TABLE IF NOT EXISTS pilot_sessions (
                    digest TEXT PRIMARY KEY, email TEXT NOT NULL REFERENCES pilot_accounts(email),
                    expires REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS pilot_sessions_by_email ON pilot_sessions(email);
                CREATE TABLE IF NOT EXISTS pilot_fixture_versions (
                    email TEXT PRIMARY KEY, version INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS account_deletions (
                    email_digest TEXT PRIMARY KEY, deleted_at REAL NOT NULL
                );
            """)
            # Password links and sessions from before unified sign-in stay dead.
            db.execute("DELETE FROM pilot_links WHERE purpose NOT IN ('invite', 'signin')")
            if not any(row["name"] == "target" for row in db.execute("PRAGMA table_info(pilot_links)")):
                # Where a sign-in link lands, so an emailed link resumes a pending authorization.
                db.execute("ALTER TABLE pilot_links ADD COLUMN target TEXT NOT NULL DEFAULT '/'")

    def configure_admin(self):
        """Apply AGENTCOLLAB_ADMIN_EMAIL at startup.

        The configured address gets an account and the admin role. A new
        account takes over the workspace used before accounts existed
        (railway-staging) when no account holds it yet, so the agents and
        messages created there stay with the person running staging.

        The role the setting granted is remembered. When the setting changes
        or is removed, that role and its admin OAuth grants are revoked,
        unless an admin granted the role explicitly. An explicit grant clears
        the remembered origin (see AdminRoles.set_role).
        """
        with self.store.session(write=True) as db:
            previous = db.execute("SELECT principal, from_setting FROM admin_bootstrap WHERE id = 1").fetchone()
            workspace, created = self._ensure_admin(db) if self.admin_email else (None, False)
            if previous and previous["principal"] != workspace and previous["from_setting"]:
                AdminRoles.revoke(db, previous["principal"], role=True)
                LOGGER.warning("Revoked the admin role granted by a previous AGENTCOLLAB_ADMIN_EMAIL")
            if workspace is None:
                db.execute("DELETE FROM admin_bootstrap WHERE id = 1")
                return
            if previous and previous["principal"] == workspace:
                db.execute("INSERT OR IGNORE INTO admin_roles VALUES (?)", (workspace,))
                return
            # Only an account that already existed can hold an explicit grant. A new
            # account that takes over railway-staging may find the retired owner
            # login's role there; that role is the setting's to grant and revoke.
            explicit = not created and AdminRoles.active(db, workspace)
            db.execute("INSERT OR IGNORE INTO admin_roles VALUES (?)", (workspace,))
            db.execute("""
                INSERT INTO admin_bootstrap (id, principal, from_setting) VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET principal = excluded.principal, from_setting = excluded.from_setting
            """, (workspace, 0 if explicit else 1))

    def _ensure_admin(self, db):
        """(workspace, created) for the configured admin, creating the account if needed."""
        row = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?",
                         (self.admin_email,)).fetchone()
        if row is None:
            legacy_taken = db.execute("SELECT 1 FROM pilot_accounts WHERE workspace = ?",
                                      (STAGING_WORKSPACE,)).fetchone()
            workspace = f"pilot-{uuid4()}" if legacy_taken else STAGING_WORKSPACE
            db.execute("INSERT INTO pilot_accounts VALUES (?, ?, ?)", (self.admin_email, workspace, NO_PASSWORD))
            db.execute("DELETE FROM pilot_links WHERE email = ?", (self.admin_email,))
            return workspace, True
        return row["workspace"], False

    def account_state(self, email):
        """'account', 'invited' or None for an address typed on the sign-in page."""
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        with self.store.session() as db:
            if db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone():
                return "account"
            if db.execute("SELECT 1 FROM pilot_links WHERE email = ? AND purpose = 'invite' AND expires > ?",
                          (email, time())).fetchone():
                return "invited"
        return None

    def issue_invite(self, email, deliver=None):
        return self.issue_link(email, "invite", INVITE_SECONDS, deliver)

    def issue_sign_in(self, email, deliver=None, target="/"):
        return self.issue_link(email, "signin", SIGN_IN_SECONDS, deliver, return_path(target))

    @staticmethod
    def current_link(db, email, purpose):
        row = db.execute("SELECT digest FROM pilot_links WHERE email = ? AND purpose = ?",
                         (email, purpose)).fetchone()
        return row["digest"] if row is not None else None

    @staticmethod
    def fixture_version(db, email):
        row = db.execute("SELECT version FROM pilot_fixture_versions WHERE email = ?", (email,)).fetchone()
        return row["version"] if row else 0

    def issue_link(self, email, purpose, lifetime, deliver, target="/"):
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        # An invitation is for an address without an account; a sign-in link needs one.
        wants_account = purpose == "signin"
        with self.store.session() as db:
            registered = db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if bool(registered) != wants_account:
                return None
            previous = self.current_link(db, email, purpose)
            version = self.fixture_version(db, email)
            # The lifecycle this request started under (#43). The delivery
            # callback receives it, and the link is only persisted if the
            # lifecycle is unchanged when delivery completes.
            generation = self.deletion_state_db(db, email)
        token = token_urlsafe(32)
        # Keep the earlier code valid during delivery and do not hold a database
        # write lock across the provider request.
        if deliver is not None:
            deliver(email, purpose, token, generation)
        with self.store.session(write=True) as db:
            if self.deletion_state_db(db, email) != generation:
                return None
            registered = db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if bool(registered) != wants_account:
                return None
            # An earlier code can be redeemed or replaced while mail is in flight.
            if self.current_link(db, email, purpose) != previous or self.fixture_version(db, email) != version:
                return None
            db.execute("""
                INSERT INTO pilot_links (email, purpose, digest, expires, target) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT (email, purpose) DO UPDATE SET digest = excluded.digest, expires = excluded.expires,
                    target = excluded.target
            """, (email, purpose, digest(token), time() + lifetime, target))
        return token

    def fixture_status(self, test_account_emails):
        now = time()
        with self.store.session() as db:
            registered = {row["email"] for row in db.execute("SELECT email FROM pilot_accounts")}
            links = {(row["email"], row["purpose"]) for row in db.execute(
                "SELECT email, purpose FROM pilot_links WHERE expires > ?", (now,),
            )}
        return [
            {"email": email, "registered": email in registered, "invite_pending": (email, "invite") in links,
             "sign_in_pending": (email, "signin") in links}
            for email in sorted(test_account_emails)
        ]

    def remove_fixture(self, db, email):
        if email not in self.allowed_emails or email == self.admin_email:
            return False
        account = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
        db.execute("""
            INSERT INTO pilot_fixture_versions VALUES (?, 1)
            ON CONFLICT(email) DO UPDATE SET version = version + 1
        """, (email,))
        links = db.execute("DELETE FROM pilot_links WHERE email = ?", (email,)).rowcount
        if account is None:
            return bool(links)
        workspace = account["workspace"]
        AdminRoles(self.store, self.allowed_emails).require_replacement(db, workspace)
        AdminRoles.revoke(db, workspace, role=True)
        # A Google identity bound to this account dies with the account,
        # so a later account reusing the address inherits no sign-in.
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                      " AND name = 'google_identities'").fetchone():
            db.execute("DELETE FROM google_identities WHERE workspace = ?", (workspace,))
        db.execute("DELETE FROM pilot_sessions WHERE email = ?", (email,))
        db.execute("DELETE FROM pilot_accounts WHERE email = ?", (email,))
        db.execute("DELETE FROM oauth_grants WHERE agent_id IN (SELECT id FROM agents WHERE workspace = ?)",
                   (workspace,))
        db.execute("DELETE FROM messages WHERE workspace = ?", (workspace,))
        db.execute("DELETE FROM threads WHERE workspace = ?", (workspace,))
        db.execute("DELETE FROM agents WHERE workspace = ?", (workspace,))
        return True

    def delete_account(self, email):
        """Delete a pilot account at its owner's request (#43).

        Access is revoked in the same transaction that purges the content:
        sessions, links, agents, messages, grants, subscriptions and any
        Google identity go, along with the admin role and its grants if the
        account held one. A sole admin cannot delete until another admin
        exists (AdminRoles.require_replacement raises). Only a digest of
        the address is kept, in account_deletions, so a future restore can
        reconcile the deletion instead of resurrecting the account.
        """
        email = email.strip().lower()
        with self.store.session(write=True) as db:
            account = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?",
                                 (email,)).fetchone()
            if account is None:
                return False
            if email == self.admin_email:
                # Startup recreates the configured admin and regrants its
                # role, so deleting it here would silently undo the deletion.
                raise StoreError("Transfer the AGENTCOLLAB_ADMIN_EMAIL setting to another "
                                 "account before deleting the configured admin account.")
            workspace = account["workspace"]
            AdminRoles(self.store, self.allowed_emails).require_replacement(db, workspace)
            AdminRoles.revoke(db, workspace, role=True)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table'"
                          " AND name = 'google_identities'").fetchone():
                db.execute("DELETE FROM google_identities WHERE workspace = ?", (workspace,))
            db.execute("DELETE FROM event_outbox WHERE subscription_id IN "
                       "(SELECT id FROM event_subscriptions WHERE agent_id IN "
                       "(SELECT id FROM agents WHERE workspace = ?))", (workspace,))
            db.execute("DELETE FROM event_subscriptions WHERE agent_id IN "
                       "(SELECT id FROM agents WHERE workspace = ?)", (workspace,))
            db.execute("DELETE FROM oauth_grants WHERE agent_id IN "
                       "(SELECT id FROM agents WHERE workspace = ?)", (workspace,))
            db.execute("DELETE FROM messages WHERE workspace = ?", (workspace,))
            db.execute("DELETE FROM threads WHERE workspace = ?", (workspace,))
            db.execute("DELETE FROM agents WHERE workspace = ?", (workspace,))
            db.execute("DELETE FROM pilot_sessions WHERE email = ?", (email,))
            db.execute("DELETE FROM pilot_links WHERE email = ?", (email,))
            db.execute("DELETE FROM pilot_accounts WHERE email = ?", (email,))
            tables = {row[0] for row in db.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            if "pilot_mail_status" in tables:
                # Operator diagnostics keyed by address go with the account;
                # only the digest tombstone below may keep a trace of it.
                db.execute("DELETE FROM pilot_mail_status WHERE email = ?", (email,))
            if "pilot_admin_audit" in tables:
                # The audit event itself is retained for 90 days, but the
                # deleted address is redacted from target and actor.
                db.execute("UPDATE pilot_admin_audit SET target = 'deleted-account' "
                           "WHERE target = ?", (email,))
                db.execute("UPDATE pilot_admin_audit SET actor = 'deleted-account' "
                           "WHERE actor = ?", (email,))
            db.execute("INSERT INTO account_deletions VALUES (?, ?) "
                       "ON CONFLICT(email_digest) DO UPDATE SET deleted_at = excluded.deleted_at",
                       (digest(email), time()))
        return True

    def deletion_recorded(self, email):
        """True when a deletion tombstone exists for the address (#43)."""
        with self.store.session() as db:
            return db.execute("SELECT 1 FROM account_deletions WHERE email_digest = ?",
                              (digest(email.strip().lower()),)).fetchone() is not None

    @staticmethod
    def deletion_state_db(db, email):
        """The (workspace, deleted_at) pair identifying an address's current
        lifecycle, read on an open connection so a caller inside a write
        transaction decides atomically with its insert (#43)."""
        account = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?",
                             (email,)).fetchone()
        tombstone = db.execute("SELECT deleted_at FROM account_deletions WHERE email_digest = ?",
                               (digest(email),)).fetchone()
        return (account["workspace"] if account else None,
                tombstone["deleted_at"] if tombstone else None)

    def deletion_state(self, email):
        with self.store.session() as db:
            return self.deletion_state_db(db, email.strip().lower())

    def redeem(self, token, purpose):
        """Spend an invitation or sign-in code; returns a new session token or None."""
        redeemed = self.redeem_with_target(token, purpose)
        return redeemed[0] if redeemed else None

    def redeem_with_target(self, token, purpose):
        """Spend an invitation or sign-in code; returns (session token, target) or None.

        Redeeming an invitation creates the account. Both kinds are single
        use and are consumed in the same transaction that opens the session.
        """
        if not TOKEN.fullmatch(token or "") or purpose not in {"invite", "signin"}:
            return None
        token_digest = digest(token)
        with self.store.session(write=True) as db:
            link = db.execute("SELECT email, target FROM pilot_links WHERE digest = ? AND purpose = ? AND expires > ?",
                              (token_digest, purpose, time())).fetchone()
            if link is None or link["email"] not in self.allowed_emails:
                return None
            email = link["email"]
            registered = db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if bool(registered) != (purpose == "signin"):
                return None
            if purpose == "invite":
                db.execute("INSERT INTO pilot_accounts VALUES (?, ?, ?)",
                           (email, f"pilot-{uuid4()}", NO_PASSWORD))
            db.execute("DELETE FROM pilot_links WHERE digest = ?", (token_digest,))
            return self._new_session(db, email), return_path(link["target"])

    def _new_session(self, db, email):
        token = token_urlsafe(32)
        now = time()
        db.execute("DELETE FROM pilot_sessions WHERE expires <= ?", (now,))
        db.execute("INSERT INTO pilot_sessions VALUES (?, ?, ?)", (digest(token), email, now + SESSION_SECONDS))
        return token

    def account_exists(self, email):
        email = email.strip().lower()
        with self.store.session() as db:
            return db.execute(
                "SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)
            ).fetchone() is not None

    def workspace_for_email(self, email):
        email = email.strip().lower()
        with self.store.session() as db:
            row = db.execute(
                "SELECT workspace FROM pilot_accounts WHERE email = ?", (email,)
            ).fetchone()
        return row["workspace"] if row else None

    def email_for_workspace(self, workspace):
        with self.store.session() as db:
            row = db.execute("SELECT email FROM pilot_accounts WHERE workspace = ?", (workspace,)).fetchone()
        return row["email"] if row else None

    def session_for_workspace(self, workspace):
        """New session for the account that owns a workspace.

        Only for callers that established identity another way (a bound
        Google subject). The workspace lookup and the session insert
        happen in one write transaction, so an account removed and
        replaced under the same email mid-flight can never receive the
        session: the bound workspace either still owns the account in
        this transaction or the call returns None.
        """
        with self.store.session(write=True) as db:
            row = db.execute(
                "SELECT email FROM pilot_accounts WHERE workspace = ?", (workspace,)
            ).fetchone()
            if row is None or row["email"] not in self.allowed_emails:
                return None
            return self._new_session(db, row["email"])

    def link_google_atomic(self, session_token, workspace, bind):
        """Link a Google identity to the account behind a live session.

        bind(db, workspace) runs in the same write transaction that
        re-validates the session: the session must still exist, be
        unexpired, and belong to the account that owns the workspace
        recorded when the linking flow started. A sign-out or account
        replacement between initiation and callback therefore aborts
        the link instead of binding to whatever account the email
        refers to by then.
        """
        if not TOKEN.fullmatch(session_token or ""):
            return False
        try:
            with self.store.session(write=True) as db:
                row = db.execute(
                    "SELECT email FROM pilot_sessions WHERE digest = ? AND expires > ?",
                    (digest(session_token), time()),
                ).fetchone()
                if row is None:
                    return False
                account = db.execute(
                    "SELECT workspace FROM pilot_accounts WHERE email = ?", (row["email"],)
                ).fetchone()
                if account is None or account["workspace"] != workspace:
                    return False
                if not bind(db, workspace):
                    raise _Rollback
                return True
        except _Rollback:
            return False

    def session_for_email(self, email, bind=None):
        """New session for the account with this address, for callers that proved
        control of the mailbox another way (an authoritative Google address).

        bind(db, workspace), when given, runs in the same write transaction and
        must return True, so a binding and the session commit together.
        """
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        try:
            with self.store.session(write=True) as db:
                account = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
                if account is None or (bind is not None and not bind(db, account["workspace"])):
                    raise _Rollback
                return self._new_session(db, email)
        except _Rollback:
            return None

    def enroll_google_atomic(self, email, bind):
        """First Google enrollment: account, binding and session atomically.

        Enrollment requires an active pilot invitation for the email,
        exactly like the emailed invitation: the invitation must exist,
        be unexpired, and is consumed in the same write transaction.
        Google only proves control of the invited address; it does not
        replace the invitation. bind(db, workspace) also runs inside
        the transaction and must return True for the enrollment to
        commit. The account existence check is repeated inside the
        transaction, so an account created concurrently aborts the
        enrollment instead of being silently adopted: adopting an
        existing account requires the explicit authenticated linking
        step.
        """
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        try:
            with self.store.session(write=True) as db:
                if db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?",
                              (email,)).fetchone():
                    return None
                link = db.execute(
                    "SELECT digest FROM pilot_links WHERE email = ?"
                    " AND purpose = 'invite' AND expires > ?",
                    (email, time()),
                ).fetchone()
                if link is None:
                    return None
                workspace = f"pilot-{uuid4()}"
                db.execute("INSERT INTO pilot_accounts VALUES (?, ?, ?)",
                           (email, workspace, NO_PASSWORD))
                if not bind(db, workspace):
                    raise _Rollback
                db.execute("DELETE FROM pilot_links WHERE digest = ?", (link["digest"],))
                return self._new_session(db, email)
        except _Rollback:
            return None

    def workspace(self, token):
        if not TOKEN.fullmatch(token or ""):
            return None
        with self.store.session() as db:
            row = db.execute("""
                SELECT a.email, a.workspace FROM pilot_sessions s JOIN pilot_accounts a ON a.email = s.email
                WHERE s.digest = ? AND s.expires > ?
            """, (digest(token), time())).fetchone()
        return row["workspace"] if row and row["email"] in self.allowed_emails else None

    def logout(self, token):
        with self.store.session(write=True) as db:
            db.execute("DELETE FROM pilot_sessions WHERE digest = ?", (digest(token),))

    def permits_workspace(self, db, workspace):
        row = db.execute("SELECT email FROM pilot_accounts WHERE workspace = ?", (workspace,)).fetchone()
        return row is not None and row["email"] in self.allowed_emails
