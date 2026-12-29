"""Key storage — CRUD, sha256, mask, statuses, UNIQUE."""

import hashlib
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from models import ApiKey
from storage import keys


class KeysStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def test_create_secret_format_and_hash(self):
        key, secret = keys.create_key(self.conn, label="probe")
        self.assertTrue(re.fullmatch(r"myapi-[0-9a-f]{32}", secret), secret)
        self.assertEqual(key.secret_hash,
                         hashlib.sha256(secret.encode()).hexdigest())
        self.assertEqual(key.secret_mask, secret[:6] + "…" + secret[-4:])
        self.assertEqual(key.status, "active")
        self.assertEqual(key.label, "probe")

    def test_plaintext_never_stored(self):
        _, secret = keys.create_key(self.conn, label="leak-probe")
        row = self.conn.execute(
            "SELECT * FROM api_keys WHERE label = 'leak-probe'").fetchone()
        stored = " ".join(str(value) for value in tuple(row))
        self.assertNotIn(secret, stored)
        self.assertNotIn(secret[-4:], stored.replace(row["secret_mask"], ""))

    def test_get_list_roundtrip(self):
        key, _ = keys.create_key(self.conn, label="k1",
                                 limit_in=100, limit_out=200)
        loaded = keys.get_key(self.conn, key.id)
        self.assertEqual(loaded.limit_in, 100)
        self.assertEqual(loaded.limit_out, 200)
        self.assertEqual(len(keys.list_keys(self.conn)), 1)
        self.assertIsNone(keys.get_key(self.conn, "missing"))

    def test_negative_limits_rejected(self):
        with self.assertRaises(ValueError):
            keys.create_key(self.conn, limit_in=-1)

    def test_revoke_then_archive_keeps_stamps(self):
        key, _ = keys.create_key(self.conn)
        revoked = keys.set_status(self.conn, key.id, "revoked")
        self.assertEqual(revoked.status, "revoked")
        self.assertTrue(revoked.revoked_at)
        again = keys.set_status(self.conn, key.id, "revoked")  # idempotent
        self.assertEqual(again.revoked_at, revoked.revoked_at)
        archived = keys.set_status(self.conn, key.id, "archived")
        self.assertEqual(archived.status, "archived")
        self.assertTrue(archived.archived_at)
        self.assertEqual(archived.revoked_at, revoked.revoked_at)

    def test_set_status_active_unfreezes_frozen_only(self):
        # "active" is unfreeze-only: frozen -> active, the freeze stamp
        # is cleared
        key, _ = keys.create_key(self.conn)
        keys.set_status(self.conn, key.id, "frozen")
        active = cast(ApiKey, keys.set_status(self.conn, key.id, "active"))
        self.assertEqual(active.status, "active")
        self.assertIsNone(active.frozen_at)

    def test_set_status_active_never_lifts_revoked_or_archived(self):
        # a revoked/archived key keeps its status and stamps: revival
        # is a dedicated CAS transition, not set_status("active")
        key, _ = keys.create_key(self.conn)
        revoked = cast(ApiKey, keys.set_status(self.conn, key.id, "revoked"))
        still = cast(ApiKey, keys.set_status(self.conn, key.id, "active"))
        self.assertEqual(still.status, "revoked")
        self.assertEqual(still.revoked_at, revoked.revoked_at)
        archived = cast(ApiKey, keys.set_status(self.conn, key.id, "archived"))
        still = cast(ApiKey, keys.set_status(self.conn, key.id, "active"))
        self.assertEqual(still.status, "archived")
        self.assertEqual(still.archived_at, archived.archived_at)

    def test_unknown_status_rejected(self):
        key, _ = keys.create_key(self.conn)
        with self.assertRaises(ValueError):
            keys.set_status(self.conn, key.id, "gone")

    def test_secret_hash_unique(self):
        _, secret = keys.create_key(self.conn)
        with self.assertRaises(sqlite3.IntegrityError):
            # direct insert with the same hash mimics a duplicate secret
            self.conn.execute(
                "INSERT INTO api_keys (id, secret_hash, status, created_at)"
                " VALUES ('dup', ?, 'active', '2026-01-01T00:00:00Z')",
                (keys.secret_hash(secret),))


if __name__ == "__main__":
    unittest.main()
