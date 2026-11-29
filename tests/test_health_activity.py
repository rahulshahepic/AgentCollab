import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from time import time
from unittest.mock import patch

from cryptography.fernet import Fernet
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
        now = int(time())
        # Enabled, just started, never reported: inside the grace period.
        starting = self.store.health(started_at=now)
        self.assertEqual(starting, {"status": "ok", "database": "ok", "worker": "starting"})
        # Enabled, started long ago, never reported: stale, not silent 200s.
        silent = self.store.health(started_at=now - 1000)
        self.assertEqual(silent["status"], "degraded")
        self.assertEqual(silent["worker"], "stale")
        self.store.note_worker_success()
        self.assertEqual(self.store.health()["worker"], "ok")
        with self.store.session(write=True) as db:
            db.execute("UPDATE delivery_worker_status SET last_success_at = ?",
                       (now - 1000,))
        degraded = self.store.health()
        self.assertEqual(degraded["status"], "degraded")
        self.assertEqual(degraded["worker"], "stale")
        # The same old heartbeat is fine when the worker is disabled.
        disabled = self.store.health(worker_enabled=False)
        self.assertEqual(disabled, {"status": "ok", "database": "ok", "worker": "disabled"})

    def test_health_endpoint_worker_modes(self):
        origin = "https://health.example.test"
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(),
                                event_key=Fernet.generate_key().decode())
        store = Store(config.database)
        store.note_worker_success()
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            healthy = client.get("/health", headers={"Host": RAILWAY_HEALTH_HOST})
            self.assertEqual(healthy.status_code, 200)
            self.assertEqual(healthy.json()["worker"], "ok")
        # Discovery-only: no worker runs, an old heartbeat must not fail probes.
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config(origin, directory, pilot_emails=(),
                                event_key=Fernet.generate_key().decode(),
                                event_discovery_only=True)
        store = Store(config.database)
        store.note_worker_success()
        with store.session(write=True) as db:
            db.execute("UPDATE delivery_worker_status SET last_success_at = ?",
                       (int(time()) - 1000,))
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url=origin, follow_redirects=False) as client:
            disabled = client.get("/health", headers={"Host": RAILWAY_HEALTH_HOST})
            self.assertEqual(disabled.status_code, 200)
            self.assertEqual(disabled.json()["worker"], "disabled")


class ActivityPagingTests(unittest.TestCase):
    def seed(self, store, count=55):
        sender = store.add_agent(STAGING_WORKSPACE, "Pager sender")
        recipient = store.add_agent(STAGING_WORKSPACE, "Pager recipient")
        now = datetime.now(timezone.utc)
        with store.session(write=True) as db:
            for index in range(count):
                created = (now - timedelta(seconds=count - index)).strftime("%Y-%m-%dT%H:%M:%SZ")
                db.execute("INSERT INTO messages (id, workspace, sender, recipient, body, created) "
                           "VALUES (?, ?, ?, ?, ?, ?)",
                           (f"msg-{index:02d}", STAGING_WORKSPACE, sender, recipient,
                            f"body-{index:02d}", created))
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
