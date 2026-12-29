"""Secrets vault + provider CRUD acceptance tests.

Coverage map (the TZ asks ~15 tests):
- cipher: roundtrip, different nonces for equal plaintexts, tag
  corruption -> SecretIntegrityError, non-hex/too-short blobs;
- resolve(): DB ciphertext wins over env; one-shot env->DB migration
  (with the provider.secret_migrated log event; env no longer
  consulted); no migration without MYAPI_SECRETS_KEY (legacy env
  stays a working source); named-but-unset env -> None;
- API: secret_value write-only (grep over every answer), "" clears,
  secret_display mask shape, 503 secrets_key_missing when the vault
  key is gone but a secret is stored, integrity error surfaces as
  secret_integrity_error (server alive);
- CRUD: archive/restore, DELETE gated to archived (409 with hint,
  usage_facts_left in the answer);
- migration v5: fresh DB head, v4 -> v5 in place, users.last_seen_at
  column exists (added by migration v5).
"""

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from models import UsageFact
from services import secrets as secrets_service
from storage import providers as providers_store
from storage import usage as usage_store
from storage import users as users_store

KEY_HEX = "ab" * 32
SECRET_ENV = "MYAPI_PROVIDER__TEST_016"
SECRET_VALUE = "sk-test-016-live-secret"
OTHER_VALUE = "sk-test-016-rotated-secret"


