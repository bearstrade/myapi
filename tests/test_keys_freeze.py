"""Freeze/unfreeze transition matrix, frozen keys in
the proxy (403 key_frozen), revoke from frozen, DELETE of archived keys
and the orphaned-facts pin behavior."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from models import UsageFact
from storage import auth, keys as keys_store, usage as usage_store


def make_request(method, path, body=None, headers=None):
    # the real server lowercases header names before dispatch — match it
    return Request(method=method, path=path,
                   raw_body=json.dumps(body) if body is not None else "",
                   headers={k.lower(): v
                            for k, v in (headers or {}).items()})


class FreezeStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def _key(self, label="probe"):
        key, secret = keys_store.create_key(self.conn, label=label,
                                            limit_in=0, limit_out=0)
        self.addCleanup(self.conn.commit)
        return key, secret

    def test_active_to_frozen_to_active_roundtrip(self):
        key, _ = self._key()
        frozen = keys_store.freeze_key(self.conn, key.id)
        self.assertEqual(frozen.status, "frozen")
        self.assertTrue(frozen.frozen_at)
        stamp = frozen.frozen_at
        # refreeze is idempotent and keeps the ORIGINAL stamp
        again = keys_store.freeze_key(self.conn, key.id)
        self.assertEqual(again.frozen_at, stamp)
        unfrozen = keys_store.unfreeze_key(self.conn, key.id)
        self.assertEqual(unfrozen.status, "active")
        self.assertIsNone(unfrozen.frozen_at)  # pause stamp cleared
        self.assertIsNone(unfrozen.revoked_at)

    def test_unfreeze_on_active_is_idempotent(self):
        key, _ = self._key()
        same = keys_store.unfreeze_key(self.conn, key.id)
        self.assertEqual(same.status, "active")

    def test_freeze_on_revoked_and_archived_is_409_material(self):
        key, _ = self._key()
        keys_store.revoke_key(self.conn, key.id)
        with self.assertRaises(keys_store.IllegalTransitionError):
            keys_store.freeze_key(self.conn, key.id)
        keys_store.archive_key(self.conn, key.id)
        with self.assertRaises(keys_store.IllegalTransitionError):
            keys_store.freeze_key(self.conn, key.id)

    def test_unfreeze_on_revoked_and_archived_is_409_material(self):
        key, _ = self._key()
        keys_store.revoke_key(self.conn, key.id)
        with self.assertRaises(keys_store.IllegalTransitionError):
            keys_store.unfreeze_key(self.conn, key.id)

    def test_revoke_from_frozen_without_unfreeze(self):
        key, secret = self._key()
        keys_store.freeze_key(self.conn, key.id)
        revoked = keys_store.revoke_key(self.conn, key.id)
        self.assertEqual(revoked.status, "revoked")
        self.assertIsNone(revoked.frozen_at)
        # a frozen-then-revoked key stays dead: unfreeze is refused
        with self.assertRaises(keys_store.IllegalTransitionError):
            keys_store.unfreeze_key(self.conn, key.id)
        self.assertEqual(auth.authorize(self.conn, secret),
                         (None, "revoked"))

    def test_frozen_and_unfrozen_authorize_reasons(self):
        key, secret = self._key()
        keys_store.freeze_key(self.conn, key.id)
        self.assertEqual(auth.authorize(self.conn, secret), (None, "frozen"))
        keys_store.unfreeze_key(self.conn, key.id)
        found, reason = auth.authorize(self.conn, secret)
        self.assertEqual(reason, "")
        self.assertEqual(found.id, key.id)

    def test_spent_and_limits_survive_freeze(self):
        key, _ = self._key()
        usage_store.record_usage(self.conn, UsageFact(
            key_id=key.id, provider_id="p", model="m", tokens_in=10,
            tokens_out=5))
        keys_store.freeze_key(self.conn, key.id)
        frozen = keys_store.get_key(self.conn, key.id)
        self.assertEqual((frozen.spent_in, frozen.spent_out), (10, 5))


class FreezeApiTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)

    def call(self, method, path, body=None, headers=None):
        # the real server lowercases header names before dispatch — match it
        headers = {k.lower(): v for k, v in (headers or {}).items()}
        return router.handle(make_request(method, path, body, headers),
                             self.context)

    def _issue(self):
        status, payload = self.call("POST", "/v1/keys", {"label": "k"})
        self.assertEqual(status, 201, payload)
        return payload["data"]

    def test_freeze_unfreeze_route_answers(self):
        data = self._issue()
        status, payload = self.call("POST", "/v1/keys/%s/freeze" % data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "frozen")
        self.assertTrue(payload["data"]["frozen_at"])
        status, payload = self.call(
            "POST", "/v1/keys/%s/unfreeze" % data["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["status"], "active")
        self.assertIsNone(payload["data"]["frozen_at"])

    def test_freeze_on_revoked_is_409(self):
        data = self._issue()
        self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        status, payload = self.call("POST", "/v1/keys/%s/freeze" % data["id"])
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "illegal_status")

    def test_unknown_id_freeze_unfreeze_404(self):
        for path in ("/v1/keys/zzz/freeze", "/v1/keys/zzz/unfreeze"):
            with self.subTest(route=path):
                status, payload = self.call("POST", path)
                self.assertEqual(status, 404)
                self.assertEqual(payload["error"]["code"], "not_found")

    def test_proxy_rejects_frozen_key_with_403_key_frozen(self):
        data = self._issue()
        self.call("POST", "/v1/keys/%s/freeze" % data["id"])
        request = make_request(
            "POST", "/v1/chat/completions", {"model": "m", "messages": []},
            headers={"Authorization": "Bearer %s" % data["secret"]})
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "key_frozen")
        # after unfreeze the SAME key passes the gate again (reaches the
        # body/model validation, i.e. past authorization)
        self.call("POST", "/v1/keys/%s/unfreeze" % data["id"])
        status, payload = router.handle(request, self.context)
        self.assertEqual(status, 400)  # invalid messages -> validation
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_delete_archived_key_ok_with_facts_count(self):
        data = self._issue()
        key_id = data["id"]
        usage_store.record_fact(self.context.db, UsageFact(
            key_id=key_id, provider_id="p", model="m", tokens_in=3,
            tokens_out=1))
        self.call("POST", "/v1/keys/%s/revoke" % key_id)
        self.call("POST", "/v1/keys/%s/archive" % key_id)
        status, payload = self.call("DELETE", "/v1/keys/%s" % key_id)
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["deleted"])
        self.assertEqual(payload["data"]["usage_facts_left"], 1)
        # the row is really gone; the fact remains (pin)
        status, payload = self.call("GET", "/v1/keys/%s" % key_id)
        self.assertEqual(status, 404)
        row = self.context.db.execute(
            "SELECT COUNT(*) FROM usage_log WHERE key_id = ?",
            (key_id,)).fetchone()[0]
        self.assertEqual(row, 1)

    def test_delete_non_archived_is_409_with_hint(self):
        data = self._issue()
        status, payload = self.call("DELETE", "/v1/keys/%s" % data["id"])
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "illegal_status")
        self.assertIn("archive first", payload["error"]["message"])
        self.call("POST", "/v1/keys/%s/revoke" % data["id"])
        status, payload = self.call("DELETE", "/v1/keys/%s" % data["id"])
        self.assertEqual(status, 409)  # revoked is still not enough
        self.assertIn("archive first", payload["error"]["message"])

    def test_delete_unknown_key_404(self):
        status, payload = self.call("DELETE", "/v1/keys/zzz")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")


if __name__ == "__main__":
    unittest.main()
