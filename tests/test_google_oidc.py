import json
import unittest
from base64 import urlsafe_b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.hashes import SHA256
from starlette.testclient import TestClient

import agentcollab.google_oidc as google_module
from agentcollab.app import create_app
from agentcollab.google_oidc import JWKS_URL, TOKEN_URL, GoogleSignIn, GoogleSignInError
from agentcollab.staging import StagingConfig
from agentcollab.store import Store

CLIENT_ID = "1234567890-abcdefghijklmnopqrstuvwxyz123456.apps.googleusercontent.com"
EMAILS = ("one@example.test", "two@example.test")


def b64url(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode()


class FakeGoogle:
    """Signs ID tokens with a throwaway key and serves Google's endpoints."""

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self.key.public_key().public_numbers()
        self.jwks = {"keys": [{
            "kty": "RSA", "kid": "fake-key", "alg": "RS256", "use": "sig",
            "n": b64url(numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")),
            "e": b64url(numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")),
        }]}
        self.claims = {}
        self.verifier = None

    def id_token(self, **overrides):
        claims = {
            "iss": "https://accounts.google.com", "aud": CLIENT_ID,
            "sub": "google-subject-1", "email": EMAILS[0], "email_verified": True,
            "exp": int(time()) + 600, "iat": int(time()), "nonce": "",
        }
        claims.update(overrides)
        self.claims = claims
        header = b64url(json.dumps({"alg": "RS256", "kid": "fake-key", "typ": "JWT"}).encode())
        payload = b64url(json.dumps(claims).encode())
        signature = self.key.sign(f"{header}.{payload}".encode(), PKCS1v15(), SHA256())
        return f"{header}.{payload}.{b64url(signature)}"

    def fetch(self, url, data=None):
        if url == JWKS_URL:
            return self.jwks
        if url == TOKEN_URL:
            self.verifier = data["code_verifier"]
            return {"id_token": self.id_token(nonce=self.nonce)}
        raise AssertionError(f"unexpected URL {url}")


class GoogleSignInTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "app.sqlite3")
        self.google = GoogleSignIn(self.store, CLIENT_ID, "test-secret",
                                   "https://pilot.example.test/auth/google/callback")
        self.fake = FakeGoogle()
        self.enterContext(patch.object(google_module, "fetch_json", self.fake.fetch))

    def begin(self):
        url = self.google.begin("/")
        query = parse_qs(urlsplit(url).query)
        self.fake.nonce = query["nonce"][0]
        return query["state"][0], query

    def test_authorization_url_carries_pkce_state_and_nonce(self):
        _, query = self.begin()
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["scope"], ["openid email"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(len(query["code_challenge"][0]), 43)

    def test_complete_returns_claims_and_target(self):
        state, _ = self.begin()
        claims, target = self.google.complete(state, "fake-code")
        self.assertEqual(claims, {"subject": "google-subject-1", "email": EMAILS[0]})
        self.assertEqual(target, "/")

    def test_state_is_single_use(self):
        state, _ = self.begin()
        self.google.complete(state, "fake-code")
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code")

    def test_wrong_audience_is_rejected(self):
        state, _ = self.begin()
        self.fake.id_token = lambda **kw: FakeGoogle.id_token(self.fake, aud="other-client", **kw)
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code")

    def test_expired_token_is_rejected(self):
        state, _ = self.begin()
        self.fake.id_token = lambda **kw: FakeGoogle.id_token(self.fake, exp=int(time()) - 10, **kw)
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code")

    def test_unverified_email_is_rejected(self):
        state, _ = self.begin()
        self.fake.id_token = lambda **kw: FakeGoogle.id_token(self.fake, email_verified=False, **kw)
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code")

    def test_bad_signature_is_rejected(self):
        state, _ = self.begin()
        original = self.fake.id_token

        def forged(**kw):
            token = original(**kw)
            head, payload, _ = token.split(".")
            return f"{head}.{payload}.{b64url(b'0' * 256)}"

        self.fake.id_token = forged
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code")

    def test_subject_binding_never_drifts(self):
        self.assertEqual(self.google.resolve_email("sub-1", EMAILS[0]), EMAILS[0])
        self.assertEqual(self.google.resolve_email("sub-1", EMAILS[0]), EMAILS[0])
        self.assertIsNone(self.google.resolve_email("sub-1", EMAILS[1]))
        self.assertEqual(self.google.resolve_email("sub-2", EMAILS[1]), EMAILS[1])


class GoogleWebTests(unittest.TestCase):
    def build(self, google_configured=True):
        origin = "https://pilot.example.test"
        directory = self.enterContext(TemporaryDirectory())
        extra = {}
        if google_configured:
            extra = {"google_client_id": CLIENT_ID, "google_client_secret": "test-secret"}
        config = StagingConfig(origin, 3000, Path(directory) / "app.sqlite3", "", "A" * 43,
                               int(time()) + 600, True, pilot_emails=EMAILS,
                               resend_api_key="test-key", **extra)
        return origin, create_app(config.database, 3000, staging=config)

    def test_sign_in_pages_hide_google_until_configured(self):
        origin, app = self.build(google_configured=False)
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            self.assertNotIn("Sign in with Google", client.get("/pilot/login").text)
            self.assertEqual(client.get("/auth/google/login").status_code, 404)

    def test_google_round_trip_enrolls_and_signs_in(self):
        origin, app = self.build()
        fake = FakeGoogle()
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch.object(
            google_module, "fetch_json", fake.fetch
        ):
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            self.assertEqual(owner.post("/setup", headers={"Origin": origin}, data={
                "username": "owner", "password": "owner-password-12", "code": "A" * 43,
            }).status_code, 303)
            login = guest.get("/pilot/login")
            self.assertIn("Sign in with Google", login.text)
            start = guest.get("/auth/google/login?next=/agents")
            self.assertEqual(start.status_code, 303)
            query = parse_qs(urlsplit(start.headers["location"]).query)
            self.assertTrue(start.headers["location"].startswith("https://accounts.google.com/"))
            fake.nonce = query["nonce"][0]
            callback = guest.get(f"/auth/google/callback?code=fake&state={query['state'][0]}")
            self.assertEqual(callback.status_code, 303)
            self.assertEqual(callback.headers["location"], "/agents")
            self.assertIn("agentcollab-session", callback.headers.get("set-cookie", ""))
            self.assertEqual(guest.get("/agents").status_code, 200)
            # The enrolled Google account has no usable password.
            other = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(other.close)
            self.assertEqual(other.post("/pilot/login", headers={"Origin": origin}, data={
                "email": EMAILS[0], "password": "whatever-12345",
            }).status_code, 400)
            # A Google account outside the pilot allowlist is turned away.
            fake.claims_email = EMAILS[1]
            fake.id_token = lambda **kw: FakeGoogle.id_token(
                fake, sub="google-subject-2", email="outside@example.test", **kw)
            start = other.get("/auth/google/login")
            query = parse_qs(urlsplit(start.headers["location"]).query)
            fake.nonce = query["nonce"][0]
            denied = other.get(f"/auth/google/callback?code=fake&state={query['state'][0]}")
            self.assertEqual(denied.status_code, 303)
            self.assertEqual(denied.headers["location"], "/pilot/login")
            self.assertEqual(other.get("/agents").status_code, 303)


class GoogleConfigTests(unittest.TestCase):
    def env(self, directory):
        return {
            "RAILWAY_PUBLIC_DOMAIN": "agentcollab-staging.up.railway.app",
            "RAILWAY_ENVIRONMENT_NAME": "staging",
            "RAILWAY_VOLUME_MOUNT_PATH": directory,
            "PORT": "3000",
            "AGENTCOLLAB_OWNER_PASSWORD_SHA256": "a" * 64,
        }

    def test_google_pair_must_be_complete_and_well_formed(self):
        with TemporaryDirectory() as directory:
            base = self.env(directory)
            with self.assertRaises(ValueError):
                StagingConfig.from_environment(base | {"AGENTCOLLAB_GOOGLE_CLIENT_ID": CLIENT_ID})
            with self.assertRaises(ValueError):
                StagingConfig.from_environment(base | {"AGENTCOLLAB_GOOGLE_CLIENT_SECRET": "secret"})
            with self.assertRaises(ValueError):
                StagingConfig.from_environment(base | {
                    "AGENTCOLLAB_GOOGLE_CLIENT_ID": "not-a-google-client",
                    "AGENTCOLLAB_GOOGLE_CLIENT_SECRET": "secret",
                })
            config = StagingConfig.from_environment(base | {
                "AGENTCOLLAB_GOOGLE_CLIENT_ID": CLIENT_ID,
                "AGENTCOLLAB_GOOGLE_CLIENT_SECRET": "secret",
            })
            self.assertTrue(config.google_sign_in)
            self.assertFalse(StagingConfig.from_environment(base).google_sign_in)


if __name__ == "__main__":
    unittest.main()
