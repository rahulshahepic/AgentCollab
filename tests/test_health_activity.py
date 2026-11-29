import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from starlette.testclient import TestClient

from agentcollab.app import RAILWAY_HEALTH_HOST, create_app
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store
from tests.support import ADMIN_EMAIL, sign_in, staging_config


class HealthTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.store = Store(Path(directory) / "health.sqlite3")

    def test_worker_states(self):
        self.assertEqual(self.store.health(),
                         {"status": "ok", "database": "ok", "worker": "unknown"})
        self.store.note_worker_success()
        self.assertEqual(self.store.health()["worker"], "ok")
        with self.store.session(write=True) as db:
            db.execute("UPDATE delivery_worker_status SET last_success_at = ?",
                       (int(time()) - 1000,))
        degraded = self.store.health()
        self.assertEqual(degraded["status"], "degraded")
        self.assertEqual(degraded["worker"], "stale")

    def test_health_endpoint_reports_degraded_as_503(self):
        origin = "https://health.example.test"
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=())
        app = create_app(config.database, 3000, staging=config)
        store = Store(config.database)
        store.note_worker_success()
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            healthy = client.get("/health", headers={"Host": RAILWAY_HEALTH_HOST})
            self.assertEqual(healthy.status_code, 200)
            self.assertEqual(healthy.json()["worker"], "ok")
            with store.session(write=True) as db:
                db.execute("UPDATE delivery_worker_status SET last_success_at = ?",
                           (int(time()) - 1000,))
            stale = client.get("/health", headers={"Host": RAILWAY_HEALTH_HOST})
            self.assertEqual(stale.status_code, 503)
            self.assertEqual(stale.json()["status"], "degraded")


class ActivityPagingTests(unittest.TestCase):
    def seed(self, store, count=55):
        sender = store.add_agent(STAGING_WORKSPACE, "Pager sender")
        recipient = store.add_agent(STAGING_WORKSPACE, "Pager recipient")
        with store.session(write=True) as db:
            for index in range(count):
                db.execute("INSERT INTO messages (id, workspace, sender, recipient, body, created) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (f"msg-{index:02d}", STAGING_WORKSPACE, sender, recipient,
                            f"body-{index:02d}", f"2026-11-29T10:00:{index:02d}.000Z"))
        return sender, recipient

    def test_store_pages_without_overlap(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "paging.sqlite3")
        self.seed(store)
        first = store.activity(STAGING_WORKSPACE)
        self.assertEqual(len(first), 50)
        self.assertEqual(first[0]["id"], "msg-54")
        last = first[-1]
        second = store.activity(
            STAGING_WORKSPACE,
            before=(last["replied_at"] or last["created"], last["id"]))
        self.assertEqual([row["id"] for row in second],
                         ["msg-04", "msg-03", "msg-02", "msg-01", "msg-00"])
        self.assertFalse({row["id"] for row in first} & {row["id"] for row in second})

    def test_activity_page_load_older_link(self):
        origin = "https://paging.example.test"
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=())
        store = Store(config.database)
        self.seed(store)
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as client, patch(
            "agentcollab.pilot_mail.ResendPilotMail.send_link"
        ) as send:
            self.assertEqual(sign_in(client, origin, ADMIN_EMAIL, send=send).status_code, 303)
            first = client.get("/")
            self.assertEqual(first.status_code, 200)
            self.assertIn("body-54", first.text)
            self.assertNotIn("body-04", first.text)
            self.assertIn("Load older messages", first.text)
            import re
            href = re.search(r'href="(/(?:\?before=[^"]*))"', first.text).group(1)
            second = client.get(href.replace("&amp;", "&"))
            self.assertEqual(second.status_code, 200)
            self.assertIn("body-04", second.text)
            self.assertIn("body-00", second.text)
            self.assertNotIn("body-54", second.text)
            self.assertNotIn("Load older messages", second.text)


if __name__ == "__main__":
    unittest.main()
