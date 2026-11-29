import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time

from cryptography.fernet import Fernet

from agentcollab.events import InboxEvents
from agentcollab.oauth import StagingOAuth
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store


class PauseTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "pause.sqlite3")
        self.sender = self.store.add_agent(STAGING_WORKSPACE, "Sender")
        self.recipient = self.store.add_agent(STAGING_WORKSPACE, "Recipient")
        self.store.issue_token(STAGING_WORKSPACE, "Sender")
        self.store.issue_token(STAGING_WORKSPACE, "Recipient")
        self.deliveries = []
        key = Fernet.generate_key()
        self.events = InboxEvents(
            self.store, StagingOAuth(self.store, "https://staging.example.test/mcp"), key,
            transport=self.receive)
        with self.store.session(write=True) as db:
            db.execute("INSERT INTO oauth_grants (client_id, agent_id, access_digest, refresh_digest, "
                       "access_expires, grant_expires) VALUES ('pause-client', ?, 'a', 'r', ?, ?)",
                       (self.recipient, int(time()) + 3600, int(time()) + 3600))
            db.execute("INSERT INTO event_subscriptions (id, client_id, agent_id, url, secret, expires) "
                       "VALUES ('pause-sub', 'pause-client', ?, 'https://connectors.api.openai.com/mcp-events/main', ?, ?)",
                       (self.recipient, self.events.encryption.encrypt(b"signing-secret"),
                        int(time()) + 3600))

    def receive(self, url, headers, body):
        self.deliveries.append(json.loads(body))
        return 204, b""

    def queued(self):
        with self.store.session() as db:
            return db.execute("SELECT count(*) FROM event_outbox").fetchone()[0]

    def test_agent_pause_holds_then_resume_delivers_same_event(self):
        self.store.send(STAGING_WORKSPACE, self.sender, self.recipient, "held hello", "req-1")
        self.assertEqual(self.queued(), 1)
        self.store.set_paused(STAGING_WORKSPACE, self.recipient, True)
        self.assertFalse(self.events.dispatch_one())
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.queued(), 1)
        # Inbox reads are unaffected by the pause.
        inbox = self.store.inbox(STAGING_WORKSPACE, self.recipient)
        self.assertEqual(len(inbox["messages"]), 1)
        self.store.set_paused(STAGING_WORKSPACE, self.recipient, False)
        self.assertTrue(self.events.dispatch_one())
        self.assertEqual(len(self.deliveries), 1)
        self.assertTrue(self.deliveries[0]["eventId"].startswith("evt_"))
        self.assertEqual(self.queued(), 0)

    def test_global_pause_holds_everything_until_lifted(self):
        self.store.send(STAGING_WORKSPACE, self.sender, self.recipient, "global hold", "req-2")
        self.store.set_delivery_paused(True)
        self.assertTrue(self.store.delivery_paused())
        self.assertFalse(self.events.dispatch_one())
        self.assertEqual(self.deliveries, [])
        self.assertEqual(self.queued(), 1)
        self.store.set_delivery_paused(False)
        self.assertTrue(self.events.dispatch_one())
        self.assertEqual(len(self.deliveries), 1)


if __name__ == "__main__":
    unittest.main()
