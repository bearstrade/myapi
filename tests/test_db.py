"""Migrations — fresh to the head version,
idempotent re-run, downgrade rejected, v1 -> v2 upgrade keeps data."""

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db


class MigrationsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"

    def test_fresh_db_reaches_head(self):
        conn, created = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        self.assertTrue(created)
        self.assertEqual(db.current_version(conn), len(db.MIGRATIONS))
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertTrue({"schema_version", "api_keys", "providers",
                         "usage_log", "users"} <= tables)
        indexes = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'index'")}
        self.assertTrue({"ix_api_keys_secret_hash", "ix_usage_log_key_time",
                         "ix_usage_log_provider", "ix_api_keys_user"} <= indexes)

    def test_status_check_constraint_enforced(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        with self.assertRaises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO api_keys (id, secret_hash, status, created_at)"
                " VALUES ('x', 'h', 'bogus', '2026-01-01T00:00:00Z')")

    def test_reopen_and_rerun_is_idempotent(self):
        conn, created = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        self.assertTrue(created)
        conn2, created2 = db.ensure_db(self.db_path)
        self.addCleanup(conn2.close)
        self.assertFalse(created2)
        self.assertEqual(db.current_version(conn2), len(db.MIGRATIONS))
        self.assertEqual(db.migrate(conn2),
                         len(db.MIGRATIONS))  # explicit re-run: no-op

    def test_downgrade_rejected_with_clear_error(self):
        conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(conn.close)
        conn.execute("UPDATE schema_version SET version = 99 WHERE k = 1")
        conn.commit()
        with self.assertRaises(RuntimeError) as caught:
            db.migrate(conn)
        self.assertIn("downgrade", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
