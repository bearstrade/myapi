"""Users storage — pbkdf2 password hashing, CRUD,
duplicate username, password change, disable/enable, delete gates."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from storage import keys as keys_store
from storage import users as users_store

PASSWORD = "correct-horse-8"


class PasswordHashingTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def test_hash_format_and_salting(self):
        first = users_store.hash_password(PASSWORD)
        second = users_store.hash_password(PASSWORD)
        self.assertTrue(first.startswith("pbkdf2_sha256$"))
        parts = first.split("$")
        self.assertEqual(len(parts), 4)
        self.assertGreaterEqual(int(parts[1]), 100_000)  #
        self.assertNotEqual(first, second)  # per-hash random salt
        self.assertNotIn(PASSWORD, first)   # plaintext never stored

    def test_verify_roundtrip_and_negative_cases(self):
        stored = users_store.hash_password(PASSWORD)
        self.assertTrue(users_store.verify_password(stored, PASSWORD))
        self.assertFalse(users_store.verify_password(stored, "wrong-pass-1"))
        self.assertFalse(users_store.verify_password("garbage", PASSWORD))
        self.assertFalse(users_store.verify_password("", PASSWORD))


class UsersCrudTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def test_create_user_shape_and_defaults(self):
        user = users_store.create_user(self.conn, "alice", "Alice A",
                                       PASSWORD)
        self.assertEqual(user.username, "alice")
        self.assertEqual(user.display_name, "Alice A")
        self.assertEqual(user.status, "active")
        self.assertIsNone(user.disabled_at)
        self.assertTrue(user.created_at.endswith("Z"))
        self.assertNotIn(PASSWORD, user.password_hash)
        # duplicate username -> storage-level rejection (handler maps 409)
        with self.assertRaises(users_store.DuplicateUsernameError):
            users_store.create_user(self.conn, "alice", None, PASSWORD)

    def test_lookup_by_id_and_username_case_sensitive(self):
        users_store.create_user(self.conn, "bob", None, PASSWORD)
        self.assertIsNotNone(users_store.get_user_by_username(self.conn, "bob"))
        self.assertIsNone(users_store.get_user_by_username(self.conn, "Bob"))

    def test_validation_error_helpers(self):
        self.assertIsNotNone(users_store.username_error("ab"))          # too short
        self.assertIsNotNone(users_store.username_error("a" * 33))      # too long
        self.assertIsNotNone(users_store.username_error("bad name!"))   # charset
        self.assertIsNone(users_store.username_error("ok-name_1"))
        self.assertIsNotNone(users_store.password_error("short"))
        self.assertIsNone(users_store.password_error("long-enough-8"))

    def test_list_users_with_key_stats_joins(self):
        alice = users_store.create_user(self.conn, "alice", None, PASSWORD)
        users_store.create_user(self.conn, "bob", None, PASSWORD)
        keys_store.create_key(self.conn, label="a1", limit_in=100,
                              limit_out=100, user_id=alice.id)
        keys_store.create_key(self.conn, label="a2", user_id=alice.id,
                              limit_in=0, limit_out=0)
        rows = {row["username"]: row
                for row in users_store.list_users_with_key_stats(self.conn)}
        self.assertEqual(rows["alice"]["keys_count"], 2)
        self.assertEqual(rows["alice"]["spent_in"], 0)  # no facts yet
        self.assertEqual(rows["bob"]["keys_count"], 0)
        self.assertEqual(rows["bob"]["spent_out"], 0)

    def test_set_password_replaces_hash(self):
        user = users_store.create_user(self.conn, "carol", None, PASSWORD)
        old_hash = user.password_hash
        updated = users_store.set_password(self.conn, user.id, "new-pass-99")
        self.assertIsNotNone(updated)
        self.assertNotEqual(updated.password_hash, old_hash)
        self.assertFalse(users_store.verify_password(
            updated.password_hash, PASSWORD))
        self.assertTrue(users_store.verify_password(
            updated.password_hash, "new-pass-99"))

    def test_set_password_unknown_user_is_none(self):
        self.assertIsNone(
            users_store.set_password(self.conn, "zzz", "new-pass-99"))

    def test_disable_enable_stamps(self):
        user = users_store.create_user(self.conn, "dave", None, PASSWORD)
        disabled = users_store.set_status(self.conn, user.id, "disabled")
        self.assertEqual(disabled.status, "disabled")
        self.assertTrue(disabled.disabled_at)
        again = users_store.set_status(self.conn, user.id, "disabled")
        self.assertEqual(again.disabled_at, disabled.disabled_at)  # idempotent
        enabled = users_store.set_status(self.conn, user.id, "active")
        self.assertEqual(enabled.status, "active")
        self.assertIsNone(enabled.disabled_at)

    def test_set_status_unknown_user_is_none(self):
        self.assertIsNone(users_store.set_status(self.conn, "zzz", "disabled"))

    def test_delete_disabled_user_without_keys(self):
        user = users_store.create_user(self.conn, "erin", None, PASSWORD)
        users_store.set_status(self.conn, user.id, "disabled")
        result = users_store.delete_user(self.conn, user.id,
                                         archive_keys=False)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["keys_archived"], 0)
        self.assertIsNone(users_store.get_user(self.conn, user.id))

    def test_delete_active_user_with_live_keys_is_refused(self):
        user = users_store.create_user(self.conn, "frank", None, PASSWORD)
        keys_store.create_key(self.conn, label="live", user_id=user.id,
                              limit_in=0, limit_out=0)
        with self.assertRaises(users_store.UserHasLiveKeysError):
            users_store.delete_user(self.conn, user.id, archive_keys=False)

    def test_delete_with_archive_keys_flag_archives_and_releases(self):
        user = users_store.create_user(self.conn, "grace", None, PASSWORD)
        key, _ = keys_store.create_key(self.conn, label="live",
                                       user_id=user.id, limit_in=0,
                                       limit_out=0)
        result = users_store.delete_user(self.conn, user.id,
                                         archive_keys=True)
        self.assertTrue(result["deleted"])
        self.assertEqual(result["keys_archived"], 1)
        archived = keys_store.get_key(self.conn, key.id)
        self.assertEqual(archived.status, "archived")   # not deleted
        self.assertIsNone(archived.user_id)             # owner released
        self.assertIsNone(users_store.get_user(self.conn, user.id))

    def test_delete_unknown_user_is_none(self):
        self.assertIsNone(users_store.delete_user(self.conn, "zzz",
                                                  archive_keys=False))


if __name__ == "__main__":
    unittest.main()
