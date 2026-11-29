import json
import re
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
import unittest
from unittest.mock import patch

from starlette.testclient import TestClient

from agentcollab.admin_mcp import PilotOperations
from agentcollab.app import create_app
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.rate_limits import RequestLimits
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store
from tests.support import ADMIN_EMAIL, accept_invite, sign_in, staging_config


class AdminMCPTests(unittest.TestCase):
    def setUp(self):
        self.origin = "https://pilot.example.test"
        self.operator = "O" * 43
        self.email = "fixture@example.test"
        self.regular_pilot = "regular-pilot@example.test"
        directory = self.enterContext(TemporaryDirectory())
        self.config = staging_config(
            self.origin, directory, pilot_emails=(self.email, self.regular_pilot),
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
    def account(snapshot, email):
        return next(row for row in snapshot["accounts"] if row["email"] == email)

    @staticmethod
    def code_from_mail(connection):
        contents = json.loads(connection.request.call_args.kwargs["body"])
        return contents, re.search(r"one-time code: (\S+)", contents["text"])[1]

    def test_account_deletion_redacts_address_from_operations(self):
        app = create_app(self.config.database, 3000, staging=self.config)
        with TestClient(app, base_url=self.origin, follow_redirects=False) as client, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            self.assertEqual(sign_in(client, self.origin, ADMIN_EMAIL, send=send).status_code, 303)
            self.tool(client, "send_invite", email=self.regular_pilot)
            member = TestClient(app, base_url=self.origin, follow_redirects=False)
            self.addCleanup(member.close)
            self.assertEqual(accept_invite(member, self.origin, send.call_args.args[2]).status_code, 303)
            # A sign-in link leaves a mail outcome and an audit entry naming the address.
            result = self.tool(client, "send_sign_in_link", email=self.regular_pilot)
            self.assertEqual(result["structuredContent"]["status"], "sent")
            pilot = PilotAccounts(Store(self.config.database),
                                  (self.email, self.regular_pilot), ADMIN_EMAIL)
            self.assertTrue(pilot.delete_account(self.regular_pilot))
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            # The allowlist roster still names the address (it is config, not
            # history); the retained history must not.
            history = json.dumps({
                "latest_mail_outcomes": snapshot["latest_mail_outcomes"],
                "recent_admin_actions": snapshot["recent_admin_actions"],
            })
            self.assertNotIn(self.regular_pilot, history)
            # The audit event survives with its metadata, address redacted.
            actions = [row for row in snapshot["recent_admin_actions"]
                       if row["action"] == "send_sign_in_link"]
            self.assertTrue(actions)
            self.assertTrue(all(row["target"] == "deleted-account" for row in actions))

    def test_send_racing_deletion_keeps_history_redacted(self):
        from mcp.server.fastmcp.exceptions import ToolError

        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "race.sqlite3")
        email = "racer@example.test"
        pilot = PilotAccounts(store, (email,), ADMIN_EMAIL)
        self.assertIsNotNone(pilot.redeem(pilot.issue_invite(email), "invite"))

        class RacingMail:
            sender_address = "accounts@notify.aigent-collab.com"

            def send_link(self, address, purpose, token, *, sender_address=None):
                # The account is deleted while this delivery is in flight;
                # the writes that follow must not restore the address.
                pilot.delete_account(address)

        operations = PilotOperations(pilot, RacingMail(), RequestLimits(store), ())
        with self.assertRaises(ToolError):
            operations.send_code(email, "signin", actor="staging-operator")
        with store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_mail_status "
                                        "WHERE email = ?", (email,)).fetchone()[0], 0)
            targets = [row[0] for row in db.execute("SELECT target FROM pilot_admin_audit")]
        self.assertTrue(targets)
        self.assertNotIn(email, targets)
        # Fresh invitations to the address still work afterwards.
        fresh = PilotOperations(pilot, RacingMail(), RequestLimits(store), ())
        self.assertEqual(fresh.send_code(email, "invite", actor="staging-operator")["status"], "sent")

    def test_stale_generation_writes_stay_redacted_after_reenrollment(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "generation.sqlite3")
        email = "returning@example.test"
        pilot = PilotAccounts(store, (email,), ADMIN_EMAIL)
        self.assertIsNotNone(pilot.redeem(pilot.issue_invite(email), "invite"))

        class QuietMail:
            sender_address = "accounts@notify.aigent-collab.com"

            def send_link(self, address, purpose, token, *, sender_address=None):
                return None

        operations = PilotOperations(pilot, QuietMail(), RequestLimits(store), ())
        generation = pilot.deletion_state(email)
        self.assertTrue(pilot.delete_account(email))
        self.assertIsNotNone(pilot.redeem(pilot.issue_invite(email), "invite"))
        # The address is enrolled again, but writes from the old lifecycle
        # are stale: the mail outcome is dropped and the audit target redacted.
        operations.mail_status(email, "signin", "accepted_by_provider", generation=generation)
        operations.record_for("send_sign_in_link", email, "sent", "staging-operator",
                              generation=generation)
        with store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_mail_status "
                                        "WHERE email = ?", (email,)).fetchone()[0], 0)
            targets = [row[0] for row in db.execute("SELECT target FROM pilot_admin_audit")]
        self.assertEqual(targets, ["deleted-account"])
        # Writes under the current lifecycle land normally.
        operations.mail_status(email, "signin", "accepted_by_provider")
        with store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_mail_status "
                                        "WHERE email = ?", (email,)).fetchone()[0], 1)

    def test_browser_delivery_binds_to_the_issuing_lifecycle(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "browser-race.sqlite3")
        email = "browser@example.test"
        pilot = PilotAccounts(store, (email,), ADMIN_EMAIL)
        self.assertIsNotNone(pilot.redeem(pilot.issue_invite(email), "invite"))

        class DeletingMail:
            sender_address = "accounts@notify.aigent-collab.com"

            def send_link(self, address, purpose, token, *, sender_address=None):
                pilot.delete_account(address)

        operations = PilotOperations(pilot, DeletingMail(), RequestLimits(store), ())
        # The browser path: issue_sign_in hands deliver the generation it
        # captured, the mid-delivery deletion voids the link itself, and no
        # diagnostic row survives for the address.
        self.assertIsNone(pilot.issue_sign_in(email, operations.deliver))
        with store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_mail_status "
                                        "WHERE email = ?", (email,)).fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_links "
                                        "WHERE email = ?", (email,)).fetchone()[0], 0)
        # A delivery completing late, after re-enrollment, is not recorded
        # against the new account either.
        stale = pilot.deletion_state(email)
        self.assertIsNotNone(pilot.redeem(pilot.issue_invite(email), "invite"))
        operations.deliver(email, "signin", "late-token", generation=stale)
        with store.session() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM pilot_mail_status "
                                        "WHERE email = ?", (email,)).fetchone()[0], 0)

    def test_remove_pilot_account_delivery_metrics_and_pause(self):
        app = create_app(self.config.database, 3000, staging=self.config)
        with TestClient(app, base_url=self.origin, follow_redirects=False) as client, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            self.assertEqual(sign_in(client, self.origin, ADMIN_EMAIL, send=send).status_code, 303)
            self.tool(client, "send_invite", email=self.regular_pilot)
            member = TestClient(app, base_url=self.origin, follow_redirects=False)
            self.addCleanup(member.close)
            self.assertEqual(accept_invite(member, self.origin, send.call_args.args[2]).status_code, 303)
            # Seed delivery state: one queued event and one exhausted row.
            store = Store(self.config.database)
            sender = store.add_agent(STAGING_WORKSPACE, "Metrics sender")
            recipient = store.add_agent(STAGING_WORKSPACE, "Metrics recipient")
            store.issue_token(STAGING_WORKSPACE, "Metrics sender")
            store.issue_token(STAGING_WORKSPACE, "Metrics recipient")
            message_id = store.send(STAGING_WORKSPACE, sender, recipient, "metrics", "req-m")
            with store.session(write=True) as db:
                db.execute("INSERT INTO oauth_grants (client_id, agent_id, access_digest, refresh_digest, "
                           "access_expires, grant_expires) VALUES ('metrics-client', ?, 'a', 'r', "
                           "9999999999, 9999999999)", (recipient,))
                db.execute("INSERT INTO event_subscriptions (id, client_id, agent_id, url, secret, expires) "
                           "VALUES ('metrics-sub', 'metrics-client', ?, "
                           "'https://connectors.api.openai.com/mcp-events/main', x'00', 9999999999)",
                           (recipient,))
                db.execute("INSERT INTO event_outbox (subscription_id, message_id, attempts, next_attempt, "
                           "last_error) VALUES ('metrics-sub', ?, 12, 1, 'gone')", (message_id,))
            store.note_worker_error("CallbackError")
            # Exhausted rows are not queued work: the queue reads empty.
            delivery = self.tool(client, "get_pilot_operations")["structuredContent"]["delivery"]
            self.assertEqual(delivery["queued"], 0)
            self.assertEqual(delivery["exhausted"], 1)
            self.assertIsNone(delivery["oldest_queued_age_seconds"])
            self.assertEqual(delivery["last_worker_error"]["class"], "CallbackError")
            self.assertFalse(delivery["paused"])
            # A second message now that the subscription exists: the trigger queues it fresh.
            store.send(STAGING_WORKSPACE, sender, recipient, "metrics two", "req-m2")
            delivery = self.tool(client, "get_pilot_operations")["structuredContent"]["delivery"]
            self.assertEqual(delivery["queued"], 1)
            self.assertEqual(delivery["exhausted"], 1)
            self.assertIsNotNone(delivery["oldest_queued_age_seconds"])
            paused = self.tool(client, "set_delivery_pause", paused=True)["structuredContent"]
            self.assertTrue(paused["delivery_paused"])
            delivery = self.tool(client, "get_pilot_operations")["structuredContent"]["delivery"]
            self.assertTrue(delivery["paused"])
            self.tool(client, "set_delivery_pause", paused=False)
            # Removal needs the exact address repeated as confirmation.
            mismatch = self.tool(client, "remove_pilot_account", email=self.regular_pilot,
                                 confirm_email="other@example.test")
            self.assertTrue(mismatch["isError"])
            removed = self.tool(client, "remove_pilot_account", email=self.regular_pilot,
                                confirm_email=self.regular_pilot)["structuredContent"]
            self.assertTrue(removed["removed"])
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertFalse(self.account(snapshot, self.regular_pilot)["registered"])
            # The removal's own audit record must not write the address back.
            removals = [row for row in snapshot["recent_admin_actions"]
                        if row["action"] == "remove_pilot_account"]
            self.assertTrue(removals)
            self.assertEqual({row["target"] for row in removals}, {"deleted-account"})
            # A retry against the deleted account stays redacted too.
            retry = self.tool(client, "remove_pilot_account", email=self.regular_pilot,
                              confirm_email=self.regular_pilot)["structuredContent"]
            self.assertFalse(retry["removed"])
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            removals = [row for row in snapshot["recent_admin_actions"]
                        if row["action"] == "remove_pilot_account"]
            self.assertEqual({row["target"] for row in removals}, {"deleted-account"})
            self.assertLessEqual({"removed", "absent"},
                                 {row["outcome"] for row in removals})
            # The configured admin cannot be removed until the setting moves.
            blocked = self.tool(client, "remove_pilot_account", email=ADMIN_EMAIL,
                                confirm_email=ADMIN_EMAIL)
            self.assertTrue(blocked["isError"])
            self.assertIn("AGENTCOLLAB_ADMIN_EMAIL", json.dumps(blocked))

    def test_sender_failure_recovery_and_fixture_lifecycle(self):
        sender = "staging-accounts@notify.aigent-collab.com"
        with self.client() as client, patch("agentcollab.pilot_mail.HTTPSConnection") as https:
            self.assertEqual(self.rpc(client, "tools/list", token="X" * 43).status_code, 401)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp").status_code, 401)
            names = {tool["name"] for tool in self.rpc(client, "tools/list").json()["result"]["tools"]}
            self.assertIn("remove_test_account", names)
            self.assertNotIn("list_agents", names)
            self.assertEqual(sign_in(client, self.origin, ADMIN_EMAIL).status_code, 303)
            self.assertEqual(client.get("/admin").status_code, 200)
            invalid = self.tool(client, "set_email_sender_address", address="sender@wrong.example")
            self.assertTrue(invalid["isError"])
            connection = https.return_value
            connection.getresponse.return_value.status = 403
            self.assertTrue(self.tool(client, "send_invite", email=self.email)["isError"])
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertEqual(snapshot["metrics"]["failing_mail_flows"], 1)
            outcome = next(row for row in snapshot["latest_mail_outcomes"] if row["email"] == self.email)
            self.assertEqual(outcome["status"], "provider_rejected")
            self.assertEqual(self.tool(client, "set_email_sender_address", address=sender)
                             ["structuredContent"]["sender_address"], sender)
            write = self.tool(client, "send_invite", email="outside@example.test")
            self.assertTrue(write["isError"])
            self.assertEqual(connection.request.call_count, 1)

        with self.client() as client, patch("agentcollab.pilot_mail.HTTPSConnection") as https:
            self.assertEqual(self.tool(client, "get_pilot_operations")["structuredContent"]["sender_address"], sender)
            connection = https.return_value
            connection.getresponse.return_value.status = 200
            with patch("agentcollab.rate_limits.time", return_value=time() + 61):
                result = self.tool(client, "send_invite", email=self.email)
            self.assertEqual(result["structuredContent"]["status"], "sent")
            contents, invite = self.code_from_mail(connection)
            self.assertEqual(contents["from"], f"Aigent Collab <{sender}>")
            self.assertNotIn(invite, json.dumps(result))
            self.assertEqual(accept_invite(client, self.origin, invite).status_code, 303)
            self.assertEqual(self.post(client, "/agents", name="Fixture agent").status_code, 303)
            agent_id = re.search(r"/agents/([^/]+)/credential", client.get("/agents").text)[1]
            credential = client.post(f"/agents/{agent_id}/credential", headers={
                "Origin": self.origin, "Accept": "application/json",
            }).json()["token"]
            self.assertEqual(self.rpc(client, "tools/list", token=credential).status_code, 401)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 200)
            self.assertEqual(self.tool(client, "send_sign_in_link", email=self.email)
                             ["structuredContent"]["status"], "sent")
            contents, reset = self.code_from_mail(connection)
            self.assertEqual(contents["from"], f"Aigent Collab <{sender}>")
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertTrue(self.account(snapshot, self.email)["sign_in_pending"])
            self.assertEqual(snapshot["metrics"]["failing_mail_flows"], 0)
            self.assertNotIn(reset, json.dumps(snapshot))
            self.assertNotIn("synthetic-key", json.dumps(snapshot))
            self.assertTrue(self.tool(client, "remove_test_account", email=self.email)["structuredContent"]["removed"])
            self.assertEqual(client.get("/agents").status_code, 303)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 401)
            self.assertEqual(self.post(client, "/login/code", code=reset).status_code, 400)
            self.assertFalse(self.account(self.tool(client, "get_pilot_operations")["structuredContent"],
                                          self.email)["registered"])

    def test_removal_invalidates_invite_in_flight(self):
        store = Store(self.config.database)
        pilot = PilotAccounts(store, (self.email,))
        sent_codes = []

        def remove_during_delivery(email, purpose, code, generation):
            with store.session(write=True) as db:
                pilot.remove_fixture(db, email)
            sent_codes.append(code)

        self.assertIsNone(pilot.issue_invite(self.email, remove_during_delivery))
        self.assertIsNone(pilot.redeem(sent_codes[0], "invite"))

    def test_only_test_accounts_can_be_removed(self):
        store = Store(self.config.database)
        pilot = PilotAccounts(store, self.config.pilot_emails)
        session = pilot.redeem(pilot.issue_invite(self.regular_pilot), "invite")
        workspace = pilot.workspace(session)
        agent = store.add_agent(workspace, "Regular pilot agent")
        credential = store.issue_token_for_agent(workspace, agent)

        with self.client() as client, patch("agentcollab.pilot_mail.ResendPilotMail.send_link"):
            snapshot = self.tool(client, "get_pilot_operations")["structuredContent"]
            self.assertEqual({row["email"] for row in snapshot["accounts"]},
                             {ADMIN_EMAIL, self.email, self.regular_pilot})
            self.assertTrue(self.account(snapshot, ADMIN_EMAIL)["admin"])
            self.assertEqual([row["email"] for row in snapshot["accounts"] if row["test_account"]], [self.email])
            for email in (ADMIN_EMAIL, self.regular_pilot):
                self.assertTrue(self.tool(client, "remove_test_account", email=email)["isError"])
            # Any account can get a sign-in link; invitations are only for addresses without one.
            self.assertFalse(self.tool(client, "send_sign_in_link", email=self.regular_pilot).get("isError"))
            self.assertTrue(self.tool(client, "send_invite", email=self.regular_pilot)["isError"])
            self.assertEqual(pilot.workspace(session), workspace)
            self.assertEqual(self.rpc(client, "tools/list", path="/mcp", token=credential).status_code, 200)

    def test_site_and_mcp_offer_the_same_admin_actions(self):
        with self.client() as client, patch("agentcollab.pilot_mail.ResendPilotMail.send_link") as send:
            self.assertEqual(sign_in(client, self.origin, ADMIN_EMAIL, send=send).status_code, 303)
            page = client.get("/admin")
            for label in ("Send invitation", "Send sign-in link", "Make admin", "Remove admin",
                          "Remove account and its data", "Save sender", self.regular_pilot):
                self.assertIn(label, page.text)
            invited = self.post(client, "/admin", action="invite", email=self.email)
            self.assertIn("Invitation sent.", invited.text)
            self.assertEqual(self.post(client, "/admin", action="nonsense", email=self.email).status_code, 400)
            self.assertEqual(client.post("/admin", data={"action": "invite", "email": self.email}).status_code, 403)
            member = self.enterContext(self.client())
            self.assertEqual(accept_invite(member, self.origin, send.call_args.args[2]).status_code, 303)
            self.assertEqual(member.get("/admin").status_code, 403)
            self.assertIn("Admin role granted.", self.post(client, "/admin", action="grant", email=self.email).text)
            self.assertEqual(member.get("/admin").status_code, 200)
            # With another admin present, the configured admin still cannot be revoked:
            # startup would grant it again, so the request fails visibly instead.
            refused = self.post(client, "/admin", action="revoke", email=ADMIN_EMAIL)
            self.assertEqual(refused.status_code, 400)
            self.assertIn("set by AGENTCOLLAB_ADMIN_EMAIL", refused.text)
            with self.client() as restarted:
                restarted.cookies.update(client.cookies)
                self.assertEqual(restarted.get("/admin").status_code, 200)
            self.assertIn("Admin role removed.", self.post(client, "/admin", action="revoke", email=self.email).text)
            self.assertEqual(member.get("/admin").status_code, 403)
            removed = self.post(client, "/admin", action="remove", email=self.email)
            self.assertIn("Account removed.", removed.text)
            self.assertEqual(member.get("/").status_code, 303)
            blocked = self.post(client, "/admin", action="remove", email=self.regular_pilot)
            self.assertIn("Only designated test accounts", blocked.text)
            actions = self.tool(client, "get_pilot_operations")["structuredContent"]["recent_admin_actions"]
            self.assertEqual({entry["actor"] for entry in actions}, {STAGING_WORKSPACE})
            self.assertTrue({"send_invite", "set_admin_role", "remove_test_account"}
                            <= {entry["action"] for entry in actions})
