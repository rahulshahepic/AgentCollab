"""Account persistence for the invite-only staging pilot."""

from secrets import token_urlsafe
from time import time
from uuid import uuid4

from argon2.exceptions import VerifyMismatchError

from .accounts import PASSWORD_HASHER, PASSWORD_WORK, SESSION_SECONDS, TOKEN, digest

from .admin_oauth import AdminRoles

INVITE_SECONDS = 48 * 60 * 60
RESET_SECONDS = 30 * 60


class _Rollback(Exception):
    """Raised inside a write transaction to roll it back."""


class PilotAccounts:
    def __init__(self, store, allowed_emails):
        self.store = store
        self.allowed_emails = frozenset(email.strip().lower() for email in allowed_emails)
        with store.session() as db:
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
            """)

    def issue_invite(self, email, deliver=None):
        return self.issue_link(email, "invite", INVITE_SECONDS, deliver)

    def issue_reset(self, email, deliver=None):
        return self.issue_link(email, "reset", RESET_SECONDS, deliver)

    @staticmethod
    def current_link(db, email, purpose):
        row = db.execute("SELECT digest FROM pilot_links WHERE email = ? AND purpose = ?",
                         (email, purpose)).fetchone()
        return row["digest"] if row is not None else None

    @staticmethod
    def fixture_version(db, email):
        row = db.execute("SELECT version FROM pilot_fixture_versions WHERE email = ?", (email,)).fetchone()
        return row["version"] if row else 0

    def issue_link(self, email, purpose, lifetime, deliver):
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        with self.store.session() as db:
            registered = db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if bool(registered) != (purpose == "reset"):
                return None
            previous = self.current_link(db, email, purpose)
            version = self.fixture_version(db, email)
        token = token_urlsafe(32)
        # Keep the earlier code valid during delivery and do not hold a database
        # write lock across the provider request.
        if deliver is not None:
            deliver(email, purpose, token)
        with self.store.session(write=True) as db:
            registered = db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if bool(registered) != (purpose == "reset"):
                return None
            # An earlier code can be redeemed or replaced while mail is in flight.
            if self.current_link(db, email, purpose) != previous or self.fixture_version(db, email) != version:
                return None
            db.execute("""
                INSERT INTO pilot_links (email, purpose, digest, expires) VALUES (?, ?, ?, ?)
                ON CONFLICT (email, purpose) DO UPDATE SET digest = excluded.digest, expires = excluded.expires
            """, (email, purpose, digest(token), time() + lifetime))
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
             "reset_pending": (email, "reset") in links}
            for email in sorted(test_account_emails)
        ]

    def remove_fixture(self, db, email):
        if email not in self.allowed_emails:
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
        db.execute("DELETE FROM agents WHERE workspace = ?", (workspace,))
        return True

    def enroll(self, token, password):
        return self.redeem(token, password, "invite")

    def reset(self, token, password):
        return self.redeem(token, password, "reset")

    def redeem(self, token, password, purpose):
        if not TOKEN.fullmatch(token) or not 12 <= len(password) <= 128:
            return False
        token_digest = digest(token)
        with self.store.session() as db:
            link = self.find_link(db, token_digest, purpose)
        if link is None or not PASSWORD_WORK.acquire(blocking=False):
            return False
        try:
            password_hash = PASSWORD_HASHER.hash(password)
        finally:
            PASSWORD_WORK.release()
        with self.store.session(write=True) as db:
            link = self.find_link(db, token_digest, purpose)
            if link is None:
                return False
            email = link["email"]
            if purpose == "invite":
                db.execute("INSERT INTO pilot_accounts VALUES (?, ?, ?)",
                           (email, f"pilot-{uuid4()}", password_hash))
            else:
                principal = db.execute("SELECT workspace FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
                AdminRoles.revoke(db, principal["workspace"])
                db.execute("UPDATE pilot_accounts SET password_hash = ? WHERE email = ?", (password_hash, email))
                db.execute("DELETE FROM pilot_sessions WHERE email = ?", (email,))
            db.execute("DELETE FROM pilot_links WHERE digest = ?", (token_digest,))
        return True

    def find_link(self, db, token_digest, purpose):
        link = db.execute("SELECT email FROM pilot_links WHERE digest = ? AND purpose = ? AND expires > ?",
                          (token_digest, purpose, time())).fetchone()
        return link if link and link["email"] in self.allowed_emails else None

    def authenticate(self, email, password):
        email = email.strip().lower()
        if email not in self.allowed_emails or not 1 <= len(password) <= 128:
            return None
        if not PASSWORD_WORK.acquire(blocking=False):
            return None
        try:
            with self.store.session() as db:
                row = db.execute("SELECT password_hash FROM pilot_accounts WHERE email = ?", (email,)).fetchone()
            if not row:
                return None
            password_hash = row["password_hash"]
            try:
                PASSWORD_HASHER.verify(password_hash, password)
            except VerifyMismatchError:
                return None
        finally:
            PASSWORD_WORK.release()
        with self.store.session(write=True) as db:
            # The password may have changed while the verification was running.
            if not db.execute("SELECT 1 FROM pilot_accounts WHERE email = ? AND password_hash = ?",
                              (email, password_hash)).fetchone():
                return None
            return self._new_session(db, email)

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

    def session_for_workspace(self, workspace):
        """New pilot session for the account that owns a workspace.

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
        recorded when the linking flow started. A logout, reset or
        account replacement between initiation and callback therefore
        aborts the link instead of binding to whatever account the
        email refers to by then.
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

    def enroll_google_atomic(self, email, bind):
        """First Google enrollment: account, binding and session atomically.

        Enrollment requires an active pilot invitation for the email,
        exactly like the password flow: the invitation must exist,
        be unexpired, and is consumed in the same write transaction.
        Google only proves control of the invited address; it does not
        replace the invitation. bind(db, workspace) also runs inside
        the transaction and must return True for the enrollment to
        commit. The account existence check is repeated inside the
        transaction, so an account created concurrently aborts the
        enrollment instead of being silently adopted: adopting an
        existing account requires the explicit authenticated linking
        step. The new account gets an unusable random password hash,
        so password sign-in stays impossible until a reset link sets
        one.
        """
        email = email.strip().lower()
        if email not in self.allowed_emails:
            return None
        if not PASSWORD_WORK.acquire(blocking=False):
            return None
        try:
            password_hash = PASSWORD_HASHER.hash(token_urlsafe(48))
        finally:
            PASSWORD_WORK.release()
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
                           (email, workspace, password_hash))
                if not bind(db, workspace):
                    raise _Rollback
                db.execute("DELETE FROM pilot_links WHERE digest = ?", (link["digest"],))
                return self._new_session(db, email)
        except _Rollback:
            return None

    def workspace(self, token):
        if not TOKEN.fullmatch(token):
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
