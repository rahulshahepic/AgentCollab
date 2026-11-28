import json
import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from agentcollab.app import create_app
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.staging import StagingConfig
from agentcollab.store import Store


class AdminMCPTests(unittest.TestCase):
    def setUp(self):
        self.origin = "https://pilot.example.test"
        self.operator = "O" * 43
        self.setup_code = "A" * 43
        self.email = "fixture@example.test"
        self.regular_pilot = "regular-pilot@example.test"
        self.password = "synthetic-pilot-password"
        directory = self.enterContext(TemporaryDirectory())
        self.config = StagingConfig(
            self.origin, 3000, Path(directory) / "app.sqlite3", "",
            self.setup_code, int(time()) + 60, True,
            pilot_emails=(self.email, self.regular_pilot), resend_api_key="synthetic-key",
            admin_token_hash=sha256(self.operator.encode()).hexdigest(),
            test_account_emails=(self.email,),
        )

    def client(self):
        app = create_app(self.config.database, 3000, staging=self.config)
        return TestClient(app, base_url=self.origin, follow_redirects=False)

    def rpc(self, client, method, params=None, *, path="/admin-mcp", token=None):
        return client.post(path, headers={
            "Accept": "application/json, text/event-stream",
            "Authorization": f"Bearer {token or self.operator}",
        }, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})

    def tool(self, client, name, **arguments):
        response = self.rpc(client, "tools/call", {"name": name, "arguments": arguments})
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]

    def post(self, client, path, **data):
        return client.post(path, headers={"Origin": self.origin}, data=data)

    @staticmethod
    def code_from_mail(connection):
        contents = json.loads(connection.request.call_args.kwargs["body"])
        return contents, re.search(r"one-time code: (\S+)", contents["text"])[1]

    def test_sender_failure_recovery_and_fixture_lifecycle(self):
        sender = "staging-accounts@notify.aigent-collab.com"
        with self.client() as client, patch("agentcollab.pilot_mail.HTTPSConnection") as https:
            self.assertEqual(self.rpc(client, "tools/list", token="X" * 43).status_code, 401)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp").status_code, 401)
            names = {tool["name"] for tool in self.rpc(client, "tools/list").json()["result"]["tools"]}
            self.assertIn("remove_test_account", names)
            self.assertNotIn("list_agents", names)
            self.assertEqual(self.post(client, "/setup", username="owner", password=self.password,
                                       code=self.setup_code).status_code, 303)
            self.assertEqual(client.get("/pilot/invitations").status_code, 404)
            invalid = self.tool(client, "set_email_sender_address", address="sender@wrong.example")
            self.assertTrue(invalid["isError"])
            connection = https.return_value
            connection.getresponse.return_value.status = 403
            self.assertTrue(self.tool(client, "send_test_invite", email=self.email)["isError"])
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertEqual(snapshot["metrics"]["failing_mail_flows"], 1)
            self.assertEqual(snapshot["latest_mail_outcomes"][0]["status"], "provider_rejected")
            self.assertEqual(self.tool(client, "set_email_sender_address", address=sender)
                             ["structuredContent"]["sender_address"], sender)
            write = self.tool(client, "send_test_invite", email="outside@example.test")
            self.assertTrue(write["isError"])
            self.assertEqual(connection.request.call_count, 1)

        with self.client() as client, patch("agentcollab.pilot_mail.HTTPSConnection") as https:
            self.assertEqual(self.tool(client, "get_pilot_operations")["structuredContent"]["sender_address"], sender)
            connection = https.return_value
            connection.getresponse.return_value.status = 200
            with patch("agentcollab.rate_limits.time", return_value=time() + 61):
                result = self.tool(client, "send_test_invite", email=self.email)
            self.assertEqual(result["structuredContent"]["status"], "sent")
            contents, invite = self.code_from_mail(connection)
            self.assertEqual(contents["from"], f"AgentCollab <{sender}>")
            self.assertNotIn(invite, json.dumps(result))
            self.assertEqual(self.post(client, "/pilot/invite", code=invite, password=self.password).status_code, 303)
            self.assertEqual(self.post(client, "/pilot/login", email=self.email, password=self.password).status_code, 303)
            self.assertEqual(self.post(client, "/agents", name="Fixture agent").status_code, 303)
            agent_id = re.search(r"/agents/([^/]+)/credential", client.get("/agents").text)[1]
            credential = client.post(f"/agents/{agent_id}/credential", headers={
                "Origin": self.origin, "Accept": "application/json",
            }).json()["token"]
            self.assertEqual(self.rpc(client, "tools/list", token=credential).status_code, 401)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 200)
            self.assertEqual(self.tool(client, "send_test_password_reset", email=self.email)
                             ["structuredContent"]["status"], "sent")
            contents, reset = self.code_from_mail(connection)
            self.assertEqual(contents["from"], f"AgentCollab <{sender}>")
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertTrue(snapshot["test_accounts"][0]["reset_pending"])
            self.assertEqual(snapshot["metrics"]["failing_mail_flows"], 0)
            self.assertNotIn(reset, json.dumps(snapshot))
            self.assertNotIn("synthetic-key", json.dumps(snapshot))
            self.assertTrue(self.tool(client, "remove_test_account", email=self.email)["structuredContent"]["removed"])
            self.assertEqual(client.get("/agents").status_code, 303)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 401)
            self.assertEqual(self.post(client, "/pilot/reset", code=reset, password=self.password).status_code, 400)
            self.assertFalse(self.tool(client, "get_pilot_operations")
                             ["structuredContent"]["test_accounts"][0]["registered"])

    def test_removal_invalidates_invite_in_flight(self):
        store = Store(self.config.database)
        pilot = PilotAccounts(store, (self.email,))
        sent_codes = []

        def remove_during_delivery(email, purpose, code):
            with store.session(write=True) as db:
                pilot.remove_fixture(db, email)
            sent_codes.append(code)

        self.assertIsNone(pilot.issue_invite(self.email, remove_during_delivery))
        self.assertFalse(pilot.enroll(sent_codes[0], self.password))

    def test_admin_cannot_manage_regular_pilot_account(self):
        store = Store(self.config.database)
        pilot = PilotAccounts(store, self.config.pilot_emails)
        invite = pilot.issue_invite(self.regular_pilot)
        self.assertTrue(pilot.enroll(invite, self.password))
        session = pilot.authenticate(self.regular_pilot, self.password)
        workspace = pilot.workspace(session)
        agent = store.add_agent(workspace, "Regular pilot agent")
        credential = store.issue_token_for_agent(workspace, agent)

        with self.client() as client:
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertEqual([row["email"] for row in snapshot["test_accounts"]], [self.email])
            for action in ("send_test_invite", "send_test_password_reset", "remove_test_account"):
                self.assertTrue(self.tool(client, action, email=self.regular_pilot)["isError"])
            self.assertEqual(pilot.workspace(session), workspace)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 200)
