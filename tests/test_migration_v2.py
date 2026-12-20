"""Migration v2 — fresh head, widened key status CHECK,
v1 -> v2 upgrade keeps every column value, users FK behavior."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from storage import users as users_store


class FreshV2Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"

    def test_fresh_db_is_v2_with_users_table(self):
        conn, created = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        self.assertTrue(created)
        # v2 content is present; the head version moved on with v3
        # v4: allowed_models; v5: secrets, archive stamp, last_seen_at
        self.assertGreaterEqual(db.current_version(conn), 2)
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(users)")}
        self.assertTrue({"id", "username", "password_hash",
                         "display_name", "status", "created_at",
                         "disabled_at"} <= columns)

    def test_api_keys_v2_columns_and_widened_check(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(api_keys)")}
        self.assertTrue({"user_id", "frozen_at"} <= columns)
        # frozen is now a legal status; a bogus one still is not
        conn.execute(
            "INSERT INTO api_keys (id, secret_hash, status, created_at)"
            " VALUES ('f', 'h1', 'frozen', '2026-01-01T00:00:00Z')")
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO api_keys (id, secret_hash, status, created_at)"
                " VALUES ('b', 'h2', 'paused', '2026-01-01T00:00:00Z')")

    def test_user_status_check_enforced(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO users (id, username, password_hash, status,"
                " created_at) VALUES ('u', 'name', 'h', 'gone',"
                " '2026-01-01T00:00:00Z')")


class UpgradeV1ToV2Test(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "v1.db"
        conn = sqlite3.connect(str(self.db_path))
        for statement in db.MIGRATION_V1:
            conn.execute(statement)
        conn.execute(db.SCHEMA_VERSION_DDL)
        conn.execute(
            "INSERT OR REPLACE INTO schema_version (k, version) VALUES (1, 1)")
        conn.execute(
            "INSERT INTO api_keys (id, label, secret_hash, status, limit_in,"
            " limit_out, spent_in, spent_out, secret_mask, created_at,"
            " revoked_at, archived_at)"
            " VALUES ('k1', 'legacy', 'hash-1', 'revoked', 100, 50, 11, 7,"
            " 'myapi-…ab12', '2026-01-01T00:00:00Z',"
            " '2026-02-01T00:00:00Z', NULL)")
        conn.execute(
            "INSERT INTO api_keys (id, label, secret_hash, status, limit_in,"
            " limit_out, spent_in, spent_out, secret_mask, created_at)"
            " VALUES ('k2', 'live', 'hash-2', 'active', NULL, NULL, 0, 0,"
            " 'myapi-…cd34', '2026-01-15T00:00:00Z')")
        conn.commit()
        conn.close()

    def _open(self):
        conn = db.connect(self.db_path)
        self.addCleanup(conn.close)
        return conn

    def test_upgrade_preserves_rows_and_reaches_v2(self):
        conn = self._open()
        self.assertEqual(db.current_version(conn), 1)
        self.assertGreaterEqual(db.migrate(conn), 2)  # v3+ may follow
        row = conn.execute(
            "SELECT * FROM api_keys WHERE id = 'k1'").fetchone()
        data = dict(row)
        self.assertEqual(data["label"], "legacy")
        self.assertEqual(data["status"], "revoked")
        self.assertEqual(data["spent_in"], 11)
        self.assertEqual(data["spent_out"], 7)
        self.assertEqual(data["secret_hash"], "hash-1")
        self.assertEqual(data["revoked_at"], "2026-02-01T00:00:00Z")
        self.assertIsNone(data["user_id"])
        self.assertIsNone(data["frozen_at"])
        row2 = dict(conn.execute(
            "SELECT * FROM api_keys WHERE id = 'k2'").fetchone())
        self.assertEqual(row2["status"], "active")
        self.assertIsNone(row2["limit_in"])

    def test_upgrade_is_idempotent_and_keeps_new_writes(self):
        conn = self._open()
        head = db.migrate(conn)
        self.assertGreaterEqual(head, 2)
        self.assertEqual(db.migrate(conn), head)  # re-run: no-op
        conn.execute(
            "INSERT INTO api_keys (id, secret_hash, status, created_at,"
            " frozen_at) VALUES ('k3', 'hash-3', 'frozen',"
            " '2026-03-01T00:00:00Z', '2026-03-02T00:00:00Z')")
        conn.commit()
        frozen = dict(conn.execute(
            "SELECT status, frozen_at FROM api_keys WHERE id = 'k3'"
        ).fetchone())
        self.assertEqual(frozen, {"status": "frozen",
                                  "frozen_at": "2026-03-02T00:00:00Z"})

    def test_user_delete_sets_null_owner_on_keys(self):
        conn = self._open()
        db.migrate(conn)
        user = users_store.create_user(conn, "owner", None,
                                       "password-123")
        conn.execute(
            "UPDATE api_keys SET user_id = ? WHERE id = 'k1'", (user.id,))
        # k1 arrives revoked from the v1 data; archive it so the user
        # has no live keys and deletion needs no flag
        conn.execute(
            "UPDATE api_keys SET status = 'archived',"
            " archived_at = '2026-02-02T00:00:00Z' WHERE id = 'k1'")
        conn.commit()
        result = users_store.delete_user(conn, user.id, archive_keys=False)
        self.assertTrue(result["deleted"])
        row = dict(conn.execute(
            "SELECT status, user_id FROM api_keys WHERE id = 'k1'"
        ).fetchone())
        self.assertEqual(row["status"], "archived")  # untouched lifecycle
        self.assertIsNone(row["user_id"])            # owner link released


if __name__ == "__main__":
    unittest.main()
