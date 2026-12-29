"""Usage storage — fact record + period aggregates."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from models import UsageFact
from storage import usage
from storage import keys as keys_store


class UsageStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def fact(self, key="k1", provider="p1", tin=10, tout=5, cache=0,
             at=None, model="llama3"):
        return UsageFact(key_id=key, provider_id=provider, model=model,
                         tokens_in=tin, tokens_out=tout, cache_read=cache,
                         created_at=at)

    def test_record_and_totals(self):
        usage.record_fact(self.conn, self.fact(tin=10, tout=5))
        usage.record_fact(self.conn, self.fact(tin=7, tout=3, cache=2))
        totals = usage.aggregates(self.conn)
        self.assertEqual(totals["facts"], 2)
        self.assertEqual(totals["tokens_in"], 17)
        self.assertEqual(totals["tokens_out"], 8)
        self.assertEqual(totals["cache_read"], 2)

    def test_filters_by_key_provider_and_window(self):
        usage.record_fact(self.conn, self.fact(key="k1", provider="p1",
                                               tin=10,
                                               at="2026-11-01T00:00:00Z"))
        usage.record_fact(self.conn, self.fact(key="k2", provider="p2",
                                               tin=20,
                                               at="2026-11-02T00:00:00Z"))
        usage.record_fact(self.conn, self.fact(key="k1", provider="p2",
                                               tin=30,
                                               at="2026-11-03T00:00:00Z"))
        self.assertEqual(usage.aggregates(self.conn, key_id="k1")["tokens_in"], 40)
        self.assertEqual(
            usage.aggregates(self.conn, provider_id="p2")["tokens_in"], 50)
        window = usage.aggregates(self.conn, since="2026-11-02T00:00:00Z",
                                  until="2026-11-02T23:59:59Z")
        self.assertEqual(window["facts"], 1)
        self.assertEqual(window["tokens_in"], 20)
        empty = usage.aggregates(self.conn, since="2027-01-01T00:00:00Z")
        self.assertEqual(empty["facts"], 0)
        self.assertEqual(empty["tokens_in"], 0)

    def test_timestamp_defaults_to_now_utc(self):
        stamp = usage.record_fact(self.conn, self.fact())
        self.assertTrue(stamp.endswith("Z"))
        self.assertEqual(len(stamp), 20)  # YYYY-MM-DDTHH:MM:SSZ

    def test_record_usage_clamps_negative_counters_before_sql(self):
        key, _secret = keys_store.create_key(self.conn, label="negative")
        before = self.conn.execute(
            "SELECT spent_in, spent_out FROM api_keys WHERE id = ?",
            (key.id,)).fetchone()

        usage.record_usage(
            self.conn,
            self.fact(key=key.id, tin=-100, tout=-50, cache=-5))

        after = self.conn.execute(
            "SELECT spent_in, spent_out FROM api_keys WHERE id = ?",
            (key.id,)).fetchone()
        fact = self.conn.execute(
            "SELECT tokens_in, tokens_out, cache_read FROM usage_log"
            " WHERE key_id = ?",
            (key.id,)).fetchone()
        self.assertEqual(tuple(before), (0, 0))
        self.assertEqual(tuple(after), (0, 0))
        self.assertEqual(tuple(fact), (0, 0, 0))


if __name__ == "__main__":
    unittest.main()
