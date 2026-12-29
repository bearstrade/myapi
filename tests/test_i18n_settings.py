"""The i18n settings contour — GET /v1/i18n default
false, PATCH roundtrip true/false, 404 on unknown settings keys, 400
on non-boolean payloads; migration v3 fresh and on top of v2."""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request


class I18nContourTestBase(unittest.TestCase):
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
        request = Request(method=method, path=path, raw_body=raw,
                          headers={"content-type": "application/json"})
        return router.handle(request, self.context)


class GetI18nTest(I18nContourTestBase):
    def test_default_is_disabled(self):
        status, payload = self.call("GET", "/v1/i18n")
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"ok": True, "data": {"enabled": False}})

    def test_settings_table_has_seed_row(self):
        row = self.context.db.execute(
            "SELECT value FROM settings WHERE key = 'i18n_enabled'"
        ).fetchone()
        self.assertEqual(row["value"], "0")


class PatchI18nTest(I18nContourTestBase):
    def test_roundtrip_true_then_false(self):
        status, payload = self.call("PATCH", "/v1/settings/i18n",
                                    {"enabled": True})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["enabled"], True)
        status, payload = self.call("GET", "/v1/i18n")
        self.assertEqual(payload["data"]["enabled"], True)
        self.assertEqual(self.context.db.execute(
            "SELECT value FROM settings WHERE key = 'i18n_enabled'"
        ).fetchone()["value"], "1")

        status, payload = self.call("PATCH", "/v1/settings/i18n",
                                    {"enabled": False})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["enabled"], False)
        status, payload = self.call("GET", "/v1/i18n")
        self.assertEqual(payload["data"]["enabled"], False)

    def test_unknown_settings_key_is_404(self):
        status, payload = self.call("PATCH", "/v1/settings/anything",
                                    {"enabled": True})
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "not_found")
        # GET /v1/settings/* has no route at all either
        status, _ = self.call("GET", "/v1/settings/i18n")
        self.assertEqual(status, 404)

    def test_non_boolean_enabled_is_400(self):
        for bad in ({"enabled": "yes"}, {"enabled": 1}, {}, {"enabled": None}):
            status, payload = self.call("PATCH", "/v1/settings/i18n", bad)
            self.assertEqual(status, 400, bad)
            self.assertEqual(payload["error"]["code"], "validation_error")
        # the flag stayed off after the rejected writes
        status, payload = self.call("GET", "/v1/i18n")
        self.assertEqual(payload["data"]["enabled"], False)

    def test_flag_persists_in_db_between_calls(self):
        self.call("PATCH", "/v1/settings/i18n", {"enabled": True})
        # a fresh reader over the same db sees the stored value
        row = sqlite3.connect(
            self.context.db_path).execute(
            "SELECT value FROM settings WHERE key = 'i18n_enabled'"
        ).fetchone()
        self.assertEqual(row[0], "1")


class MigrationV3Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"

    def test_fresh_db_is_v3(self):
        conn, created = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        self.assertTrue(created)
        # v3 content is present; the head moved on with v4
        self.assertGreaterEqual(db.current_version(conn), 3)
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(settings)")}
        self.assertEqual(columns, {"key", "value"})
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'i18n_enabled'"
        ).fetchone()
        self.assertEqual(row["value"], "0")

    def test_v2_database_upgrades_to_v3_keeping_data(self):
        conn = db.connect(self.db_path)
        # build an honest v2 base (the old stamp-down trick would make
        # the v4 ALTER re-run and fail on duplicate columns)
        conn.execute(db.SCHEMA_VERSION_DDL)
        for version, statements in db.MIGRATIONS[:2]:
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT OR REPLACE INTO schema_version (k, version)"
                " VALUES (1, ?)", (version,))
        with conn:
            conn.execute(
                "INSERT INTO users (id, username, password_hash, status,"
                " created_at) VALUES ('u1', 'alice', 'h', 'active',"
                " '2026-01-01T00:00:00Z')")
            conn.execute(
                "INSERT INTO api_keys (id, secret_hash, status, created_at)"
                " VALUES ('k1', 'hash-1', 'active', '2026-01-01T00:00:00Z')")
        self.assertEqual(db.current_version(conn), 2)
        # head keeps moving (v4); v3+ means the step ran
        self.assertGreaterEqual(db.migrate(conn), 3)
        row = conn.execute(
            "SELECT value FROM settings WHERE key = 'i18n_enabled'"
        ).fetchone()
        self.assertEqual(row["value"], "0")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM users").fetchone()[0], 1)
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM api_keys").fetchone()[0], 1)
        conn.close()


if __name__ == "__main__":
    unittest.main()