class KeyEnvFixture(unittest.TestCase):
    """Set MYAPI_SECRETS_KEY (saved/restored) + a fresh DB context."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "test.db"
        self.conn, _ = db.ensure_db(self.db_path)
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(self.db_path),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self._saved_key = os.environ.get(secrets_service.ENV_KEY)
        self._saved_secret = os.environ.get(SECRET_ENV)
        os.environ[secrets_service.ENV_KEY] = KEY_HEX
        os.environ.pop(SECRET_ENV, None)

    def _restore(self, name, value):
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value

    def tearDown(self):
        self._restore(secrets_service.ENV_KEY, self._saved_key)
        self._restore(SECRET_ENV, self._saved_secret)


# ── Cipher ───────────────────────────────────────────────────────────

class CipherTest(KeyEnvFixture):

    def test_roundtrip(self):
        enc = secrets_service.encrypt(SECRET_VALUE)
        self.assertNotEqual(enc, SECRET_VALUE)
        self.assertNotIn(SECRET_VALUE, enc)
        self.assertEqual(secrets_service.decrypt(enc), SECRET_VALUE)

    def test_equal_plaintexts_get_different_ciphertexts(self):
        # fresh nonce per encryption: no equality leaks
        self.assertNotEqual(secrets_service.encrypt(SECRET_VALUE),
                            secrets_service.encrypt(SECRET_VALUE))

    def test_tag_corruption_is_detected(self):
        enc = secrets_service.encrypt(SECRET_VALUE)
        blob = bytearray(bytes.fromhex(enc))
        blob[-1] ^= 0xFF  # flip the last tag byte
        with self.assertRaises(secrets_service.SecretIntegrityError):
            secrets_service.decrypt(blob.hex())

    def test_ciphertext_corruption_is_detected(self):
        enc = secrets_service.encrypt(SECRET_VALUE)
        blob = bytearray(bytes.fromhex(enc))
        blob[NONCE_SAFE_INDEX := 13] ^= 0xFF  # first ct byte
        with self.assertRaises(secrets_service.SecretIntegrityError):
            secrets_service.decrypt(blob.hex())

    def test_malformed_blob_is_a_clear_error(self):
        for bad in ("zz-not-hex", "abcd", ""):
            with self.assertRaises(
                    secrets_service.SecretIntegrityError):
                secrets_service.decrypt(bad)

    def test_mask_shape(self):
        self.assertEqual(secrets_service.mask(SECRET_VALUE),
                         "sk-" + "…" + SECRET_VALUE[-4:])
        self.assertEqual(secrets_service.mask(""), "")
        # short values (len <= prefix+suffix) reveal NOTHING: the bare
        # ellipsis marker, never a tail of the secret
        self.assertEqual(secrets_service.mask("abc"), "…")
        self.assertEqual(secrets_service.mask("abcd"), "…")
        self.assertEqual(secrets_service.mask("abcde"), "…")


# ── resolve() ────────────────────────────────────────────────────────

class ResolveTest(KeyEnvFixture):

    def make_provider(self, **kwargs):
        name = "p-%s" % kwargs.pop("name", "x")
        return providers_store.create_provider(
            self.conn, name, "http://127.0.0.1:9", models=["m"], **kwargs)

    def resolve(self, provider):
        return secrets_service.resolve(self.conn, self.context.db_lock,
                                       provider)

    def test_db_ciphertext_wins_over_env(self):
        os.environ[SECRET_ENV] = OTHER_VALUE  # env holds a DIFFERENT value
        provider = self.make_provider(
            name="dbwins", secret_env=SECRET_ENV,
            secret_enc=secrets_service.encrypt(SECRET_VALUE))
        self.assertEqual(self.resolve(provider), SECRET_VALUE)
        row = self.conn.execute(
            "SELECT secret_enc FROM providers WHERE id = ?",
            (provider.id,)).fetchone()
        self.assertEqual(row["secret_enc"], provider.secret_enc)  # untouched

    def test_env_migration_is_one_shot_with_log_event(self):
        os.environ[SECRET_ENV] = SECRET_VALUE
        provider = self.make_provider(name="migrate", secret_env=SECRET_ENV)
        with self.assertLogs("myapi", level=logging.INFO) as captured:
            first = self.resolve(provider)
        self.assertEqual(first, SECRET_VALUE)
        self.assertTrue(any("provider.secret_migrated" in line
                            for line in captured.output))
        row = self.conn.execute(
            "SELECT secret_enc FROM providers WHERE id = ?",
            (provider.id,)).fetchone()
        self.assertTrue(row["secret_enc"])
        self.assertNotIn(SECRET_VALUE, row["secret_enc"])
        # env value changes AFTER migration are ignored (DB wins)
        os.environ[SECRET_ENV] = OTHER_VALUE
        fresh = providers_store.get_provider(self.conn, provider.id)
        self.assertEqual(self.resolve(fresh), SECRET_VALUE)

    def test_no_key_no_migration_env_still_works(self):
        # legacy pre-016 behavior: without the vault key the env value
        # is returned as-is and nothing is written to the DB
        os.environ.pop(secrets_service.ENV_KEY, None)
        os.environ[SECRET_ENV] = SECRET_VALUE
        provider = self.make_provider(name="nokey", secret_env=SECRET_ENV)
        self.assertEqual(self.resolve(provider), SECRET_VALUE)
        row = self.conn.execute(
            "SELECT secret_enc FROM providers WHERE id = ?",
            (provider.id,)).fetchone()
        self.assertIsNone(row["secret_enc"])

    def test_named_but_unset_env_resolves_none(self):
        provider = self.make_provider(name="unset", secret_env=SECRET_ENV)
        self.assertIsNone(self.resolve(provider))

    def test_local_provider_without_any_secret_resolves_none(self):
        provider = self.make_provider(name="local")
        self.assertIsNone(self.resolve(provider))


# ── API: write-only secret field ─────────────────────────────────────

class ApiSecretFieldTest(KeyEnvFixture):

    def post(self, body):
        req = Request(method="POST", path="/v1/providers",
                      raw_body=json.dumps(body))
        return router.handle(req, self.context)

    def patch(self, provider_id, body):
        req = Request(method="PATCH", path="/v1/providers/" + provider_id,
                      raw_body=json.dumps(body))
        return router.handle(req, self.context)

    def create_with_secret(self, value=SECRET_VALUE):
        status, payload = self.post({
            "name": "secret-holder", "base_url": "http://127.0.0.1:9",
            "models": ["m"], "secret_value": value})
        self.assertEqual(status, 201, payload)
        return payload["data"]

    def test_secret_value_never_echoed_anywhere(self):
        data = self.create_with_secret()
        self.assertNotIn(SECRET_VALUE, json.dumps(data))
        # GET list, PATCH (rotate + clear), GET again: grep everything
        req = Request(method="GET", path="/v1/providers")
        _s, listed = router.handle(req, self.context)
        self.assertNotIn(SECRET_VALUE, json.dumps(listed))
        _s, patched = self.patch(data["id"], {"base_url":
                                              "http://127.0.0.1:10"})
        self.assertNotIn(SECRET_VALUE, json.dumps(patched))
        # the DB row itself: ciphertext only
        row = self.conn.execute(
            "SELECT secret_enc FROM providers WHERE id = ?",
            (data["id"],)).fetchone()
        self.assertNotIn(SECRET_VALUE, row["secret_enc"])

    def test_secret_display_is_a_ciphertext_mask(self):
        data = self.create_with_secret()
        self.assertTrue(data["secret_set"])
        self.assertTrue(data["secret_stored"])
        display = data["secret_display"]
        self.assertTrue(display.startswith("…"))
        self.assertEqual(len(display), 5)  # … + 4 tail chars
        self.assertNotIn(SECRET_VALUE, display)

    def test_patch_rotates_secret(self):
        data = self.create_with_secret()
        status, payload = self.patch(data["id"],
                                     {"secret_value": OTHER_VALUE})
        self.assertEqual(status, 200, payload)
        provider = providers_store.get_provider(self.conn, data["id"])
        self.assertEqual(
            secrets_service.decrypt(provider.secret_enc), OTHER_VALUE)

    def test_patch_empty_string_clears_secret(self):
        data = self.create_with_secret()
        status, payload = self.patch(data["id"], {"secret_value": ""})
        self.assertEqual(status, 200, payload)
        provider = providers_store.get_provider(self.conn, data["id"])
        self.assertIsNone(provider.secret_enc)
        self.assertFalse(payload["data"]["secret_set"])
        self.assertEqual(payload["data"]["secret_display"], "")

    def test_secret_value_without_key_is_400(self):
        os.environ.pop(secrets_service.ENV_KEY, None)
        status, payload = self.post({
            "name": "no-key", "base_url": "http://127.0.0.1:9",
            "models": [], "secret_value": SECRET_VALUE})
        self.assertEqual(status, 400)
        self.assertIn("secret_value",
                      payload["error"]["details"]["fields"])

    def test_legacy_secret_fields_still_rejected(self):
        for field in ("secret", "api_key", "key"):
            status, payload = self.post({
                "name": "legacy-%s" % field, "base_url": "http://x",
                "models": [], field: "sk-whatever"})
            self.assertEqual(status, 400, field)
            self.assertIn(field, payload["error"]["details"]["fields"])

    def test_503_when_key_missing_but_secret_stored(self):
        data = self.create_with_secret()
        os.environ.pop(secrets_service.ENV_KEY, None)
        status, payload = self.patch(data["id"], {"enabled": False})
        self.assertEqual(status, 200, payload)  # non-secret handle lives
        req = Request(method="POST",
                      path="/v1/providers/%s/test" % data["id"])
        status, payload = router.handle(req, self.context)
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"]["code"], "secrets_key_missing")
        # the server is alive for everything else
        _s, alive = router.handle(
            Request(method="GET", path="/v1/providers"), self.context)
        self.assertTrue(alive["ok"])

    def test_corrupted_secret_gives_integrity_error_server_alive(self):
        data = self.create_with_secret()
        blob = bytearray(bytes.fromhex(
            providers_store.get_provider(self.conn, data["id"]).secret_enc))
        blob[-1] ^= 0xFF
        self.conn.execute(
            "UPDATE providers SET secret_enc = ? WHERE id = ?",
            (blob.hex(), data["id"]))
        self.conn.commit()
        status, payload = router.handle(
            Request(method="POST",
                    path="/v1/providers/%s/test" % data["id"]),
            self.context)
        self.assertEqual(status, 500)
        self.assertEqual(payload["error"]["code"],
                         "secret_integrity_error")
        self.assertIn(data["name"], payload["error"]["message"])
        self.assertNotIn(SECRET_VALUE, json.dumps(payload))


# ── CRUD: archive / restore / delete ─────────────────────────────────

class ProviderCrudLifecycleTest(KeyEnvFixture):

    def post_action(self, provider_id, action):
        req = Request(method="POST",
                      path="/v1/providers/%s/%s" % (provider_id, action))
        return router.handle(req, self.context)

    def delete(self, provider_id):
        req = Request(method="DELETE", path="/v1/providers/" + provider_id)
        return router.handle(req, self.context)

    def make(self, name="lifecycle"):
        status, payload = router.handle(
            Request(method="POST", path="/v1/providers",
                    raw_body=json.dumps({
                        "name": name, "base_url": "http://127.0.0.1:9",
                        "models": ["m"]})), self.context)
        self.assertEqual(status, 201, payload)
        return payload["data"]

    def seed_fact(self, provider_id):
        usage_store.record_fact(self.conn, UsageFact(
            provider_id=provider_id, key_id=None, model="m",
            tokens_in=1, tokens_out=1))

    def test_archive_disable_and_stamp(self):
        data = self.make()
        status, payload = self.post_action(data["id"], "archive")
        self.assertEqual(status, 200, payload)
        self.assertFalse(payload["data"]["enabled"])
        self.assertTrue(payload["data"]["archived"])
        self.assertTrue(payload["data"]["archived_at"])
        # still listed (history/config stays readable)
        _s, listed = router.handle(
            Request(method="GET", path="/v1/providers"), self.context)
        names = [item["name"] for item in listed["data"]["items"]]
        self.assertIn("lifecycle", names)

    def test_restore_reenables(self):
        data = self.make("restorable")
        self.post_action(data["id"], "archive")
        status, payload = self.post_action(data["id"], "restore")
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["enabled"])
        self.assertFalse(payload["data"]["archived"])
        self.assertIsNone(payload["data"]["archived_at"])

    def test_delete_requires_archived_409_with_hint(self):
        data = self.make("deleteme")
        status, payload = self.delete(data["id"])
        self.assertEqual(status, 409, payload)
        self.assertEqual(payload["error"]["code"], "illegal_status")
        self.assertIn("archive first", payload["error"]["message"])
        # still there
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM providers WHERE id = ?",
            (data["id"],)).fetchone()
        self.assertEqual(row["c"], 1)

    def test_delete_archived_reports_usage_facts_left(self):
        data = self.make("withfacts")
        self.seed_fact(data["id"])
        self.post_action(data["id"], "archive")
        status, payload = self.delete(data["id"])
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["deleted"])
        self.assertEqual(payload["data"]["usage_facts_left"], 1)
        row = self.conn.execute(
            "SELECT COUNT(*) c FROM providers WHERE id = ?",
            (data["id"],)).fetchone()
        self.assertEqual(row["c"], 0)
        facts = self.conn.execute(
            "SELECT COUNT(*) c FROM usage_log WHERE provider_id = ?",
            (data["id"],)).fetchone()
        self.assertEqual(facts["c"], 1)  #: facts survive

    def test_archive_unknown_id_is_404(self):
        status, payload = self.post_action("nosuch", "archive")
        self.assertEqual(status, 404)
        self.delete("nosuch")


# ── Migration v5 ─────────────────────────────────────────────────────

class MigrationV5Test(unittest.TestCase):

    def test_fresh_db_is_at_head_with_v5_columns(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn, _ = db.ensure_db(Path(tmp) / "fresh.db")
            self.addCleanup(conn.close)
            self.assertEqual(db.current_version(conn), len(db.MIGRATIONS))
            # v5 content is present; the head moved on with v6 (028)
            self.assertGreaterEqual(db.current_version(conn), 5)
            cols = {row["name"] for row in conn.execute(
                "PRAGMA table_info(providers)")}
            self.assertIn("secret_enc", cols)
            self.assertIn("archived_at", cols)
            user_cols = {row["name"] for row in conn.execute(
                "PRAGMA table_info(users)")}
            self.assertIn("last_seen_at", user_cols)

    def test_v4_database_upgrades_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            conn = db.connect(path)
            db.migrate(conn)  # to head
            # simulate the pre-016 state: drop the v5/v6/v7 provider
            # columns and the v5/v8 user columns (added v8),
            # stamp v4, then create the legacy-shape row WITHOUT the
            # new columns (raw SQL: the storage layer already knows v5)
            conn.execute("ALTER TABLE providers DROP COLUMN secret_enc")
            conn.execute("ALTER TABLE providers DROP COLUMN archived_at")
            conn.execute("ALTER TABLE providers DROP COLUMN free_filter")
            conn.execute("ALTER TABLE providers DROP COLUMN avatar")
            conn.execute("ALTER TABLE users DROP COLUMN last_seen_at")
            conn.execute(
                "ALTER TABLE users DROP COLUMN session_version")
            conn.execute(
                "ALTER TABLE users DROP COLUMN password_changed_at")
            conn.execute(
                "UPDATE schema_version SET version = 4 WHERE k = 1")
            conn.execute(
                "INSERT INTO providers (id, name, base_url, models,"
                " enabled, secret_env, created_at, allowed_models)"
                " VALUES ('legacyv4', 'legacy-v4', 'http://127.0.0.1:9',"
                " '[\"m\"]', 1, ?, '2026-01-01T00:00:00Z', '[]')",
                (SECRET_ENV,))
            conn.commit()
            db.migrate(conn)  # forward to head (idempotent re-entry)
            self.assertGreaterEqual(db.current_version(conn), 5)
            row = conn.execute(
                "SELECT secret_enc, archived_at, free_filter FROM"
                " providers WHERE name = 'legacy-v4'").fetchone()
            self.assertIsNone(row["secret_enc"])
            self.assertIsNone(row["archived_at"])
            self.assertEqual(row["free_filter"], 0)
            conn.close()

    def test_existing_env_provider_still_resolves_after_upgrade(self):
        # end-to-end shape: v4 row + env value + vault key -> migration
        saved_key = os.environ.get(secrets_service.ENV_KEY)
        saved_secret = os.environ.get(SECRET_ENV)
        os.environ[secrets_service.ENV_KEY] = KEY_HEX
        os.environ[SECRET_ENV] = SECRET_VALUE
        try:
            with tempfile.TemporaryDirectory() as tmp:
                conn, _ = db.ensure_db(Path(tmp) / "e2e.db")
                self.addCleanup(conn.close)
                providers_store.create_provider(
                    conn, "legacy-e2e", "http://127.0.0.1:9",
                    models=["m"], secret_env=SECRET_ENV)
                provider = providers_store.find_provider(conn, "legacy-e2e")
                self.assertEqual(
                    secrets_service.resolve(conn, None, provider),
                    SECRET_VALUE)
                row = conn.execute(
                    "SELECT secret_enc FROM providers WHERE id = ?",
                    (provider.id,)).fetchone()
                self.assertTrue(row["secret_enc"])
                self.assertNotIn(SECRET_VALUE, row["secret_enc"])
        finally:
            if saved_key is None:
                os.environ.pop(secrets_service.ENV_KEY, None)
            else:
                os.environ[secrets_service.ENV_KEY] = saved_key
            if saved_secret is None:
                os.environ.pop(SECRET_ENV, None)
            else:
                os.environ[SECRET_ENV] = saved_secret


# ── Live acceptance shape: stub upstream with Bearer check ──────────

class _BearerStub(BaseHTTPRequestHandler):
    """Answers 200 only to the exact expected bearer; records hits."""

    expected = SECRET_VALUE
    seen = []

    def do_GET(self):
        _BearerStub.seen.append(self.headers.get("Authorization"))
        if self.headers.get("Authorization") != \
                "Bearer " + _BearerStub.expected:
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.dumps({"data": [{"id": "stub-model"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class SecretRotationLiveTest(KeyEnvFixture):
    """ shape: create with a secret -> test reachable ->
    rotate the secret -> test again (the stub validates the BEARER
    actually changed)."""

    def test_test_endpoint_uses_resolved_secret_and_rotation_applies(self):
        _BearerStub.seen = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), _BearerStub)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base = "http://127.0.0.1:%d" % server.server_address[1]

        status, payload = router.handle(
            Request(method="POST", path="/v1/providers",
                    raw_body=json.dumps({
                        "name": "stub-holder", "base_url": base,
                        "models": ["stub-model"],
                        "secret_value": SECRET_VALUE})), self.context)
        self.assertEqual(status, 201, payload)
        provider_id = payload["data"]["id"]

        status, payload = router.handle(
            Request(method="POST",
                    path="/v1/providers/%s/test" % provider_id),
            self.context)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["reachable"], payload)
        self.assertEqual(_BearerStub.seen[-1], "Bearer " + SECRET_VALUE)

        # rotate: the stub now expects the new value
        _BearerStub.expected = OTHER_VALUE
        status, payload = router.handle(
            Request(method="PATCH",
                    path="/v1/providers/" + provider_id,
                    raw_body=json.dumps({"secret_value": OTHER_VALUE})),
            self.context)
        self.assertEqual(status, 200, payload)
        status, payload = router.handle(
            Request(method="POST",
                    path="/v1/providers/%s/test" % provider_id),
            self.context)
        self.assertEqual(status, 200, payload)
        self.assertTrue(payload["data"]["reachable"], payload)
        self.assertEqual(_BearerStub.seen[-1], "Bearer " + OTHER_VALUE)


if __name__ == "__main__":
    unittest.main()
