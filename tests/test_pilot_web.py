import base64
import json
import re
from hashlib import sha256
import unittest
from http.client import HTTPException
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from starlette.testclient import TestClient

from agentcollab.app import create_app
from agentcollab.pilot_mail import MailUnavailable, ResendPilotMail
from tests.support import ADMIN_EMAIL, emailed_code, sign_in, staging_config


class PilotBrowserTests(unittest.TestCase):
    def test_agents_page_pause_and_resume(self):
        origin = "https://pilot.example.test"
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=())
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL, send=send).status_code, 303)
            from agentcollab.staging import STAGING_WORKSPACE
            from agentcollab.store import Store
            agent_id = Store(config.database).add_agent(STAGING_WORKSPACE, "Pausable agent")
            page = owner.get("/agents")
            self.assertIn("Pause delivery", page.text)
            paused = owner.post(f"/agents/{agent_id}/pause", headers={"Origin": origin}, data={})
            self.assertEqual(paused.status_code, 303)
            page = owner.get("/agents")
            self.assertIn("Paused", page.text)
            self.assertIn("Resume delivery", page.text)
            resumed = owner.post(f"/agents/{agent_id}/resume", headers={"Origin": origin}, data={})
            self.assertEqual(resumed.status_code, 303)
            self.assertNotIn("Resume delivery", owner.get("/agents").text)


    def test_settings_delete_account_flow(self):
        origin = "https://pilot.example.test"
        email = "doomed@example.test"
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(email,))
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def post(client, path, **data):
                return client.post(path, headers={"Origin": origin}, data=data)

            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL, send=send).status_code, 303)
            self.assertEqual(post(owner, "/admin", action="invite", email=email).status_code, 200)
            invite = send.call_args.args[2]
            user = TestClient(app, base_url=origin, follow_redirects=False)
            self.addCleanup(user.close)
            self.assertEqual(post(user, "/pilot/invite", code=invite).status_code, 303)
            settings = user.get("/settings")
            self.assertEqual(settings.status_code, 200)
            self.assertIn("Delete account", settings.text)
            wrong = post(user, "/settings/delete-account", confirm_email="other@example.test")
            self.assertEqual(wrong.status_code, 200)
            self.assertIn("Type your account email exactly", wrong.text)
            deleted = post(user, "/settings/delete-account", confirm_email=email)
            self.assertEqual((deleted.status_code, deleted.headers["location"]), (303, "/login"))
            # The session died with the account.
            self.assertEqual(user.get("/settings").status_code, 303)
            from agentcollab.store import Store
            store = Store(config.database)
            with store.session() as db:
                self.assertIsNone(db.execute("SELECT 1 FROM pilot_accounts WHERE email = ?",
                                             (email,)).fetchone())
                self.assertIsNotNone(db.execute("SELECT 1 FROM account_deletions").fetchone())


    def test_invite_sign_in_and_private_workspaces(self):
        origin = "https://pilot.example.test"
        emails = ("one@example.test", "two@example.test", "three@example.test")
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=emails)
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as owner, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            def post(client, path, **data):
                return client.post(path, headers={"Origin": origin}, data=data)

            self.assertEqual(sign_in(owner, origin, ADMIN_EMAIL, send=send).status_code, 303)
            send.reset_mock()
            outside = post(owner, "/admin", action="invite", email="outside@example.test")
            self.assertEqual(outside.status_code, 400)
            self.assertIn("not on the staging allowlist", outside.text)
            send.assert_not_called()
            clients = []
            for i, email in enumerate(emails):
                client = TestClient(app, base_url=origin, follow_redirects=False)
                self.addCleanup(client.close)
                clients.append(client)
                self.assertEqual(post(owner, "/admin", action="invite", email=email).status_code, 200)
                recipient, purpose, invite = send.call_args.args
                self.assertEqual((recipient, purpose), (email, "invite"))
                if i == 0:
                    with patch("agentcollab.rate_limits.time", return_value=time() + 60):
                        send.side_effect = MailUnavailable
                        failed = post(owner, "/admin", action="invite", email=email)
                        self.assertEqual(failed.status_code, 400)
                        self.assertIn("Transactional email failed", failed.text)
                        send.side_effect = None
                accepted = post(client, "/pilot/invite", code=invite)
                self.assertEqual((accepted.status_code, accepted.headers["location"]), (303, "/"))
                self.assertEqual(post(client, "/pilot/invite", code=invite).status_code, 400)
                self.assertEqual(client.post("/logout", headers={"Origin": origin}).status_code, 303)
                self.assertEqual(sign_in(client, origin, email, send=send).status_code, 303)
                self.assertEqual(post(client, "/agents", name=f"Pilot agent {i}").status_code, 303)
                self.assertNotIn('href="/admin"', client.get("/").text)
                self.assertNotIn('href="/admin"', client.get("/agents").text)
                self.assertEqual(post(client, "/admin", email=email).status_code, 403)
                self.assertEqual(client.get("/admin").status_code, 403)
            for i, client in enumerate(clients):
                agents = client.get("/agents").text
                self.assertIn(f"Pilot agent {i}", agents)
                for j in set(range(3)) - {i}:
                    self.assertNotIn(f"Pilot agent {j}", agents)
            self.assertNotIn("Pilot agent", owner.get("/agents").text)
            agent_id = re.search(r"/agents/([^/]+)/credential", clients[0].get("/agents").text)[1]
            self.assertEqual(post(clients[1], f"/agents/{agent_id}/credential", name="").status_code, 400)
            credential = clients[0].post(f"/agents/{agent_id}/credential",
                                         headers={"Origin": origin, "Accept": "application/json"}, data={"name": ""})
            token = credential.json()["token"]
            response = clients[0].post("/mcp", headers={"Authorization": f"Bearer {token}",
                                      "Accept": "application/json, text/event-stream"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents", "arguments": {}},
            })
            self.assertIn("Pilot agent 0", response.text)
            self.assertNotIn("Pilot agent 1", response.text)
            callback = "https://chatgpt.com/connector/oauth/synthetic"
            registration = clients[0].post("/register", json={
                "redirect_uris": [callback], "token_endpoint_auth_method": "none",
                "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
            })
            client_id = registration.json()["client_id"]
            verifier = "A" * 43
            challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
            authorization = clients[0].get("/authorize", params={
                "client_id": client_id, "response_type": "code", "redirect_uri": callback,
                "resource": f"{origin}/mcp", "scope": "message", "code_challenge": challenge,
                "code_challenge_method": "S256", "state": "synthetic",
            })
            consent_url = authorization.headers["location"]
            handle = parse_qs(urlsplit(consent_url).query)["request"][0]
            self.assertNotIn("Pilot agent 1", clients[0].get(consent_url).text)
            approval = post(clients[0], "/oauth/consent", request=handle, agent=agent_id, decision="approve")
            grant_code = parse_qs(urlsplit(approval.headers["location"]).query)["code"][0]
            grant = clients[0].post("/token", data={
                "grant_type": "authorization_code", "client_id": client_id, "code": grant_code,
                "code_verifier": verifier, "redirect_uri": callback, "resource": f"{origin}/mcp",
            })
            self.assertEqual(grant.status_code, 200)
            response = clients[0].post("/mcp", headers={"Authorization": f"Bearer {grant.json()['access_token']}",
                                      "Accept": "application/json, text/event-stream"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "list_agents", "arguments": {}},
            })
            self.assertIn("Pilot agent 0", response.text)
            self.assertNotIn("Pilot agent 1", response.text)
            with patch("agentcollab.rate_limits.time", return_value=time() + 60):
                send.side_effect = MailUnavailable
                failed = post(clients[0], "/login", email=emails[0])
                self.assertEqual(failed.status_code, 400)
                self.assertIn("Email delivery is unavailable", failed.text)
                send.side_effect = None
            self.assertEqual(clients[0].post("/logout", headers={"Origin": origin}).status_code, 303)
            self.assertEqual(clients[0].get("/agents").status_code, 303)
            self.assertEqual(clients[1].get("/agents").status_code, 200)
            self.assertEqual(owner.get("/agents").status_code, 200)

    def test_resend_payload_and_safe_failure(self):
        mail = ResendPilotMail("synthetic-key", "Aigent Collab <sender@example.test>", "https://pilot.example.test")
        with patch("agentcollab.pilot_mail.HTTPSConnection") as connection:
            api = connection.return_value
            api.getresponse.return_value.status = 200
            mail.send_link("one@example.test", "signin", "synthetic-code")
            self.assertEqual(connection.call_args.args, ("api.resend.com",))
            self.assertEqual(api.request.call_args.args, ("POST", "/emails"))
            payload = json.loads(api.request.call_args.kwargs["body"])
            self.assertEqual(payload["to"], ["one@example.test"])
            self.assertIn("https://pilot.example.test/login/code#code=synthetic-code", payload["text"])
            self.assertEqual(payload["subject"], "Sign in to Aigent Collab")
            self.assertIn("synthetic-code", payload["text"])
            self.assertNotIn("synthetic-code", api.request.call_args.kwargs["headers"]["Idempotency-Key"])
            api.getresponse.side_effect = HTTPException("unexpected")
            with self.assertRaises(MailUnavailable):
                mail.send_link("one@example.test", "invite", "synthetic-code")
