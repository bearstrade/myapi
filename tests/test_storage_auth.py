"""Storage/auth — authorize valid/bad/revoked/archived keys."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from storage import auth, keys


class AuthTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def test_valid_active_key(self):
        key, secret = keys.create_key(self.conn, label="ok")
        found, reason = auth.authorize(self.conn, secret)
        self.assertEqual(reason, "")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, key.id)
        self.assertEqual(found.status, "active")

    def test_unknown_secret_is_invalid(self):
        self.assertEqual(auth.authorize(self.conn, "myapi-" + "0" * 32),
                         (None, "invalid"))

    def test_empty_and_malformed_are_invalid(self):
        for bad in ("", "   ", "not-a-key"):
            with self.subTest(secret=bad):
                self.assertEqual(auth.authorize(self.conn, bad),
                                 (None, "invalid"))

    def test_revoked_key_is_rejected_with_reason(self):
        key, secret = keys.create_key(self.conn)
        keys.revoke_key(self.conn, key.id)
        self.assertEqual(auth.authorize(self.conn, secret),
                         (None, "revoked"))

    def test_archived_key_is_rejected_with_reason(self):
        key, secret = keys.create_key(self.conn)
        keys.revoke_key(self.conn, key.id)
        keys.archive_key(self.conn, key.id)
        self.assertEqual(auth.authorize(self.conn, secret),
                         (None, "revoked"))


if __name__ == "__main__":
    unittest.main()
