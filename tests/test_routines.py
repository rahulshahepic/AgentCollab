import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

from agentcollab.oauth import StagingOAuth
from agentcollab.pilot_accounts import PilotAccounts
from agentcollab.routines import RoutineWorker, routine_targets
from agentcollab.store import Store


class RoutineWorkerTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        path = Path(folder) / "test.sqlite3"
        store = Store(path)
        self.sender = store.add_agent("workspace", "Sender")
        self.claude = store.add_agent("workspace", "Claude", "claude")
        self.grok = store.add_agent("workspace", "Grok", "grok")
        for name in ("Sender", "Claude", "Grok"):
            store.issue_token("workspace", name)
        self.targets = routine_targets(json.dumps({
            self.claude: {"provider": "claude", "routine_id": "trig_test", "token": "synthetic"},
            self.grok: {"provider": "grok", "url": "https://test.grok.com/hook", "token": "synthetic"},
        }))
        self.store = Store(path, routine_targets=self.targets)
        self.transport = Mock()
        self.followup = Mock(return_value=0)
        self.worker = RoutineWorker(self.store, self.targets, permits_workspace=lambda db, workspace: True,
                                    transport=self.transport, followup=self.followup)

    def open(self, recipient, key):
        return self.store.send_thread("workspace", self.sender, "private test data", key, recipient=recipient)

    def test_claude_launch_and_resume_bind_to_the_same_provider_session(self):
        self.transport.return_value = 200, b'{"claude_code_session_id":"session_test"}'
        thread = self.open(self.claude, "open")
        followup = self.store.send_thread("workspace", self.sender, "private follow-up", "next",
                                          thread_id=thread["thread_id"])
        self.assertTrue(self.worker.dispatch_one())
        url, _, launch = self.transport.call_args.args
        self.assertTrue(url.endswith("/trig_test/fire"))
        self.assertEqual(json.loads(launch["text"])["thread_id"], thread["thread_id"])
        self.assertNotIn("private", launch["text"])
        self.assertTrue(self.worker.dispatch_one())
        session, wake = self.followup.call_args.args
        self.assertEqual(session, "session_test")
        self.assertEqual(json.loads(wake)["message_id"], followup["message_id"])
        self.assertFalse(self.worker.dispatch_one())

    def test_grok_http_wakes_and_ambiguous_launch_is_held(self):
        self.transport.side_effect = OSError("synthetic timeout")
        thread = self.open(self.grok, "open")
        self.store.send_thread("workspace", self.sender, "follow-up", "next", thread_id=thread["thread_id"])
        self.assertTrue(self.worker.dispatch_one())
        self.assertFalse(self.worker.dispatch_one())
        self.assertEqual(self.transport.call_count, 1)
        self.assertEqual(self.transport.call_args.args[2]["message_id"], thread["message_id"])
        activity = self.store.activity("workspace")
        self.assertIn("held", {row["routine_state"] for row in activity})

    def test_revoked_or_expired_oauth_grant_prevents_a_queued_wake(self):
        self.transport.return_value = 200, b"{}"
        for state in ("revoked", "expired"):
            with self.subTest(state=state):
                with self.store.session(write=True) as db:
                    db.execute("UPDATE agents SET token_hash = NULL WHERE id = ?", (self.grok,))
                    db.execute("""INSERT OR REPLACE INTO oauth_grants (
                        client_id, agent_id, access_digest, refresh_digest, access_expires, grant_expires
                    ) VALUES ('oauth-client', ?, 'access', 'refresh', unixepoch() + 60, unixepoch() + 60)""",
                               (self.grok,))
                self.open(self.grok, state)
                with self.store.session(write=True) as db:
                    if state == "revoked":
                        db.execute("DELETE FROM oauth_grants WHERE agent_id = ?", (self.grok,))
                    else:
                        db.execute("UPDATE oauth_grants SET grant_expires = unixepoch() WHERE agent_id = ?",
                                   (self.grok,))
                self.assertFalse(self.worker.dispatch_one())
        self.transport.assert_not_called()

    def test_removal_from_pilot_allowlist_blocks_queued_wake_with_live_credential(self):
        email = "owner@example.com"
        allowed = PilotAccounts(self.store, [email])
        with self.store.session(write=True) as db:
            db.execute("INSERT INTO pilot_accounts (email, workspace, password_hash) VALUES (?, ?, '')",
                       (email, "workspace"))
            self.assertTrue(allowed.permits_workspace(db, "workspace"))
        thread = self.open(self.grok, "pilot-job")
        removed = PilotAccounts(self.store, [])
        oauth = StagingOAuth(self.store, "https://staging.example.com/mcp", pilot=removed)
        worker = RoutineWorker(self.store, self.targets, permits_workspace=oauth.permits_workspace,
                               transport=self.transport, followup=self.followup)
        self.assertFalse(worker.dispatch_one())
        self.transport.assert_not_called()
        with self.store.session() as db:
            self.assertTrue(db.execute("SELECT token_hash FROM agents WHERE id = ?", (self.grok,)).fetchone()[0])
            delivery = db.execute("SELECT state, status FROM routine_deliveries WHERE message_id = ?",
                                  (thread["message_id"],)).fetchone()
        self.assertEqual(tuple(delivery), ("held", "workspace_unavailable"))
