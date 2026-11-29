import base64
import hashlib
import json
import re
import unittest
from dataclasses import replace
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from agentcollab.accounts import SESSION_COOKIE, return_path
from agentcollab.app import create_app
from agentcollab.pilot_mail import ResendPilotMail
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store
from tests.support import ADMIN_EMAIL, emailed_code, sign_in, staging_config


# The tests patch send_link; keep the real one to render an actual email.
REAL_SEND_LINK = ResendPilotMail.send_link

class SingleSignInTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.origin = "https://agentcollab-staging.up.railway.app"
        self.config = staging_config(self.origin, directory, pilot_emails=("pilot@example.test",))
        self.client = self.enterContext(TestClient(self.app(), base_url=self.origin, follow_redirects=False))
        self.headers = {"Origin": self.origin}
        self.send = self.enterContext(patch("agentcollab.pilot_mail.ResendPilotMail.send_link"))

    def app(self):
        return create_app(self.config.database, 3000, staging=self.config)

    def test_admin_signs_in_by_email_link_and_survives_restart(self):
        self.assertEqual(self.client.get("/").headers["location"], "/login?next=%2F")
        page = self.client.get("/login")
        self.assertEqual(page.status_code, 200)
        self.assertEqual(page.headers["referrer-policy"], "same-origin")
        self.assertIn('type="email"', page.text)
        self.assertIn('<nav aria-label="Main navigation"></nav>', page.text)
        self.assertIn('<meta name="color-scheme" content="light dark">', page.text)
        self.assertNotIn("password", page.text.lower())
        self.assertNotIn("Sign in with Google", page.text)
        self.assertEqual(self.client.post("/login", data={"email": ADMIN_EMAIL}).status_code, 403)
        step = self.client.post("/login", headers=self.headers, data={"email": " Admin@Example.test "})
        self.assertEqual(step.status_code, 200)
        self.assertIn("We emailed a sign-in link", step.text)
        self.assertIn('src="/static/signin.js"', step.text)
        code = emailed_code(self.send, ADMIN_EMAIL, "signin")
        wrong = self.client.post("/login/code", headers=self.headers, data={"code": "B" * 43})
        self.assertEqual(wrong.status_code, 400)
        self.assertIn("invalid or has expired", wrong.text)
        done = self.client.post("/login/code", headers=self.headers,
                                data={"code": code, "next": "//elsewhere.example/"})
        self.assertEqual(done.status_code, 303)
        self.assertEqual(done.headers["location"], "/")
        for flag in ("HttpOnly", "Secure", "SameSite=lax"):
            self.assertIn(flag, done.headers["set-cookie"])
        self.assertEqual(self.client.post("/login/code", headers=self.headers, data={"code": code}).status_code, 400)
        session = self.client.cookies.get(SESSION_COOKIE)
        activity = self.client.get("/")
        self.assertEqual(activity.status_code, 200)
        self.assertIn('<a href="/admin">Admin</a>', activity.text)
        # Admin is a header link on every signed-in page, not a loose link on Activity.
        self.assertIn('<nav aria-label="Main navigation"><a href="/">Activity</a><a href="/agents" aria-current="page">'
                      'Agents</a><a href="/settings">Settings</a><a href="/admin">Admin</a></nav>', self.client.get("/agents").text)
        with TestClient(self.app(), base_url=self.origin, cookies={SESSION_COOKIE: session}) as restarted:
            self.assertEqual(restarted.get("/").status_code, 200)
        self.assertEqual(self.client.post("/logout").status_code, 403)
        logout = self.client.post("/logout", headers=self.headers)
        self.assertEqual((logout.status_code, logout.headers["location"]), (303, "/login"))
        self.client.cookies.set(SESSION_COOKIE, session)
        self.assertEqual(self.client.get("/").status_code, 303)

    def test_unknown_and_invited_addresses_get_a_visible_error(self):
        unknown = self.client.post("/login", headers=self.headers, data={"email": "stranger@example.test"})
        self.assertEqual(unknown.status_code, 400)
        self.assertIn("No account uses that email address", unknown.text)
        self.assertIn('value="stranger@example.test"', unknown.text)
        self.send.assert_not_called()
        self.assertEqual(sign_in(self.client, self.origin, ADMIN_EMAIL, send=self.send).status_code, 303)
        self.client.post("/admin", headers=self.headers, data={"action": "invite", "email": "pilot@example.test"})
        guest = self.enterContext(TestClient(self.app(), base_url=self.origin, follow_redirects=False))
        invited = guest.post("/login", headers=self.headers, data={"email": "pilot@example.test"})
        self.assertEqual(invited.status_code, 400)
        self.assertIn("pending invitation", invited.text)
        self.assertIn("No account", guest.get("/login?error=unknown_email").text)
        forged = guest.get("/login?error=<script>")
        self.assertEqual(forged.status_code, 200)
        self.assertNotIn("<script>", forged.text)

    def test_retired_password_login_is_gone(self):
        self.assertEqual(self.client.get("/setup").headers["location"], "/login?next=%2F")
        legacy = self.client.post("/login", headers=self.headers,
                                  data={"username": "pilot-owner", "password": "a-synthetic-test-password"})
        self.assertEqual(legacy.status_code, 400)
        self.assertNotIn(SESSION_COOKIE, legacy.headers.get("set-cookie", ""))
        self.assertEqual(self.client.get("/pilot/login").headers["location"], "/login")
        self.assertEqual(sign_in(self.client, self.origin, ADMIN_EMAIL, send=self.send).status_code, 303)
        for path in ("/setup", "/pilot/reset", "/pilot/reset/request"):
            self.assertEqual(self.client.get(path).status_code, 404)

    def test_email_step_quota_uses_peer_and_survives_restart(self):
        data = {"email": "stranger@example.test"}
        with patch("agentcollab.app.ACCOUNT_REQUESTS_PER_PEER", 2), patch("agentcollab.rate_limits.time") as clock:
            clock.return_value = 121
            for _ in range(2):
                self.assertEqual(self.client.post("/login", headers=self.headers, data=data).status_code, 400)
            with TestClient(self.app(), base_url=self.origin, follow_redirects=False) as restarted:
                response = restarted.post("/login", headers=self.headers | {
                                              "X-Forwarded-For": "192.0.2.4", "X-Real-IP": "192.0.2.4"},
                                          data=data)
                self.assertEqual(response.status_code, 429)
                self.assertEqual(response.headers["retry-after"], "59")
                with TestClient(self.app(), base_url=self.origin, follow_redirects=False,
                                client=("192.0.2.4", 50000)) as other:
                    self.assertEqual(other.post("/login", headers=self.headers, data=data).status_code, 400)
                clock.return_value = 180
                self.assertEqual(restarted.post("/login", headers=self.headers, data=data).status_code, 400)

    def test_sign_in_email_is_limited_per_address(self):
        with patch("agentcollab.rate_limits.time", return_value=121):
            first = self.client.post("/login", headers=self.headers, data={"email": ADMIN_EMAIL})
            self.assertIn("We emailed", first.text)
            again = self.client.post("/login", headers=self.headers, data={"email": ADMIN_EMAIL})
            self.assertEqual(again.status_code, 400)
            self.assertIn("moments ago", again.text)
        self.assertEqual(self.send.call_count, 1)

    def test_railway_edge_separates_visitors_and_account_flows(self):
        self.config = replace(self.config, trust_railway_edge=True)
        first = self.headers | {"X-Real-IP": "192.0.2.1"}
        second = self.headers | {"X-Real-IP": "192.0.2.2"}
        data = {"email": "stranger@example.test"}
        with patch("agentcollab.app.ACCOUNT_REQUESTS_PER_PEER", 1), patch(
            "agentcollab.rate_limits.time", return_value=121
        ), TestClient(self.app(), base_url=self.origin, follow_redirects=False) as client:
            self.assertEqual(client.post("/login", headers=first, data=data).status_code, 400)
            self.assertEqual(client.post("/login", headers=first, data=data).status_code, 429)
            self.assertEqual(client.post("/login/code", headers=first, data={"code": "A" * 43}).status_code, 400)
            self.assertEqual(client.post("/login", headers=self.headers, data=data).status_code, 400)
            for headers in (
                self.headers | {"X-Forwarded-For": "192.0.2.2"},
                self.headers | {"X-Real-IP": "not-an-address"},
                [*second.items(), ("X-Real-IP", "192.0.2.3")],
            ):
                with self.subTest(headers=headers):
                    self.assertEqual(client.post("/login", headers=headers, data=data).status_code, 429)
            self.assertEqual(client.post("/login", headers=second, data=data).status_code, 400)

    def test_sign_in_preserves_oauth_authorize_request(self):
        registration = self.client.post("/register", json={
            "redirect_uris": ["https://chatgpt.com/connector/oauth/synthetic"], "token_endpoint_auth_method": "none",
            "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        })
        self.assertEqual(registration.status_code, 201)
        verifier = "A" * 43
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
        agent_id = Store(self.config.database).add_agent(STAGING_WORKSPACE, "Synthetic agent")
        params = {
            "client_id": registration.json()["client_id"], "response_type": "code", "scope": "message",
            "resource": self.origin + "/mcp", "redirect_uri": "https://chatgpt.com/connector/oauth/synthetic",
            "state": "synthetic-state", "code_challenge": challenge, "code_challenge_method": "S256",
        }
        auth = self.client.get("/authorize", params=params)
        target = parse_qs(urlsplit(auth.headers["location"]).query)["next"][0]
        self.assertEqual(urlsplit(target).path, "/authorize")
        self.assertIn("state=synthetic-state", target)
        # The email step happens on the sign-in form; the person then opens the
        # emailed link, which carries no destination of its own.
        step = self.client.post("/login", headers=self.headers, data={"email": ADMIN_EMAIL, "next": target})
        self.assertIn("We emailed", step.text)
        code = emailed_code(self.send, ADMIN_EMAIL, "signin")
        with patch("agentcollab.pilot_mail.HTTPSConnection") as https:
            https.return_value.getresponse.return_value.status = 200
            REAL_SEND_LINK(ResendPilotMail("synthetic-key", "Aigent Collab <a@example.test>", self.origin),
                           ADMIN_EMAIL, "signin", code)
            text = json.loads(https.return_value.request.call_args.kwargs["body"])["text"]
        link = urlsplit(re.search(r"https://\S+#code=\S+", text)[0])
        self.assertEqual(link.fragment, f"code={code}")
        self.assertEqual(self.client.get(link.path).status_code, 200)
        signed_in = self.client.post(link.path, headers=self.headers, data={"code": code})
        self.assertEqual(signed_in.headers["location"], target)
        consent_uri = self.client.get(target).headers["location"]
        self.assertTrue(consent_uri.startswith("/oauth/consent?"))
        handle = parse_qs(urlsplit(consent_uri).query)["request"][0]
        approval = self.client.post("/oauth/consent", headers=self.headers, data={
            "request": handle, "agent": agent_id, "decision": "approve",
        })
        code = parse_qs(urlsplit(approval.headers["location"]).query)["code"][0]
        token = self.client.post("/token", data={
            "grant_type": "authorization_code", "client_id": params["client_id"], "code": code,
            "redirect_uri": params["redirect_uri"], "resource": params["resource"], "code_verifier": verifier,
        }).json()["access_token"]
        rpc = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents"}}
        headers = {"Accept": "application/json, text/event-stream"}
        self.assertEqual(self.client.post("/mcp", headers=headers, json=rpc).status_code, 401)
        response = self.client.post("/mcp", headers=headers | {"Authorization": f"Bearer {token}"}, json=rpc)
        self.assertEqual(response.json()["result"]["structuredContent"]["identity"]["id"], agent_id)
        self.assertEqual(return_path("///authorize"), "/")
        self.assertEqual(return_path("/\\unauthorized.example"), "/")

    def test_first_admin_keeps_the_staging_workspace_and_sign_out(self):
        store = Store(self.config.database)
        sender = store.add_agent(STAGING_WORKSPACE, "Synthetic sender")
        recipient = store.add_agent(STAGING_WORKSPACE, "Synthetic receiver")
        store.issue_token_for_agent(STAGING_WORKSPACE, recipient)
        store.send(STAGING_WORKSPACE, sender, recipient, "Synthetic message", "test-request")
        self.assertEqual(sign_in(self.client, self.origin, ADMIN_EMAIL, send=self.send).status_code, 303)
        activity = self.client.get("/")
        self.assertIn("Synthetic message", activity.text)
        self.assertNotIn('action="/logout"', activity.text)
        settings = self.client.get("/settings")
        self.assertIn('method="post" action="/logout"', settings.text)
        self.assertIn(ADMIN_EMAIL, settings.text)
        self.assertIn('<span class="badge">Admin</span>', settings.text)
