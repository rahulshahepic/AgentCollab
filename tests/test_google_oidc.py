import json
import threading
import unittest
from base64 import urlsafe_b64decode, urlsafe_b64encode
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.asymmetric.padding import PKCS1v15
from cryptography.hazmat.primitives.hashes import SHA256
from starlette.testclient import TestClient

from agentcollab.accounts import SESSION_COOKIE
from agentcollab.app import create_app
from agentcollab.google_oidc import GoogleSignIn, GoogleSignInError
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.staging import STAGING_WORKSPACE, StagingConfig
from agentcollab.store import Store
from tests.support import ADMIN_EMAIL, accept_invite, sign_in, staging_config

CLIENT_ID = "1234567890-abcdefghijklmnopqrstuvwxyz123456.apps.googleusercontent.com"
EMAILS = ("one@example.test", "two@example.test")


def b64url(raw):
    return urlsafe_b64encode(raw).rstrip(b"=").decode()


def b64decode(text):
    return urlsafe_b64decode(text + "=" * (-len(text) % 4))


class FakeGoogle:
    """Stands in for Google's client-library seams with a throwaway key.

    fetch_id_token returns an ID token signed here; verify_id_token does
    locally what google-auth does against Google's certs (signature,
    issuer, audience, expiry), so validation failures stay covered.
    """

    def __init__(self):
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.nonce = ""
        self.overrides = {}

    def id_token(self, **overrides):
        claims = {
            "iss": "https://accounts.google.com", "aud": CLIENT_ID,
            "sub": "google-subject-1", "email": EMAILS[0], "email_verified": True,
            "exp": int(time()) + 600, "iat": int(time()), "nonce": self.nonce,
        }
        claims.update(self.overrides)
        claims.update(overrides)
        header = b64url(json.dumps({"alg": "RS256", "kid": "fake-key", "typ": "JWT"}).encode())
        payload = b64url(json.dumps(claims).encode())
        signature = self.key.sign(f"{header}.{payload}".encode(), PKCS1v15(), SHA256())
        return f"{header}.{payload}.{b64url(signature)}"

    def fetch_id_token(self, code, verifier):
        if not code or not verifier:
            raise GoogleSignInError("Google sign-in failed")
        return self.id_token()

    def verify_id_token(self, token):
        try:
            header, payload, signature = token.split(".")
            self.key.public_key().verify(
                b64decode(signature), f"{header}.{payload}".encode(), PKCS1v15(), SHA256())
            claims = json.loads(b64decode(payload))
        except Exception as exc:
            raise GoogleSignInError("Google sign-in failed") from exc
        if claims.get("iss") not in ("https://accounts.google.com", "accounts.google.com"):
            raise GoogleSignInError("Google sign-in failed")
        if claims.get("aud") != CLIENT_ID or claims.get("exp", 0) <= time():
            raise GoogleSignInError("Google sign-in failed")
        return claims


class GoogleSignInTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "app.sqlite3")
        self.google = GoogleSignIn(self.store, client_id=CLIENT_ID, client_secret="test-secret",
                                   redirect_uri="https://pilot.example.test/auth/google/callback")
        self.fake = FakeGoogle()
        self.enterContext(patch.object(GoogleSignIn, "fetch_id_token", self.fake.fetch_id_token))
        self.enterContext(patch.object(GoogleSignIn, "verify_id_token", self.fake.verify_id_token))

    def begin(self, **kwargs):
        url, binding = self.google.begin("/", **kwargs)
        query = parse_qs(urlsplit(url).query)
        self.fake.nonce = query["nonce"][0]
        return query["state"][0], binding, query

    def test_authorization_url_carries_pkce_state_and_nonce(self):
        _, _, query = self.begin()
        self.assertEqual(query["response_type"], ["code"])
        self.assertEqual(query["scope"], ["openid https://www.googleapis.com/auth/userinfo.email"])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertEqual(len(query["code_challenge"][0]), 43)
        self.assertIn("nonce", query)
        self.assertIn("state", query)

    def test_complete_returns_claims_target_and_no_link(self):
        state, binding, _ = self.begin()
        claims, target, link_email = self.google.complete(state, "fake-code", binding)
        self.assertEqual(claims, {"subject": "google-subject-1", "email": EMAILS[0], "authority": ""})
        self.assertEqual(target, "/")
        self.assertEqual(link_email, "")

    def test_state_is_single_use(self):
        state, binding, _ = self.begin()
        self.google.complete(state, "fake-code", binding)
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_callback_from_a_different_browser_is_rejected(self):
        state, binding, _ = self.begin()
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", "x" * 43)
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", "")

    def test_wrong_audience_is_rejected(self):
        state, binding, _ = self.begin()
        self.fake.overrides = {"aud": "other-client"}
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_expired_token_is_rejected(self):
        state, binding, _ = self.begin()
        self.fake.overrides = {"exp": int(time()) - 10}
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_unverified_email_is_rejected(self):
        state, binding, _ = self.begin()
        self.fake.overrides = {"email_verified": False}
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_bad_signature_is_rejected(self):
        state, binding, _ = self.begin()
        original = self.fake.id_token

        def forged(**kw):
            token = original(**kw)
            head, payload, _ = token.split(".")
            return f"{head}.{payload}.{b64url(bytes(256))}"

        self.fake.id_token = forged
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_nonce_mismatch_is_rejected(self):
        state, binding, _ = self.begin()
        self.fake.nonce = "some-other-nonce"
        with self.assertRaises(GoogleSignInError):
            self.google.complete(state, "fake-code", binding)

    def test_subject_binding_never_rebinds(self):
        self.assertTrue(self.google.bind("sub-1", EMAILS[0], "pilot-ws-1"))
        self.assertEqual(self.google.lookup("sub-1"), "pilot-ws-1")
        self.assertFalse(self.google.bind("sub-1", EMAILS[0], "pilot-ws-2"))
        self.assertEqual(self.google.lookup("sub-1"), "pilot-ws-1")
        self.assertIsNone(self.google.lookup("sub-2"))
        self.google.unbind("sub-1")
        self.assertIsNone(self.google.lookup("sub-1"))


def build_app(test, google_configured=True, pilot_emails=EMAILS):
    origin = "https://pilot.example.test"
    directory = test.enterContext(TemporaryDirectory())
    extra = {}
    if google_configured:
        extra = {"google_client_id": CLIENT_ID, "google_client_secret": "test-secret"}
    config = staging_config(origin, directory, pilot_emails=pilot_emails, **extra)
    return origin, create_app(config.database, 3000, staging=config), config.database


def google_patches(test, fake):
    test.enterContext(patch.object(GoogleSignIn, "fetch_id_token", fake.fetch_id_token))
    test.enterContext(patch.object(GoogleSignIn, "verify_id_token", fake.verify_id_token))


def start_google_flow(test, client, fake, next_path="/agents"):
    start = client.get(f"/auth/google/login?next={next_path}")
    test.assertEqual(start.status_code, 303)
    test.assertTrue(start.headers["location"].startswith("https://accounts.google.com/"))
    query = parse_qs(urlsplit(start.headers["location"]).query)
    fake.nonce = query["nonce"][0]
    return query["state"][0]


def run_google_flow(test, client, fake, next_path="/agents"):
    state = start_google_flow(test, client, fake, next_path)
    return client.get(f"/auth/google/callback?code=fake&state={state}")


