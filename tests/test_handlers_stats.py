"""GET /v1/stats/summary — windowed counters, active keys,
provider enabled/disabled counts (no upstream pings anywhere)."""

import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from models import UsageFact
from storage import keys as keys_store
from storage import providers as providers_store
from storage import usage as usage_store


class StatsHandlerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self.provider = providers_store.create_provider(
            self.conn, "ollama-home", "http://127.0.0.1:11434", models=["m1"])
        providers_store.create_provider(
            self.conn, "remote", "https://api.example.com/v1", models=[],
            enabled=False)

    def stamp(self, days_ago):
        now = datetime.now(timezone.utc)
        return (now - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def call(self):
        request = Request(method="GET", path="/v1/stats/summary")
        return router.handle(request, self.context)

    def test_summary_windows_and_counts(self):
        key_a, _ = keys_store.create_key(self.conn, label="a")
        key_b, _ = keys_store.create_key(self.conn, label="b")
        keys_store.revoke_key(self.conn, key_b.id)

        def fact(key, tin, tout, days_ago):
            usage_store.record_usage(
                self.conn,
                UsageFact(key_id=key.id, provider_id=self.provider.id,
                          model="m1", tokens_in=tin, tokens_out=tout,
                          cache_read=0, created_at=self.stamp(days_ago)))

        fact(key_a, 100, 50, 0)   # today
        fact(key_a, 200, 60, 2)   # inside 7d and 30d
        fact(key_a, 400, 70, 20)  # inside 30d only

        status, payload = self.call()
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        data = payload["data"]

        self.assertEqual(data["today"]["tokens_in"], 100)
        self.assertEqual(data["today"]["requests"], 1)
        self.assertEqual(data["days7"]["tokens_in"], 300)
        self.assertEqual(data["days7"]["requests"], 2)
        self.assertEqual(data["days30"]["tokens_in"], 700)
        self.assertEqual(data["days30"]["requests"], 3)
        self.assertEqual(data["keys"], {"active": 1, "total": 2})
        self.assertEqual(data["providers"], {"enabled": 1, "disabled": 1})
        self.assertEqual(data["date_today"],
                         datetime.now(timezone.utc).strftime("%Y-%m-%d"))

    def test_empty_db_usage_counters_are_zero(self):
        # no facts yet: usage windows are zero; provider counts reflect
        # the setUp seed (1 enabled + 1 disabled)
        status, payload = self.call()
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["today"]["requests"], 0)
        self.assertEqual(data["days30"]["tokens_in"], 0)
        self.assertEqual(data["keys"], {"active": 0, "total": 0})
        self.assertEqual(data["providers"], {"enabled": 1, "disabled": 1})

    def test_no_upstream_probe_side_effects(self):
        # summary must answer from the DB only — assert it does not touch
        # the network by pointing a provider at a dead port and expecting
        # a fast, clean 200 anyway
        providers_store.create_provider(
            self.conn, "dead", "http://127.0.0.1:1", models=["x"],
            enabled=False)
        status, payload = self.call()
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["providers"]["disabled"], 2)


if __name__ == "__main__":
    unittest.main()
