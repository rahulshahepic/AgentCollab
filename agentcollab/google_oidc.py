"""Google OpenID Connect sign-in for the staging pilot.

The authorization code flow with PKCE runs against Google's fixed endpoints.
ID tokens are verified against Google's JWKS with the cryptography library:
signature, issuer, audience, expiry and nonce are all checked before any
account is touched. The account key is the validated issuer and subject, and
the verified email is what pilot invite matching uses.
"""

import json
from base64 import urlsafe_b64decode, urlsafe_b64encode
from hashlib import sha256
from secrets import token_urlsafe
from time import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
from cryptography.hazmat.primitives.hashes import SHA256

from .accounts import TOKEN, digest

ISSUER = "https://accounts.google.com"
AUTHORIZATION_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
STATE_SECONDS = 10 * 60


class GoogleSignInError(ValueError):
    """A failed Google sign-in step with no detail worth showing the caller."""


def fetch_json(url, data=None):
    """One bounded JSON request. Tests replace this function."""
    body = urlencode(data).encode() if data is not None else None
    request = Request(url, data=body, headers={"User-Agent": "AgentCollab staging sign-in"})
    with urlopen(request, timeout=10) as response:
        if response.status != 200:
            raise GoogleSignInError("Google sign-in is unavailable")
        return json.loads(response.read(65536))


def _b64url_decode(value):
    return urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _b64url_encode(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode()


class GoogleSignIn:
    def __init__(self, store, client_id, client_secret, redirect_uri):
        self.store = store
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        with store.session() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS google_login_states (
                    digest TEXT PRIMARY KEY, nonce TEXT NOT NULL,
                    verifier TEXT NOT NULL, target TEXT NOT NULL, expires REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS google_identities (
                    subject TEXT PRIMARY KEY, email TEXT NOT NULL
                );
            """)

    def begin(self, target):
        state = token_urlsafe(32)
        nonce = token_urlsafe(32)
        verifier = token_urlsafe(48)
        challenge = _b64url_encode(sha256(verifier.encode()).digest())
        with self.store.session(write=True) as db:
            db.execute("DELETE FROM google_login_states WHERE expires <= ?", (time(),))
            db.execute("INSERT INTO google_login_states VALUES (?, ?, ?, ?, ?)",
                       (digest(state), nonce, verifier, target, time() + STATE_SECONDS))
        query = urlencode({
            "client_id": self.client_id, "redirect_uri": self.redirect_uri,
            "response_type": "code", "scope": "openid email", "state": state,
            "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
            "access_type": "online", "prompt": "select_account",
        })
        return f"{AUTHORIZATION_URL}?{query}"

    def complete(self, state, code):
        """Exchange the callback code and return (claims, target)."""
        if not TOKEN.fullmatch(state) or not 1 <= len(code) <= 2048:
            raise GoogleSignInError("Google sign-in failed")
        with self.store.session(write=True) as db:
            row = db.execute("SELECT nonce, verifier, target FROM google_login_states "
                             "WHERE digest = ? AND expires > ?", (digest(state), time())).fetchone()
            db.execute("DELETE FROM google_login_states WHERE digest = ?", (digest(state),))
        if row is None:
            raise GoogleSignInError("Google sign-in failed")
        try:
            tokens = fetch_json(TOKEN_URL, {
                "code": code, "client_id": self.client_id, "client_secret": self.client_secret,
                "redirect_uri": self.redirect_uri, "grant_type": "authorization_code",
                "code_verifier": row["verifier"],
            })
        except GoogleSignInError:
            raise
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        id_token = tokens.get("id_token") if isinstance(tokens, dict) else None
        if not isinstance(id_token, str):
            raise GoogleSignInError("Google sign-in failed")
        return self.validate(id_token, row["nonce"]), row["target"]

    def validate(self, id_token, nonce):
        parts = id_token.split(".")
        if len(parts) != 3:
            raise GoogleSignInError("Google sign-in failed")
        try:
            header = json.loads(_b64url_decode(parts[0]))
            claims = json.loads(_b64url_decode(parts[1]))
            signature = _b64url_decode(parts[2])
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        if header.get("alg") != "RS256" or not header.get("kid"):
            raise GoogleSignInError("Google sign-in failed")
        try:
            keys = fetch_json(JWKS_URL).get("keys", [])
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        jwk = next((key for key in keys if key.get("kid") == header["kid"]), None)
        if jwk is None:
            raise GoogleSignInError("Google sign-in failed")
        try:
            numbers = RSAPublicNumbers(
                int.from_bytes(_b64url_decode(jwk["e"]), "big"),
                int.from_bytes(_b64url_decode(jwk["n"]), "big"),
            )
            numbers.public_key().verify(signature, f"{parts[0]}.{parts[1]}".encode(),
                                        PKCS1v15(), SHA256())
        except InvalidSignature as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        now = time()
        email = claims.get("email", "")
        verified = claims.get("email_verified")
        if (claims.get("iss") not in {ISSUER, "accounts.google.com"}
                or claims.get("aud") != self.client_id
                or not isinstance(claims.get("exp"), (int, float)) or claims["exp"] <= now
                or claims.get("nonce") != nonce
                or not claims.get("sub")
                or not isinstance(email, str) or "@" not in email
                or verified is not True and verified != "true"):
            raise GoogleSignInError("Google sign-in failed")
        return {"subject": claims["sub"], "email": email.strip().lower()}

    def resolve_email(self, subject, email):
        """Bind issuer and subject to one pilot email.

        The first verified email seen for a subject becomes its binding. A
        later sign-in must present the same email, so a Google account can
        never drift onto a different pilot account by changing its address.
        """
        with self.store.session(write=True) as db:
            row = db.execute("SELECT email FROM google_identities WHERE subject = ?",
                             (subject,)).fetchone()
            if row is not None:
                return row["email"] if row["email"] == email else None
            db.execute("INSERT INTO google_identities VALUES (?, ?)", (subject, email))
        return email
