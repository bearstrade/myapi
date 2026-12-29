"""Keys contour API — issue (secret once), list/detail without
secrets, revoke/archive transitions, 400 validation, envelope forms."""

import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request


class KeysApiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)

    def call(self, method, path, body=None):
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw)
        return router.handle(request, self.context)

    def issue(self, label="probe", **limits):
        body = {"label": label}
        body.update(limits)
        status, payload = self.call("POST", "/v1/keys", body)
        self.assertEqual(status, 201, payload)
        self.assertTrue(payload["ok"])
        return payload["data"]

    # ── issue ─────────────────────────────────────────────────────────
    def test_issue_response_shape_and_secret_format(self):
        data = self.issue(label="ci key", limit_in=100, limit_out=50)
        self.assertTrue(re.fullmatch(r"myapi-[0-9a-f]{32}", data["secret"]))
        self.assertEqual(data["label"], "ci key")
        self.assertEqual(data["status"], "active")
        self.assertEqual(data["limit_in"], 100)
        self.assertEqual(data["limit_out"], 50)
        self.assertTrue(data["created_at"].endswith("Z"))
        self.assertNotIn("secret_hash", data)

    def test_issue_defaults_are_unlimited(self):
        data = self.issue()
        self.assertIsNone(data["limit_in"])
        self.assertIsNone(data["limit_out"])

    def test_zero_limit_means_unlimited(self):
        data = self.issue(limit_in=0, limit_out=0)
        self.assertIsNone(data["limit_in"])
        self.assertIsNone(data["limit_out"])

    def test_label_trimmed_at_max_length(self):
        data = self.issue(label="  %s " % ("x" * 64))
        self.assertEqual(len(data["label"]), 64)

    # ── secret shown exactly once ─────────────────────────────────────
    def test_secret_never_again_after_issue(self):
        data = self.issue(label="once")
        secret = data["secret"]
        mask = secret[:6] + "…" + secret[-4:]
        status, listing = self.call("GET", "/v1/keys")
        self.assertEqual(status, 200)
        listing_text = json.dumps(listing)
        self.assertNotIn(secret, listing_text)
        self.assertNotIn("secret_hash", listing_text)
        status, detail = self.call("GET", "/v1/keys/%s" % data["id"])
        self.assertEqual(status, 200)
        detail_text = json.dumps(detail)
        self.assertNotIn(secret, detail_text)
        self.assertNotIn("secret_hash", detail_text)
        self.assertEqual(detail["data"]["secret_mask"], mask)

    # ── list / detail shape ───────────────────────────────────────────
    def test_list_shape_and_remaining(self):
        data = self.issue(label="lim", limit_in=100, limit_out=200)
        status, payload = self.call("GET", "/v1/keys")
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual(len(items), 1)
        row = items[0]
        self.assertEqual(row["id"], data["id"])
        self.assertEqual(row["remaining_in"], 100)
        self.assertEqual(row["remaining_out"], 200)
        self.assertNotIn("secret", row)
        self.assertIn("secret_mask", row)

    def test_detail_has_status_timestamps(self):
        data = self.issue()
        status, payload = self.call("GET", "/v1/keys/%s" % data["id"])
        detail = payload["data"]
        self.assertIsNone(detail["revoked_at"])
        self.assertIsNone(detail["archived_at"])

    # ── revoke: idempotent ────────────────────────────────────────────
    def test_revoke_idempotent_keeps_stamp(self):
        data = self.issue()
        status, payload = self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["status"], "revoked")
        first = payload["data"]["revoked_at"]
        self.assertTrue(first)
        status, again = self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(again["data"]["status"], "revoked")
        self.assertEqual(again["data"]["revoked_at"], first)

    # ── archive: only from revoked ────────────────────────────────────
    def test_archive_from_active_is_409_with_hint(self):
        data = self.issue()
        status, payload = self.call("POST", "/v1/keys/%s/archive" % data["id"])
        self.assertEqual(status, 409)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "illegal_status")
        self.assertIn("revoke first", payload["error"]["message"])

    def test_revoke_then_archive_ok_and_idempotent(self):
        data = self.issue()
        self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        status, payload = self.call("POST", "/v1/keys/%s/archive" % data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "archived")
        stamp = payload["data"]["archived_at"]
        self.assertTrue(stamp)
        status, again = self.call("POST", "/v1/keys/%s/archive" % data["id"])
        self.assertEqual(status, 200)  # idempotent on archived (pinned)
        self.assertEqual(again["data"]["archived_at"], stamp)

    def test_revoke_from_archived_is_409(self):
        data = self.issue()
        self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        self.call("POST", "/v1/keys/%s/archive" % data["id"])
        status, payload = self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "illegal_status")

    # ── 404 on unknown id ─────────────────────────────────────────────
    def test_unknown_id_404_envelope(self):
        for method, path in (("GET", "/v1/keys/zzz"),
                             ("POST", "/v1/keys/zzz/revoke"),
                             ("POST", "/v1/keys/zzz/archive")):
            with self.subTest(route=path):
                status, payload = self.call(method, path)
                self.assertEqual(status, 404)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "not_found")

    # ── validation 400 with the field list ────────────────────────────
    def test_validation_errors_list_fields(self):
        cases = [
            {"limit_in": 10},                    # label missing
            {"label": ""},                       # empty label
            {"label": "   "},                    # whitespace label
            {"label": "x" * 65},                 # too long
            {"label": 42},                       # non-string
            {"label": "ok", "limit_in": -1},     # negative limit
            {"label": "ok", "limit_out": 1.5},   # float limit
            {"label": "ok", "limit_in": True},   # bool is not an integer
            {"label": "ok", "limit_out": "10"},  # string limit
        ]
        for body in cases:
            with self.subTest(body=body):
                status, payload = self.call("POST", "/v1/keys", body)
                self.assertEqual(status, 400)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"], "validation_error")
                fields = payload["error"]["details"]["fields"]
                self.assertTrue(fields)
                self.assertNotIn("data", payload)

    def test_two_bad_fields_listed_together(self):
        status, payload = self.call("POST", "/v1/keys",
                                    {"label": "", "limit_in": -5})
        self.assertEqual(status, 400)
        fields = payload["error"]["details"]["fields"]
        self.assertEqual(sorted(fields), ["label", "limit_in"])

    def test_bad_json_is_400_envelope(self):
        request = Request(method="POST", path="/v1/keys", raw_body="{nope")
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 400)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "bad_json")


if __name__ == "__main__":
    unittest.main()
