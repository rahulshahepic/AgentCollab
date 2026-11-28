"""Google OpenID Connect sign-in for the staging pilot.

The protocol runs through Google's own client libraries:
google-auth-oauthlib builds the authorization request and exchanges the
code, and google-auth verifies the ID token against Google's signing
certs (signature, issuer, audience, expiry). This module owns the two
things the libraries do not:

- The sign-in transaction is bound to the browser that started it. The
  login route sets a short-lived binding cookie and only a digest of it
  is stored with the transaction, so a callback presented by a different
  browser cannot mint a session.
- The validated issuer + subject is the account key. A subject is bound
  to exactly one internal account, and an account has at most one
  subject. Verified email matches an invitation for a first enrollment,
  or an existing account with that email when Google is authoritative
  for the address (gmail.com or a Workspace domain). Otherwise an
  existing account links Google explicitly while signed in.
"""

from __future__ import annotations

import secrets
from hmac import compare_digest
from time import time

from google.auth.transport import requests as google_requests
from google.oauth2 import id_token as google_id_token
from google_auth_oauthlib.flow import Flow

from .accounts import TOKEN, digest

AUTHORIZATION_ENDPOINT = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_ENDPOINT = "https://oauth2.googleapis.com/token"
SCOPES = ["openid", "https://www.googleapis.com/auth/userinfo.email"]
STATE_SECONDS = 600


class GoogleSignInError(ValueError):
    """A Google sign-in attempt failed; the message is safe to log."""


class GoogleSignIn:
    def __init__(self, store, *, client_id, client_secret, redirect_uri):
        self.store = store
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        with self.store.session(write=True) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS google_login_states (
                    digest TEXT PRIMARY KEY, nonce TEXT NOT NULL, verifier TEXT NOT NULL,
                    target TEXT NOT NULL, link_workspace TEXT NOT NULL DEFAULT '',
                    bind_digest TEXT NOT NULL, expires REAL NOT NULL
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS google_identities (
                    subject TEXT PRIMARY KEY, email TEXT NOT NULL, workspace TEXT NOT NULL
                )
            """)

    def _flow(self, verifier=None):
        flow = Flow.from_client_config(
            {"web": {
                "client_id": self.client_id,
                "client_secret": self.client_secret,
                "auth_uri": AUTHORIZATION_ENDPOINT,
                "token_uri": TOKEN_ENDPOINT,
            }},
            scopes=SCOPES,
            redirect_uri=self.redirect_uri,
        )
        if verifier is not None:
            flow.code_verifier = verifier
        return flow

    def begin(self, target, *, link_workspace=""):
        """Start a transaction; returns (authorization URL, binding token).

        link_workspace records the account that initiated a linking
        flow, by stable workspace, so the callback can validate the
        initiating session against that exact account even if the
        account's email is reused by a replacement in the meantime.
        """
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        verifier = secrets.token_urlsafe(48)
        binding = secrets.token_urlsafe(32)
        with self.store.session(write=True) as db:
            db.execute("DELETE FROM google_login_states WHERE expires <= ?", (time(),))
            db.execute(
                "INSERT INTO google_login_states VALUES (?, ?, ?, ?, ?, ?, ?)",
                (digest(state), nonce, verifier, target, link_workspace,
                 digest(binding), time() + STATE_SECONDS),
            )
        url, _ = self._flow(verifier).authorization_url(
            access_type="online",
            prompt="select_account",
            state=state,
            nonce=nonce,
        )
        return url, binding

    def fetch_id_token(self, code, verifier):
        """Exchange the code through Google's client library."""
        flow = self._flow(verifier)
        try:
            flow.fetch_token(code=code)
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        token = getattr(flow.credentials, "id_token", None)
        if not token:
            raise GoogleSignInError("Google sign-in failed")
        return token

    def verify_id_token(self, token):
        """Validate the ID token with google-auth (signature and claims)."""
        try:
            return google_id_token.verify_oauth2_token(
                token, google_requests.Request(), self.client_id
            )
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc

    def complete(self, state, code, binding):
        """Finish a transaction; returns (claims, target, link_workspace).

        claims is {"subject": ..., "email": ...} with a verified email.
        """
        if not TOKEN.fullmatch(state or "") or not TOKEN.fullmatch(binding or ""):
            raise GoogleSignInError("Google sign-in failed")
        if not code or len(code) > 2048:
            raise GoogleSignInError("Google sign-in failed")
        with self.store.session(write=True) as db:
            row = db.execute(
                "SELECT nonce, verifier, target, link_workspace, bind_digest, expires"
                " FROM google_login_states WHERE digest = ?",
                (digest(state),),
            ).fetchone()
            if row is not None:
                db.execute("DELETE FROM google_login_states WHERE digest = ?", (digest(state),))
        if row is None or row["expires"] <= time():
            raise GoogleSignInError("Google sign-in failed")
        if not compare_digest(digest(binding), row["bind_digest"]):
            raise GoogleSignInError("Google sign-in failed")
        claims = self.verify_id_token(self.fetch_id_token(code, row["verifier"]))
        if claims.get("nonce") != row["nonce"]:
            raise GoogleSignInError("Google sign-in failed")
        subject = claims.get("sub")
        email = str(claims.get("email") or "").strip().lower()
        if not subject or not email or claims.get("email_verified") not in (True, "true"):
            raise GoogleSignInError("Google sign-in failed")
        # Google is authoritative for an address only on gmail.com or a Workspace
        # domain (hd claim); only then does the email prove control of the mailbox.
        domain = email.rpartition("@")[2]
        authoritative = domain in ("gmail.com", "googlemail.com") or (
            isinstance(claims.get("hd"), str) and claims["hd"].lower() == domain)
        return ({"subject": subject, "email": email, "authoritative": authoritative},
                row["target"], row["link_workspace"])

    def lookup(self, subject):
        """The workspace a Google subject is bound to, if any.

        The binding names the internal account by its stable workspace,
        never by email: an address can be reused by a later account, and
        that account must not inherit this subject's sign-in.
        """
        with self.store.session() as db:
            row = db.execute(
                "SELECT workspace FROM google_identities WHERE subject = ?", (subject,)
            ).fetchone()
        return row["workspace"] if row else None

    def bind_in(self, db, subject, email, workspace):
        """Bind inside the caller's write transaction.

        A subject never rebinds, and an account keeps the one Google
        identity it has: a different subject for the same account fails.
        """
        row = db.execute(
            "SELECT workspace FROM google_identities WHERE subject = ?", (subject,)
        ).fetchone()
        if row is not None:
            return row["workspace"] == workspace
        if db.execute("SELECT 1 FROM google_identities WHERE workspace = ?", (workspace,)).fetchone():
            return False
        db.execute(
            "INSERT INTO google_identities VALUES (?, ?, ?)", (subject, email, workspace)
        )
        return True

    def bind(self, subject, email, workspace):
        """Bind a subject to an account workspace. A subject never rebinds."""
        with self.store.session(write=True) as db:
            return self.bind_in(db, subject, email, workspace)

    def unbind(self, subject):
        with self.store.session(write=True) as db:
            db.execute("DELETE FROM google_identities WHERE subject = ?", (subject,))

    def unbind_if(self, subject, workspace):
        """Drop a stale binding, but only the one that was checked."""
        with self.store.session(write=True) as db:
            db.execute(
                "DELETE FROM google_identities WHERE subject = ? AND workspace = ?",
                (subject, workspace),
            )
