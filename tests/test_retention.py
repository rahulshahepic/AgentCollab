import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from starlette.testclient import TestClient

from agentcollab.app import create_app, retention_loop
from agentcollab.staging import STAGING_WORKSPACE
from agentcollab.store import Store
from tests.support import staging_config


def seed_expired_message(store, message_id="expired-1"):
    with store.session(write=True) as db:
        db.execute("INSERT OR IGNORE INTO agents (id, workspace, name, name_key) "
                   "VALUES ('ret-a', ?, 'Retention A', 'retention a')", (STAGING_WORKSPACE,))
        db.execute("INSERT OR IGNORE INTO agents (id, workspace, name, name_key) "
                   "VALUES ('ret-b', ?, 'Retention B', 'retention b')", (STAGING_WORKSPACE,))
        db.execute("INSERT INTO messages (id, workspace, sender, recipient, body, created) "
                   "VALUES (?, ?, 'ret-a', 'ret-b', 'old', "
                   "strftime('%Y-%m-%dT%H:%M:%fZ', 'now', '-31 days'))",
                   (message_id, STAGING_WORKSPACE))


def message_count(store, message_id="expired-1"):
    with store.session() as db:
        return db.execute("SELECT count(*) FROM messages WHERE id = ?",
                          (message_id,)).fetchone()[0]


class RetentionLifecycleTests(unittest.TestCase):
    def test_startup_purge_runs_with_delivery_disabled(self):
        directory = self.enterContext(TemporaryDirectory())
        config = staging_config("https://pilot.example.test", directory)
        self.assertFalse(config.event_key or config.event_discovery_only)
        store = Store(config.database)
        seed_expired_message(store)
        app = create_app(config.database, 3000, staging=config)
        with TestClient(app, base_url="https://pilot.example.test"):
            pass
        self.assertEqual(message_count(store), 0)

    def test_retention_loop_purges_and_retries_after_failure(self):
        directory = self.enterContext(TemporaryDirectory())
        store = Store(Path(directory) / "retention.sqlite3")
        seed_expired_message(store)
        real_purge = store.purge_expired
        calls = []

        def flaky(exhausted_attempts):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("transient failure")
            return real_purge(exhausted_attempts)

        store.purge_expired = flaky

        async def run():
            task = asyncio.create_task(retention_loop(store, interval=0.05, retry=0.01))
            try:
                await asyncio.sleep(0.3)
            finally:
                task.cancel()

        asyncio.run(run())
        self.assertGreaterEqual(len(calls), 2)
        self.assertEqual(message_count(store), 0)


if __name__ == "__main__":
    unittest.main()