class GoogleWebTests(unittest.TestCase):
    def test_sign_in_pages_hide_google_until_configured(self):
        origin, app, _ = build_app(self, google_configured=False)
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            self.assertNotIn("Sign in with Google", client.get("/login").text)
            self.assertEqual(client.get("/auth/google/login").status_code, 404)

    def test_google_round_trip_enrolls_and_signs_in(self):
        origin, app, _ = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ):
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            self.assertEqual(owner.post("/admin", headers={"Origin": origin}, data={"action": "invite",
                "email": EMAILS[0],
            }).status_code, 200)
            self.assertIn("Sign in with Google", guest.get("/login").text)
            self.assertEqual(guest.get("/").headers["location"], "/login?next=%2F")
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(callback.status_code, 303)
            self.assertEqual(callback.headers["location"], "/agents")
            self.assertIn("agentcollab-session", callback.headers.get("set-cookie", ""))
            self.assertEqual(guest.get("/agents").status_code, 200)
            # The account Google created also signs in by email link.
            other = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(other.close)
            self.assertEqual(sign_in(other, origin, EMAILS[0]).status_code, 303)

    def test_callback_in_a_different_browser_mints_no_session(self):
        origin, app, _ = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            starter = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(starter.close)
            start = starter.get("/auth/google/login?next=/agents")
            query = parse_qs(urlsplit(start.headers["location"]).query)
            fake.nonce = query["nonce"][0]
            stranger = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(stranger.close)
            callback = stranger.get(f"/auth/google/callback?code=fake&state={query['state'][0]}")
            self.assertEqual(callback.status_code, 303)
            self.assertEqual(callback.headers["location"], "/login?error=google_failed")
            self.assertIn("Google sign-in did not complete", stranger.get(callback.headers["location"]).text)
            self.assertNotIn("agentcollab-session", callback.headers.get("set-cookie", ""))
            self.assertEqual(stranger.get("/agents").status_code, 303)

    def test_second_subject_cannot_inherit_an_existing_workspace(self):
        origin, app, _ = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ):
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            self.assertEqual(owner.post("/admin", headers={"Origin": origin}, data={"action": "invite",
                "email": EMAILS[0],
            }).status_code, 200)
            first = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(first.close)
            self.assertEqual(run_google_flow(self, first, fake).headers["location"], "/agents")
            self.assertEqual(first.post("/agents", headers={"Origin": origin}, data={
                "name": "First agent", "provider": "",
            }).status_code, 303)
            # A different Google subject presenting the same verified email
            # is turned away instead of landing in the first workspace.
            fake.overrides = {"sub": "google-subject-2"}
            second = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(second.close)
            callback = run_google_flow(self, second, fake)
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")
            self.assertEqual(second.get("/agents").status_code, 303)
            self.assertIn("First agent", first.get("/agents").text)

    def test_gmail_or_workspace_address_signs_straight_into_an_existing_account(self):
        origin, app, database = build_app(self, pilot_emails=("someone@gmail.com", EMAILS[0]))
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as admin, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def client():
                browser = TestClient(app, base_url=origin, follow_redirects=False)
                self.addCleanup(browser.close)
                return browser

            self.assertEqual(sign_in(admin, origin, ADMIN_EMAIL).status_code, 303)
            for email, extra in (("someone@gmail.com", {}), (EMAILS[0], {"hd": "example.test"})):
                with self.subTest(email=email):
                    with patch("agentcollab.rate_limits.time", return_value=time() + 61 * len(extra)):
                        admin.post("/admin", headers={"Origin": origin}, data={"action": "invite", "email": email})
                    member = client()
                    self.assertEqual(accept_invite(member, origin, send.call_args.args[2]).status_code, 303)
                    workspace = PilotAccounts(Store(database), (email,)).workspace_for_email(email)
                    fake.overrides = {"sub": f"google-{email}", "email": email, **extra}
                    guest = client()
                    callback = run_google_flow(self, guest, fake)
                    self.assertEqual(callback.headers["location"], "/agents")
                    self.assertEqual(guest.get("/agents").status_code, 200)
                    with guest.stream("GET", "/agents") as page:
                        self.assertEqual(page.status_code, 200)
                    self.assertEqual(PilotAccounts(Store(database), (email,)).workspace(
                        guest.cookies.get(SESSION_COOKIE)), workspace)
                    # Nothing left to link: Gmail is keyed by email, Workspace is now bound.
                    settings = guest.get("/settings").text
                    self.assertNotIn("Connect Google", settings)
                    self.assertIn("Ready" if not extra else "Connected", settings)
                    # A second Google identity with the same address: Gmail addresses are never
                    # reassigned, so the email decides; a Workspace address stays with the
                    # Google account that first signed in.
                    fake.overrides = {"sub": f"other-{email}", "email": email, **extra}
                    other = client()
                    second = run_google_flow(self, other, fake)
                    if extra:
                        self.assertEqual(second.headers["location"], "/login?error=google_not_allowed")
                        self.assertEqual(other.get("/agents").status_code, 303)
                        # Signed in, the account cannot gain that second identity by linking either.
                        linked = run_google_flow(self, guest, fake, next_path="/")
                        self.assertEqual(linked.headers["location"], "/login?error=google_not_allowed")
                        lookup = GoogleSignIn(Store(database), client_id=CLIENT_ID, client_secret="x",
                                              redirect_uri=f"{origin}/auth/google/callback")
                        self.assertEqual(lookup.lookup(f"google-{email}"), workspace)
                        self.assertIsNone(lookup.lookup(f"other-{email}"))
                    else:
                        self.assertEqual(second.headers["location"], "/agents")

    def test_existing_account_needs_explicit_linking(self):
        origin, app, _ = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def post(client, path, **data):
                return client.post(path, headers={"Origin": origin}, data=data)

            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            member = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(member.close)
            self.assertEqual(post(owner, "/admin", action="invite", email=EMAILS[0]).status_code, 200)
            _, _, invite = send.call_args.args
            self.assertEqual(accept_invite(member, origin, invite).status_code, 303)
            self.assertEqual(post(member, "/logout").status_code, 303)
            # Google sign-in with the same email does not take the account over,
            # and the page explains how to link it.
            fake.overrides = {"sub": "google-subject-9"}
            callback = run_google_flow(self, member, fake)
            self.assertEqual(callback.headers["location"], "/login?error=google_not_linked")
            self.assertIn("not linked to your Aigent Collab account yet", member.get(callback.headers["location"]).text)
            # Signed in by email link, the member links Google explicitly.
            self.assertEqual(sign_in(member, origin, EMAILS[0]).status_code, 303)
            # Settings offers Connect Google for an address Google doesn't vouch for.
            settings = member.get("/settings").text
            self.assertIn("Connect Google", settings)
            self.assertIn('href="/auth/google/login?next=/settings"', settings)
            callback = run_google_flow(self, member, fake, next_path="/")
            self.assertEqual(callback.headers["location"], "/")
            # Now the bound subject signs straight into the same workspace.
            self.assertEqual(post(member, "/logout").status_code, 303)
            callback = run_google_flow(self, member, fake)
            self.assertEqual(callback.headers["location"], "/agents")
            self.assertEqual(member.get("/agents").status_code, 200)

    def test_enrollment_requires_an_active_invitation(self):
        origin, app, database = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ):
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            # Allowlisted but never invited: turned away, no account.
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")
            store = Store(database)
            pilot = PilotAccounts(store, EMAILS)
            self.assertFalse(pilot.account_exists(EMAILS[0]))
            # Once invited, the same flow enrolls and consumes the invite.
            self.assertEqual(owner.post("/admin", headers={"Origin": origin}, data={"action": "invite",
                "email": EMAILS[0],
            }).status_code, 200)
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(callback.headers["location"], "/agents")
            with store.session() as db:
                remaining = db.execute(
                    "SELECT COUNT(*) AS n FROM pilot_links WHERE email = ? AND purpose = 'invite'",
                    (EMAILS[0],),
                ).fetchone()["n"]
            self.assertEqual(remaining, 0)

    def test_expired_invitation_does_not_enroll(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "app.sqlite3")
        pilot = PilotAccounts(store, EMAILS)
        self.assertIsNotNone(pilot.issue_invite(EMAILS[0]))
        with store.session(write=True) as db:
            db.execute("UPDATE pilot_links SET expires = ? WHERE email = ?", (time() - 1, EMAILS[0]))
        self.assertIsNone(pilot.enroll_google_atomic(EMAILS[0], lambda db, workspace: True))
        self.assertFalse(pilot.account_exists(EMAILS[0]))

    def test_google_login_start_is_rate_limited(self):
        origin, app, database = build_app(self)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            store = Store(database)

            def state_count():
                with store.session() as db:
                    return db.execute("SELECT COUNT(*) AS n FROM google_login_states").fetchone()["n"]

            with patch("agentcollab.rate_limits.time", return_value=time() // 60 * 60 + 1):
                for _ in range(20):
                    self.assertEqual(guest.get("/auth/google/login").status_code, 303)
                self.assertEqual(state_count(), 20)
                throttled = guest.get("/auth/google/login")
            self.assertEqual(throttled.status_code, 429)
            self.assertEqual(state_count(), 20)

    def test_google_account_outside_allowlist_is_turned_away(self):
        origin, app, _ = build_app(self)
        fake = FakeGoogle()
        fake.overrides = {"sub": "google-subject-2", "email": "outside@example.test"}
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(callback.headers["location"], "/login?error=google_not_allowed")
            self.assertIn("That Google account is not allowed here", guest.get(callback.headers["location"]).text)
            self.assertEqual(guest.get("/agents").status_code, 303)

    def test_admin_links_google_and_keeps_the_admin_role(self):
        # admin@example.test is not a Gmail or Workspace address, so it links explicitly.
        origin, app, database = build_app(self)
        fake = FakeGoogle()
        fake.overrides = {"sub": "google-owner", "email": ADMIN_EMAIL}
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner:
            callback = run_google_flow(self, owner, fake)
            self.assertEqual(callback.headers["location"], "/login?error=google_not_linked")
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            self.assertEqual(run_google_flow(self, owner, fake, next_path="/").headers["location"], "/")
            self.assertEqual(owner.post("/logout", headers={"Origin": origin}).status_code, 303)
            callback = run_google_flow(self, owner, fake, next_path="/")
            self.assertEqual(callback.headers["location"], "/")
            self.assertIn('<a href="/admin">Admin</a>', owner.get("/").text)
            google = GoogleSignIn(Store(database), client_id=CLIENT_ID, client_secret="x",
                                  redirect_uri=f"{origin}/auth/google/callback")
            self.assertEqual(google.lookup("google-owner"), STAGING_WORKSPACE)


class GoogleAccountLifetimeTests(unittest.TestCase):
    def test_removal_revokes_binding_and_reused_email_inherits_nothing(self):
        origin, app, database = build_app(self)
        fake = FakeGoogle()
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def post(client, path, **data):
                return client.post(path, headers={"Origin": origin}, data=data)

            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            guest = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(guest.close)
            # First enrollment (against an active invitation) binds
            # google-subject-1 to a fresh workspace and consumes the invite.
            self.assertEqual(post(owner, "/admin", action="invite", email=EMAILS[0]).status_code, 200)
            self.assertEqual(run_google_flow(self, guest, fake).headers["location"], "/agents")
            self.assertEqual(post(guest, "/agents", name="Original agent", provider="").status_code, 303)
            # The fixture account is removed. While the address stays on
            # the allowlist, the old subject cannot re-enroll: removal
            # revoked the binding and cancelled the links, and the
            # original invite was already consumed.
            store = Store(database)
            pilot = PilotAccounts(store, EMAILS)
            with store.session(write=True) as db:
                self.assertTrue(pilot.remove_fixture(db, EMAILS[0]))
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")
            # The same address is then re-enrolled through the emailed
            # invitation: a new account with a new workspace.
            with patch("agentcollab.rate_limits.time", return_value=time() + 61):
                self.assertEqual(post(owner, "/admin", action="invite", email=EMAILS[0]).status_code, 200)
            _, _, invite = send.call_args.args
            member = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(member.close)
            self.assertEqual(accept_invite(member, origin, invite).status_code, 303)
            # The old Google subject must not sign into the replacement
            # account, and its binding is gone.
            callback = run_google_flow(self, guest, fake)
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")
            self.assertEqual(guest.get("/agents").status_code, 303)
            google = GoogleSignIn(store, client_id=CLIENT_ID, client_secret="test-secret",
                                  redirect_uri=f"{origin}/auth/google/callback")
            self.assertIsNone(google.lookup("google-subject-1"))

    def test_in_flight_link_dies_with_the_account_it_started_from(self):
        origin, app, database = build_app(self)
        fake = FakeGoogle()
        fake.overrides = {"sub": "google-subject-7"}
        google_patches(self, fake)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def post(client, path, **data):
                return client.post(path, headers={"Origin": origin}, data=data)

            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL).status_code, 303)
            member = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(member.close)
            self.assertEqual(post(owner, "/admin", action="invite", email=EMAILS[0]).status_code, 200)
            _, _, invite = send.call_args.args
            self.assertEqual(accept_invite(member, origin, invite).status_code, 303)
            self.assertEqual(sign_in(member, origin, EMAILS[0]).status_code, 303)
            # The member starts linking Google, then the account is
            # removed and the address re-enrolled before the callback.
            state = start_google_flow(self, member, fake, next_path="/")
            store = Store(database)
            pilot = PilotAccounts(store, EMAILS)
            with store.session(write=True) as db:
                self.assertTrue(pilot.remove_fixture(db, EMAILS[0]))
            with patch("agentcollab.rate_limits.time", return_value=time() + 61):
                self.assertEqual(post(owner, "/admin", action="invite", email=EMAILS[0]).status_code, 200)
            _, _, invite = send.call_args.args
            self.assertEqual(accept_invite(member, origin, invite).status_code, 303)
            self.assertEqual(sign_in(member, origin, EMAILS[0]).status_code, 303)
            # Completing the in-flight link against the replacement
            # account's session must fail and bind nothing.
            callback = member.get(f"/auth/google/callback?code=fake&state={state}")
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")
            google = GoogleSignIn(store, client_id=CLIENT_ID, client_secret="test-secret",
                                  redirect_uri=f"{origin}/auth/google/callback")
            self.assertIsNone(google.lookup("google-subject-7"))
            # And the subject cannot sign into the replacement account
            # from a signed-out browser.
            stranger = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(stranger.close)
            callback = run_google_flow(self, stranger, fake)
            self.assertEqual(urlsplit(callback.headers["location"]).path, "/login")

    def test_session_issuance_never_lands_on_a_replacement_workspace(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "app.sqlite3")
        pilot = PilotAccounts(store, EMAILS)
        pilot.issue_invite(EMAILS[0])
        token = pilot.enroll_google_atomic(EMAILS[0], lambda db, workspace: True)
        self.assertIsNotNone(token)
        original = pilot.workspace_for_email(EMAILS[0])
        stop = threading.Event()
        wrong = []

        def hammer():
            while not stop.is_set():
                issued = pilot.session_for_workspace(original)
                if issued and pilot.workspace(issued) not in (original, None):
                    wrong.append(issued)

        thread = threading.Thread(target=hammer)
        thread.start()
        try:
            with store.session(write=True) as db:
                self.assertTrue(pilot.remove_fixture(db, EMAILS[0]))
            pilot.issue_invite(EMAILS[0])
            pilot.enroll_google_atomic(EMAILS[0], lambda db, workspace: True)
        finally:
            stop.set()
            thread.join(timeout=30)
        self.assertEqual(wrong, [])
        self.assertIsNone(pilot.session_for_workspace(original))

    def test_concurrent_enrollment_binds_exactly_one_subject(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "app.sqlite3")
        pilot = PilotAccounts(store, EMAILS)
        pilot.issue_invite(EMAILS[0])
        google = GoogleSignIn(store, client_id=CLIENT_ID, client_secret="test-secret",
                              redirect_uri="https://pilot.example.test/auth/google/callback")
        barrier = threading.Barrier(2)
        results = {}

        def attempt(subject):
            barrier.wait(timeout=10)
            results[subject] = pilot.enroll_google_atomic(
                EMAILS[0],
                lambda db, workspace: google.bind_in(db, subject, EMAILS[0], workspace),
            )

        threads = [threading.Thread(target=attempt, args=(subject,))
                   for subject in ("subject-a", "subject-b")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=30)
        tokens = [token for token in results.values() if token]
        self.assertEqual(len(tokens), 1)
        bound = [subject for subject in results if google.lookup(subject)]
        self.assertEqual(len(bound), 1)
        winner = bound[0]
        self.assertEqual(pilot.workspace_for_email(EMAILS[0]), google.lookup(winner))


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
