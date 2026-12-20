"""GET /v1/usage — filters, pagination, totals over the
filtered set, group_by=day, JOIN fields, 400 on garbage params."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from models import UsageFact
from storage import keys as keys_store
from storage import providers as providers_store
from storage import usage as usage_store


class UsageHandlerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self.key_a, _ = keys_store.create_key(self.conn, label="alpha")
        self.key_b, _ = keys_store.create_key(self.conn, label="beta")
        self.provider = providers_store.create_provider(
            self.conn, "ollama-home", "http://127.0.0.1:11434",
            models=["m1"])
        self.provider_b = providers_store.create_provider(
            self.conn, "remote", "https://api.example.com/v1", models=["m2"])

        def fact(key, provider, model, tin, tout, cache, at):
            usage_store.record_usage(
                self.conn,
                UsageFact(key_id=key.id, provider_id=provider.id, model=model,
                          tokens_in=tin, tokens_out=tout, cache_read=cache,
                          created_at=at))

        fact(self.key_a, self.provider, "m1", 100, 40, 10,
             "2026-11-10T10:00:00Z")
        fact(self.key_a, self.provider, "m1", 50, 20, 5,
             "2026-11-11T11:00:00Z")
        fact(self.key_b, self.provider_b, "m2", 200, 80, 0,
             "2026-11-11T12:00:00Z")
        fact(self.key_b, self.provider, "m1", 10, 5, 0,
             "2026-11-12T09:30:00Z")

    def call(self, query=None):
        request = Request(method="GET", path="/v1/usage", query=query or {})
        return router.handle(request, self.context)

    def test_list_with_join_fields(self):
        status, payload = self.call({"limit": "10"})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["total"], 4)
        first = payload["data"]["items"][0]  # newest first
        self.assertEqual(first["created_at"], "2026-11-12T09:30:00Z")
        self.assertEqual(first["key_label"], "beta")
        self.assertEqual(first["provider_name"], "ollama-home")
        self.assertEqual(first["model"], "m1")
        self.assertNotIn("secret", first)

    def test_filters_narrow_the_set(self):
        status, payload = self.call({"key_id": self.key_a.id, "limit": "10"})
        self.assertEqual(payload["data"]["total"], 2)
        self.assertTrue(all(item["key_id"] == self.key_a.id
                            for item in payload["data"]["items"]))
        status, payload = self.call({"provider_id": self.provider_b.id})
        self.assertEqual(payload["data"]["total"], 1)
        status, payload = self.call({"model": "m2"})
        self.assertEqual(payload["data"]["total"], 1)
        status, payload = self.call({"from": "2026-11-11", "to": "2026-11-11"})
        self.assertEqual(payload["data"]["total"], 2)  # whole `to` day

    def test_totals_over_filtered_set_before_pagination(self):
        status, payload = self.call({"key_id": self.key_a.id, "limit": "1"})
        data = payload["data"]
        self.assertEqual(data["total"], 2)
        self.assertEqual(len(data["items"]), 1)  # page cut
        self.assertEqual(data["totals"]["tokens_in"], 150)  # both facts
        self.assertEqual(data["totals"]["tokens_out"], 60)
        self.assertEqual(data["totals"]["cache_read"], 15)
        self.assertEqual(data["totals"]["requests"], 2)

    def test_pagination_windows(self):
        status, payload = self.call({"limit": "2", "offset": "0"})
        self.assertEqual(len(payload["data"]["items"]), 2)
        status, payload = self.call({"limit": "2", "offset": "2"})
        self.assertEqual(len(payload["data"]["items"]), 2)
        status, payload = self.call({"limit": "2", "offset": "4"})
        self.assertEqual(len(payload["data"]["items"]), 0)

    def test_group_by_day_only_real_days(self):
        status, payload = self.call({"group_by": "day"})
        days = payload["data"]["days"]
        self.assertEqual([d["date"] for d in days],
                         ["2026-11-10", "2026-11-11", "2026-11-12"])
        self.assertEqual(days[1]["tokens_in"], 250)  # 50 + 200
        self.assertEqual(days[1]["requests"], 2)
        # no zero-filled gaps: days without facts are absent (pinned)

    def test_empty_result_envelope(self):
        status, payload = self.call({"model": "never-used"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 0)
        self.assertEqual(payload["data"]["items"], [])
        self.assertEqual(payload["data"]["totals"]["requests"], 0)

    def test_400_on_garbage_params(self):
        cases = [
            {"from": "not-a-date"},
            {"to": "2026-13-40"},
            {"limit": "abc"},
            {"limit": "9999"},
            {"offset": "-1"},
            {"group_by": "week"},
        ]
        for query in cases:
            with self.subTest(query=query):
                status, payload = self.call(query)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "validation_error")
                self.assertTrue(payload["error"]["details"]["fields"])

    def test_duplicate_from_parameter_is_validation_error(self):
        status, payload = self.call({"from": ["2026-11-10", "2026-11-11"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")
        self.assertEqual(payload["error"]["message"],
                         "duplicate query parameter")

    def test_single_from_parameter_still_filters(self):
        status, payload = self.call({"from": "2026-11-11"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 3)


if __name__ == "__main__":
    unittest.main()
