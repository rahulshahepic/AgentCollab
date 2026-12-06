import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock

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
        self.worker = RoutineWorker(self.store, self.targets, transport=self.transport, followup=self.followup)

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
