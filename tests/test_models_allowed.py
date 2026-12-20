"""Migration v4, allowed-models validations, proxy 403,
sync canon (added/disappeared/idempotent), /v1/models/available and
the provider test endpoint (reachable true/false)."""

import json
import sqlite3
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
from storage import keys as keys_store
from storage import providers as providers_store


# ── upstream stub: /v1/models (OpenAI form) + /v1/chat/completions ──
class StubUpstream(BaseHTTPRequestHandler):
    models = ["stub-a", "stub-b"]
    chat_ok = True

    def do_GET(self):
        if self.path.endswith("/v1/models"):
            body = json.dumps({
                "object": "list",
                "data": [{"id": m, "object": "model"} for m
                         in StubUpstream.models],
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        usage = {"prompt_tokens": 2, "completion_tokens": 1}
        body = json.dumps({"id": "x", "usage": usage}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ModelsAllowedTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubUpstream)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None):
        raw = json.dumps(body) if body is not None else ""
        req = Request(method=method, path=path, raw_body=raw)
        return router.handle(req, self.context)

    def issue(self, label="k", **kwargs):
        return keys_store.create_key(self.conn, label=label, **kwargs)

    def chat(self, secret, model):
        return self.call("POST", "/v1/chat/completions", {
            "model": model, "messages": [{"role": "user", "content": "x"}],
            "authorization": None,  # placeholder; router reads headers
        }) if False else router.handle(
            Request(method="POST", path="/v1/chat/completions",
                    headers={"authorization": "Bearer %s" % secret},
                    raw_body=json.dumps({
                        "model": model,
                        "messages": [{"role": "user", "content": "x"}]})),
            self.context)


# ── migration v4 ─────────────────────────────────────────────────────
class MigrationV4Test(ModelsAllowedTestBase):
    def test_fresh_db_is_v4(self):
        # v4 content is present; the head moved on with v5
        self.assertGreaterEqual(db.current_version(self.conn), 4)

    def test_migrated_provider_allowed_equals_models(self):
        # build a v3 database by hand, then migrate forward
        self.conn.close()
        path = Path(self._tmp.name) / "v3.db"
        conn_v3 = sqlite3.connect(str(path))
        conn_v3.execute(db.SCHEMA_VERSION_DDL)
        for version, statements in db.MIGRATIONS[:3]:
            for statement in statements:
                conn_v3.execute(statement)
            conn_v3.execute(
                "INSERT OR REPLACE INTO schema_version (k, version)"
                " VALUES (1, ?)", (version,))
        conn_v3.execute(
            "INSERT INTO providers (id, name, base_url, models, enabled,"
            " secret_env, created_at) VALUES ('p1', 'old', 'http://x',"
            " '[\"m1\", \"m2\"]', 1, '', '2026-01-01T00:00:00Z')")
        conn_v3.commit()
        conn_v3.close()
        conn = db.connect(path)
        self.addCleanup(conn.close)
        self.assertEqual(db.current_version(conn), 3)
        self.assertGreaterEqual(db.migrate(conn), 4)  # head: v5 (016)
        row = conn.execute(
            "SELECT models, allowed_models FROM providers").fetchone()
        self.assertEqual(row["allowed_models"], row["models"])
        self.assertEqual(json.loads(row["allowed_models"]), ["m1", "m2"])
        # api_keys.allowed_models stays NULL (no restriction)
        columns = {row[1] for row in conn.execute(
            "PRAGMA table_info(api_keys)")}
        self.assertIn("allowed_models", columns)

    def test_migration_is_idempotent(self):
        head = db.migrate(self.conn)
        self.assertEqual(db.migrate(self.conn), head)


# ── provider allowed_models PATCH validation ─────────────────────────
class ProviderAllowedPatchTest(ModelsAllowedTestBase):
    def setUp(self):
        super().setUp()
        provider = providers_store.create_provider(
            self.conn, "stub", "http://127.0.0.1:%d" % self.port,
            models=["stub-a", "stub-b"])
        self.provider_id = provider.id

    def test_patch_allowed_ok(self):
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % self.provider_id,
            {"allowed_models": ["stub-a"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["allowed_models"], ["stub-a"])

    def test_patch_allowed_foreign_is_400_with_names(self):
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % self.provider_id,
            {"allowed_models": ["stub-a", "not-ours"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")
        self.assertIn("not-ours", payload["error"]["message"])
        self.assertIn("foreign", payload["error"]["details"])

    def test_create_with_allowed_default_all(self):
        status, payload = self.call("POST", "/v1/providers", {
            "name": "second", "base_url": "http://y",
            "models": ["m1", "m2"]})
        self.assertEqual(status, 201)
        self.assertEqual(payload["data"]["allowed_models"], ["m1", "m2"])

    def test_patch_models_prunes_allowed(self):
        self.call("PATCH", "/v1/providers/%s" % self.provider_id,
                  {"allowed_models": ["stub-a", "stub-b"]})
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % self.provider_id,
            {"models": ["stub-b"]})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["allowed_models"], ["stub-b"])


# ── sync canon ───────────────────────────────────────────────────────
class SyncModelsTest(ModelsAllowedTestBase):
    def setUp(self):
        super().setUp()
        provider = providers_store.create_provider(
            self.conn, "stub", "http://127.0.0.1:%d" % self.port,
            models=["stub-a"])
        self.provider_id = provider.id

    def test_sync_added_not_in_allowed(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertEqual(data["fetched"], 2)
        self.assertEqual(data["added"], ["stub-b"])
        self.assertEqual(data["disappeared"], [])
        provider = providers_store.get_provider(self.conn,
                                                self.provider_id)
        self.assertEqual(provider.models, ["stub-a", "stub-b"])
        # new arrivals are NOT allowed (explicit opt-in)
        self.assertEqual(provider.allowed_models, ["stub-a"])

    def test_sync_disappeared_removed_from_both(self):
        StubUpstream.models = ["stub-b"]
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["disappeared"], ["stub-a"])
        provider = providers_store.get_provider(self.conn,
                                                self.provider_id)
        self.assertEqual(provider.models, ["stub-b"])
        self.assertEqual(provider.allowed_models, [])

    def test_sync_idempotent(self):
        first = self.call("POST",
                          "/v1/providers/%s/sync-models" % self.provider_id)
        second = self.call("POST",
                           "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(
            second[1]["data"]["added"], [],
            "second sync must not re-add anything")
        self.assertEqual(second[1]["data"]["fetched"],
                         first[1]["data"]["fetched"])

    def test_sync_unreachable_is_502(self):
        dead = providers_store.create_provider(
            self.conn, "dead", "http://127.0.0.1:1", models=[])
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % dead.id)
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "upstream_error")


# ── /v1/models/available ─────────────────────────────────────────────
class ModelsAvailableTest(ModelsAllowedTestBase):
    def test_available_lists_only_allowed_of_enabled(self):
        on = providers_store.create_provider(
            self.conn, "on", "http://x", models=["m1", "m2"],
            allowed_models=["m1"])
        providers_store.create_provider(
            self.conn, "off", "http://y", models=["m3"],
            allowed_models=["m3"], enabled=False)
        status, payload = self.call("GET", "/v1/models/available")
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        # free flag rides along — False for regular cards
        self.assertEqual(items, [{"model": "m1",
                                  "provider_id": on.id,
                                  "provider_name": "on",
                                  "free": False}])
        self.assertEqual(payload["data"]["total"], 1)


# ── keys allowed_models ──────────────────────────────────────────────
class KeyAllowedModelsTest(ModelsAllowedTestBase):
    def setUp(self):
        super().setUp()
        self.provider = providers_store.create_provider(
            self.conn, "stub", "http://127.0.0.1:%d" % self.port,
            models=["stub-a", "stub-b", "stub-c"],
            allowed_models=["stub-a", "stub-b"])

    def test_create_key_valid_allowed(self):
        status, payload = self.call("POST", "/v1/keys", {
            "label": "limited", "allowed_models": ["stub-a"]})
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["allowed_models"], ["stub-a"])

    def test_create_key_foreign_model_400_with_hint(self):
        status, payload = self.call("POST", "/v1/keys", {
            "label": "bad", "allowed_models": ["stub-c", "nope"]})
        self.assertEqual(status, 400)
        fields = payload["error"]["details"]["fields"]
        self.assertIn("available", fields["allowed_models"])
        self.assertIn("stub-a", fields["allowed_models"])  # hint list

    def test_create_key_null_default(self):
        status, payload = self.call("POST", "/v1/keys", {"label": "free"})
        self.assertEqual(status, 201)
        self.assertIsNone(payload["data"]["allowed_models"])
        # list answers carry the field too
        status, payload = self.call("GET", "/v1/keys")
        self.assertEqual(payload["data"]["items"][0]["allowed_models"],
                         None)

    def test_proxy_allowed_model_200_forbidden_403(self):
        key, secret = self.issue(label="limited",
                                 allowed_models=["stub-a"])
        status, _payload = self.chat(secret, "stub-a")
        self.assertEqual(status, 200)
        status, payload = self.chat(secret, "stub-b")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "model_not_allowed")

    def test_proxy_null_key_uses_all_allowed(self):
        key, secret = self.issue(label="free")
        status, _payload = self.chat(secret, "stub-a")
        self.assertEqual(status, 200)
        # stub-c is in models but NOT allowed -> 403 even for a free key
        status, payload = self.chat(secret, "stub-c")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "model_not_allowed")

    def test_proxy_unknown_model_still_404(self):
        key, secret = self.issue(label="who")
        status, payload = self.chat(secret, "ghost")
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "model_not_found")


# ── provider test endpoint ───────────────────────────────────────────
class ProviderTestEndpointTest(ModelsAllowedTestBase):
    def test_reachable_true_with_latency(self):
        provider = providers_store.create_provider(
            self.conn, "live", "http://127.0.0.1:%d" % self.port,
            models=["stub-a"])
        status, payload = self.call(
            "POST", "/v1/providers/%s/test" % provider.id)
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertTrue(data["reachable"])
        self.assertIsInstance(data["latency_ms"], int)
        self.assertEqual(data["models_reported"], 2)

    def test_unreachable_is_reachable_false_with_error(self):
        dead = providers_store.create_provider(
            self.conn, "dead", "http://127.0.0.1:1", models=[])
        status, payload = self.call(
            "POST", "/v1/providers/%s/test" % dead.id)
        self.assertEqual(status, 200)  # unreachability is not an error
        data = payload["data"]
        self.assertFalse(data["reachable"])
        self.assertTrue(data["error"])
        # no secret value ever leaks into the error string
        self.assertNotIn("fixture", str(data["error"]))

    def test_changes_no_data(self):
        provider = providers_store.create_provider(
            self.conn, "live", "http://127.0.0.1:%d" % self.port,
            models=["stub-a"], allowed_models=[])
        self.call("POST", "/v1/providers/%s/test" % provider.id)
        fresh = providers_store.get_provider(self.conn, provider.id)
        self.assertEqual(fresh.models, ["stub-a"])
        self.assertEqual(fresh.allowed_models, [])


if __name__ == "__main__":
    unittest.main()
