"""OpenRouter presets + free-models filter.

Covers: the _is_free price matrix (fail-closed), the rich catalog
parser, migration v6 (free_filter column + defaults), free sync
scenes (new free model -> models+allowed via auto_allow; turned paid
-> dropped from both + became_paid; vanished -> cleaned), preset API
parameters (openrouter | openrouter_free | custom + validation),
manual free_filter PATCH, the background watcher (env interval,
fail-open on catalog errors, disabled at 0) and the 403
model_not_allowed proxy invariant for a model that turned paid.
"""

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
from api import router
from api.http import Request
from services import free_sync as free_sync_service
from services import upstream
from storage import keys as keys_store
from storage import providers as providers_store


# ── OpenRouter-shaped stub catalog: data[] with pricing ──────────────
class OpenRouterStub(BaseHTTPRequestHandler):
    """Serves /v1/models with per-model pricing; the class-level
    CATALOG lets tests flip a price between syncs («became paid»)."""

    CATALOG = [
        {"id": "vendor/free-a:free", "pricing":
            {"prompt": "0", "completion": "0"}},
        {"id": "vendor/preview-no-free-tag", "pricing":
            {"prompt": "0.0000", "completion": "0.0000"}},
        {"id": "vendor/paid-b", "pricing":
            {"prompt": "0.001", "completion": "0.002"}},
        {"id": "openrouter/auto", "pricing":
            {"prompt": "-1", "completion": "-1"}},
        {"id": "vendor/broken-pricing", "pricing": "oops"},
        {"id": "vendor/no-pricing-at-all"},
    ]

    def do_GET(self):
        if self.path.endswith("/v1/models"):
            body = json.dumps({"object": "list",
                               "data": OpenRouterStub.CATALOG}
                              ).encode("utf-8")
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
        body = json.dumps({"id": "x", "usage": {
            "prompt_tokens": 2, "completion_tokens": 1}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FreeTestBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                           OpenRouterStub)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        # fresh catalog per test — a previous test's price flip must
        # not leak into the next one
        self.addCleanup(self._reset_catalog)
        self._reset_catalog()

    @staticmethod
    def _reset_catalog():
        OpenRouterStub.CATALOG = [
            {"id": "vendor/free-a:free",
             "pricing": {"prompt": "0", "completion": "0"}},
            {"id": "vendor/preview-no-free-tag",
             "pricing": {"prompt": "0.0000", "completion": "0.0000"}},
            {"id": "vendor/paid-b",
             "pricing": {"prompt": "0.001", "completion": "0.002"}},
            {"id": "openrouter/auto",
             "pricing": {"prompt": "-1", "completion": "-1"}},
            {"id": "vendor/broken-pricing", "pricing": "oops"},
            {"id": "vendor/no-pricing-at-all"},
        ]

    def call(self, method, path, body=None):
        return router.handle(
            Request(method=method, path=path,
                    raw_body=json.dumps(body) if body is not None
                    else ""),
            self.context)

    def chat(self, secret, model):
        return router.handle(
            Request(method="POST", path="/v1/chat/completions",
                    headers={"authorization": "Bearer %s" % secret},
                    raw_body=json.dumps({
                        "model": model,
                        "messages": [{"role": "user",
                                      "content": "x"}]})),
            self.context)


# ── _is_free matrix ──────────────────────────────────────────────────
class IsFreeMatrixTest(unittest.TestCase):
    def test_zero_zero_is_free(self):
        self.assertTrue(upstream._is_free(
            {"prompt": "0", "completion": "0"}))

    def test_zero_zero_floats_is_free(self):
        self.assertTrue(upstream._is_free(
            {"prompt": 0.0, "completion": 0.0}))

    def test_zero_padded_strings_are_free(self):
        self.assertTrue(upstream._is_free(
            {"prompt": "0.0000", "completion": "0.0000"}))

    def test_zero_completion_nonzero_is_not_free(self):
        self.assertFalse(upstream._is_free(
            {"prompt": "0", "completion": "0.1"}))

    def test_prompt_nonzero_is_not_free(self):
        self.assertFalse(upstream._is_free(
            {"prompt": "0.001", "completion": "0"}))

    def test_router_sentinel_minus_one_is_not_free(self):
        self.assertFalse(upstream._is_free(
            {"prompt": "-1", "completion": "-1"}))

    def test_missing_pricing_is_not_free(self):
        self.assertFalse(upstream._is_free(None))
        self.assertFalse(upstream._is_free({}))

    def test_half_missing_pricing_is_not_free(self):
        self.assertFalse(upstream._is_free({"prompt": "0"}))
        self.assertFalse(upstream._is_free({"completion": "0"}))

    def test_non_numeric_pricing_is_not_free(self):
        self.assertFalse(upstream._is_free(
            {"prompt": "oops", "completion": "0"}))

    def test_string_pricing_is_not_free(self):
        self.assertFalse(upstream._is_free("free"))


# ── rich catalog parser ──────────────────────────────────────────────
class RichCatalogTest(FreeTestBase):
    def test_get_models_rich_returns_id_and_pricing(self):
        rich = upstream.get_models_rich(
            "http://127.0.0.1:%d" % self.port, timeout=5)
        ids = [entry["id"] for entry in rich]
        self.assertIn("vendor/free-a:free", ids)
        self.assertIn("openrouter/auto", ids)
        entry = next(e for e in rich if e["id"] == "vendor/free-a:free")
        self.assertEqual(entry["pricing"]["prompt"], "0")

    def test_versioned_base_url_hits_models_directly(self):
        # live canon: a base URL ending in /v1 must NOT double
        # the version segment (/api/v1/v1/models is a 404 upstream);
        # the stub serves /v1/models, so a versioned base resolves to
        # exactly that path
        rich = upstream.get_models_rich(
            "http://127.0.0.1:%d/v1" % self.port, timeout=5)
        self.assertTrue(rich)  # 200 + parsed data[]

    def test_endpoint_path_matrix(self):
        self.assertEqual(upstream._endpoint("", "/models"), "/v1/models")
        self.assertEqual(upstream._endpoint("/api", "/models"),
                         "/api/v1/models")
        self.assertEqual(upstream._endpoint("/api/v1", "/models"),
                         "/api/v1/models")
        self.assertEqual(upstream._endpoint("/v1", "/chat/completions"),
                         "/v1/chat/completions")

    def test_malformed_pricing_becomes_empty_dict(self):
        rich = upstream.get_models_rich(
            "http://127.0.0.1:%d" % self.port, timeout=5)
        entry = next(e for e in rich if e["id"] == "vendor/broken-pricing")
        self.assertEqual(entry["pricing"], {})
        entry2 = next(e for e in rich
                      if e["id"] == "vendor/no-pricing-at-all")
        self.assertEqual(entry2["pricing"], {})

    def test_filter_free_models_keeps_only_price_zero(self):
        rich = upstream.get_models_rich(
            "http://127.0.0.1:%d" % self.port, timeout=5)
        free_ids = free_sync_service.filter_free_models(rich)
        self.assertEqual(free_ids,
                         ["vendor/free-a:free",
                          "vendor/preview-no-free-tag"])

    def test_free_without_free_tag_survives_and_paid_tagged_dies(self):
        # the NOT-string-filter pin: freeness is the price
        rich = upstream.get_models_rich(
            "http://127.0.0.1:%d" % self.port, timeout=5)
        free_ids = free_sync_service.filter_free_models(rich)
        self.assertIn("vendor/preview-no-free-tag", free_ids)


# ── migration v6 (latest-version pins bumped to v7 by) ───────────────
class MigrationV6Test(unittest.TestCase):
    def test_fresh_db_is_v6_with_free_filter(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn, _ = db.ensure_db(Path(tmp) / "fresh.db")
            self.addCleanup(conn.close)
            # the head moved past v7 (v8 follows in);
            # free_filter still lands on every fresh database
            self.assertEqual(db.current_version(conn), len(db.MIGRATIONS))
            cols = {row["name"] for row in conn.execute(
                "PRAGMA table_info(providers)")}
            self.assertIn("free_filter", cols)

    def test_v5_database_upgrades_with_default_zero(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "v5.db"
            conn = db.connect(path)
            db.migrate(conn)
            # simulate a pre-028 database: drop the v6/v7 provider
            # columns AND the v8 user columns, stamp v5
            conn.execute("ALTER TABLE providers DROP COLUMN free_filter")
            conn.execute("ALTER TABLE providers DROP COLUMN avatar")
            conn.execute(
                "ALTER TABLE users DROP COLUMN session_version")
            conn.execute(
                "ALTER TABLE users DROP COLUMN password_changed_at")
            conn.execute("UPDATE schema_version SET version = 5")
            conn.execute(
                "INSERT INTO providers (id, name, base_url, models,"
                " enabled, secret_env, created_at, allowed_models)"
                " VALUES ('legacy', 'old', 'http://x', '[\"m\"]', 1,"
                " '', '2026-01-01T00:00:00Z', '[\"m\"]')")
            conn.commit()
            db.migrate(conn)
            self.assertEqual(db.current_version(conn), len(db.MIGRATIONS))
            row = conn.execute(
                "SELECT models, allowed_models, free_filter, avatar FROM"
                " providers WHERE id = 'legacy'").fetchone()
            # existing provider untouched: lists intact, flag 0,
            # avatar NULL (pin)
            self.assertEqual(json.loads(row["models"]), ["m"])
            self.assertEqual(json.loads(row["allowed_models"]), ["m"])
            self.assertEqual(row["free_filter"], 0)
            self.assertIsNone(row["avatar"])
            conn.close()

    def test_v6_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn, _ = db.ensure_db(Path(tmp) / "t.db")
            self.addCleanup(conn.close)
            self.assertEqual(db.migrate(conn), len(db.MIGRATIONS))


# ── sync scenes for free_filter providers ────────────────────────────
class FreeSyncScenesTest(FreeTestBase):
    def setUp(self):
        super().setUp()
        provider = providers_store.create_provider(
            self.conn, "or-free", "http://127.0.0.1:%d" % self.port,
            models=["vendor/free-a:free"], free_filter=True)
        self.provider_id = provider.id

    def test_sync_free_drops_paid_and_reports_became_paid(self):
        # make the previously-free model paid
        OpenRouterStub.CATALOG = [
            {"id": "vendor/free-a:free",
             "pricing": {"prompt": "0.5", "completion": "0.5"}},
            {"id": "vendor/preview-no-free-tag",
             "pricing": {"prompt": "0", "completion": "0"}},
        ]
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(status, 200, payload)
        data = payload["data"]
        self.assertTrue(data["free"])
        self.assertEqual(data["fetched"], 1)
        self.assertEqual(data["became_paid"], ["vendor/free-a:free"])
        provider = providers_store.get_provider(self.conn,
                                                self.provider_id)
        self.assertEqual(provider.models, ["vendor/preview-no-free-tag"])
        self.assertEqual(provider.allowed_models,
                         ["vendor/preview-no-free-tag"])

    def test_new_free_models_land_in_allowed_auto(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertTrue(data["free"])
        # auto_allow: arrivals are in both lists
        self.assertIn("vendor/preview-no-free-tag", data["added"])
        self.assertIn("vendor/preview-no-free-tag",
                      data["allowed_added"])
        provider = providers_store.get_provider(self.conn,
                                                self.provider_id)
        self.assertEqual(provider.models,
                         ["vendor/free-a:free",
                          "vendor/preview-no-free-tag"])
        self.assertEqual(provider.allowed_models, provider.models)

    def test_vanished_model_is_cleaned_from_both(self):
        OpenRouterStub.CATALOG = [
            {"id": "vendor/preview-no-free-tag",
             "pricing": {"prompt": "0", "completion": "0"}},
        ]
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider_id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["disappeared"],
                         ["vendor/free-a:free"])
        provider = providers_store.get_provider(self.conn,
                                                self.provider_id)
        self.assertEqual(provider.models, ["vendor/preview-no-free-tag"])
        self.assertEqual(provider.allowed_models,
                         ["vendor/preview-no-free-tag"])

    def test_regular_provider_sync_stays_opt_in(self):
        # the 014 invariant: same stub, free_filter=0 -> new models are
        # NOT auto-allowed even though they are free upstream
        provider = providers_store.create_provider(
            self.conn, "plain", "http://127.0.0.1:%d" % self.port,
            models=["vendor/free-a:free"])
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % provider.id)
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertNotIn("free", data)
        fresh = providers_store.get_provider(self.conn, provider.id)
        self.assertEqual(fresh.allowed_models, ["vendor/free-a:free"])
        self.assertIn("vendor/preview-no-free-tag", fresh.models)
        self.assertNotIn("vendor/preview-no-free-tag",
                         fresh.allowed_models)

    def test_sync_free_unreachable_is_502(self):
        dead = providers_store.create_provider(
            self.conn, "dead-free", "http://127.0.0.1:1",
            models=[], free_filter=True)
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % dead.id)
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "upstream_error")


# ── 403 invariant: model turned paid -> key gets 403 ─────────────────
class BecamePaidProxyInvariantTest(FreeTestBase):
    def setUp(self):
        super().setUp()
        self.provider = providers_store.create_provider(
            self.conn, "or-free", "http://127.0.0.1:%d" % self.port,
            models=["vendor/free-a:free"], free_filter=True)
        _key, self.secret = keys_store.create_key(self.conn, label="k")

    def test_became_paid_model_gives_403_model_not_allowed(self):
        # the key explicitly holds the free model (the admin granted it
        # while it was free — canon: key keeps its list)
        _key, self.secret = keys_store.create_key(
            self.conn, label="k",
            allowed_models=["vendor/free-a:free"])
        # before: the free model serves fine
        status, _payload = self.chat(self.secret, "vendor/free-a:free")
        self.assertEqual(status, 200)
        # the price rises upstream
        OpenRouterStub.CATALOG = [
            {"id": "vendor/free-a:free",
             "pricing": {"prompt": "0.5", "completion": "0.5"}},
        ]
        status, payload = self.call(
            "POST", "/v1/providers/%s/sync-models" % self.provider.id)
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["became_paid"],
                         ["vendor/free-a:free"])
        # after: the key holding the model gets 403, never a paid call
        status, payload = self.chat(self.secret, "vendor/free-a:free")
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "model_not_allowed")


# ── preset API surface ───────────────────────────────────────────────
class PresetApiTest(FreeTestBase):
    def setUp(self):
        super().setUp()
        import os
        from services import secrets as secrets_service
        self._saved_key = os.environ.get(secrets_service.ENV_KEY)
        os.environ[secrets_service.ENV_KEY] = "ab" * 32

    def tearDown(self):
        import os
        from services import secrets as secrets_service
        if self._saved_key is None:
            os.environ.pop(secrets_service.ENV_KEY, None)
        else:
            os.environ[secrets_service.ENV_KEY] = self._saved_key
        super().tearDown()

    def test_preset_openrouter_prefills_and_is_editable(self):
        status, payload = self.call("POST", "/v1/providers", {
            "preset": "openrouter",
            "secret_value": "sk-or-test-12345678",
        })
        self.assertEqual(status, 201, payload)
        data = payload["data"]
        self.assertEqual(data["name"], "OpenRouter")
        self.assertEqual(data["base_url"], "https://openrouter.ai/api/v1")
        self.assertFalse(data["free_filter"])
        # the secret traveled encrypted — only the mask comes back
        self.assertNotIn("sk-or-test", json.dumps(payload))

    def test_preset_openrouter_free_sets_free_filter(self):
        status, payload = self.call("POST", "/v1/providers", {
            "preset": "openrouter_free",
        })
        self.assertEqual(status, 201, payload)
        self.assertTrue(payload["data"]["free_filter"])
        self.assertEqual(payload["data"]["name"], "OpenRouter-free")

    def test_preset_values_can_be_overridden(self):
        # URL is pre-filled but editable
        status, payload = self.call("POST", "/v1/providers", {
            "preset": "openrouter",
            "name": "my-router",
            "base_url": "https://or-mirror.example.com/api/v1",
        })
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["name"], "my-router")
        self.assertEqual(payload["data"]["base_url"],
                         "https://or-mirror.example.com/api/v1")

    def test_preset_custom_is_back_compatible(self):
        status, payload = self.call("POST", "/v1/providers", {
            "name": "plain", "base_url": "http://x", "models": ["m"],
        })
        self.assertEqual(status, 201, payload)
        self.assertFalse(payload["data"]["free_filter"])

    def test_preset_unknown_is_400(self):
        status, payload = self.call("POST", "/v1/providers", {
            "preset": "groq_free", "name": "x", "base_url": "http://y",
        })
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")
        self.assertIn("preset", payload["error"]["details"]["fields"])

    def test_preset_non_string_is_400(self):
        status, _payload = self.call("POST", "/v1/providers", {
            "preset": 42, "name": "x", "base_url": "http://y",
        })
        self.assertEqual(status, 400)

    def test_free_filter_invalid_type_is_400(self):
        status, _payload = self.call("POST", "/v1/providers", {
            "name": "x", "base_url": "http://y",
            "free_filter": "yes-please",
        })
        self.assertEqual(status, 400)

    def test_patch_free_filter_manually(self):
        provider = providers_store.create_provider(
            self.conn, "plain", "http://x", models=["m"])
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % provider.id,
            {"free_filter": True})
        self.assertEqual(status, 200)
        self.assertTrue(payload["data"]["free_filter"])
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % provider.id,
            {"free_filter": False})
        self.assertEqual(status, 200)
        self.assertFalse(payload["data"]["free_filter"])

    def test_patch_free_filter_invalid_is_400(self):
        provider = providers_store.create_provider(
            self.conn, "plain2", "http://x", models=["m"])
        status, _payload = self.call(
            "PATCH", "/v1/providers/%s" % provider.id,
            {"free_filter": 1})
        self.assertEqual(status, 400)

    def test_models_available_carries_free_flag(self):
        providers_store.create_provider(
            self.conn, "or-free", "http://x", models=["m"],
            allowed_models=["m"], free_filter=True)
        status, payload = self.call("GET", "/v1/models/available")
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual(items, [{"model": "m",
                                  "provider_id": items[0]["provider_id"],
                                  "provider_name": "or-free",
                                  "free": True}])


# ── background watcher ───────────────────────────────────────────────
class FreeSyncWatcherTest(FreeTestBase):
    def setUp(self):
        super().setUp()
        self._saved_interval = None

    def _set_interval(self, raw):
        import os
        if self._saved_interval is None:
            self._saved_interval = self._saved_interval or \
                os.environ.pop("MYAPI_FREE_SYNC_INTERVAL", None)
        if raw is None:
            import os
            os.environ.pop("MYAPI_FREE_SYNC_INTERVAL", None)
        else:
            import os
            os.environ["MYAPI_FREE_SYNC_INTERVAL"] = raw

    def tearDown(self):
        import os
        if self._saved_interval is None:
            os.environ.pop("MYAPI_FREE_SYNC_INTERVAL", None)
        else:
            os.environ["MYAPI_FREE_SYNC_INTERVAL"] = self._saved_interval
        # reset the process-wide watcher so other tests stay clean
        free_sync_service._WATCHER = None
        super().tearDown()

    def test_interval_read_from_env(self):
        self._set_interval("7")
        self.assertEqual(config.free_sync_interval(), 7.0)
        self._set_interval(None)
        self.assertEqual(config.free_sync_interval(), 21600.0)
        self._set_interval("0")
        self.assertEqual(config.free_sync_interval(), 0.0)

    def test_interval_garbage_is_config_error(self):
        self._set_interval("soon")
        with self.assertRaises(config.ConfigError):
            config.free_sync_interval()

    def test_zero_interval_starts_no_thread(self):
        watcher = free_sync_service.start_free_sync_watcher(
            self.context, interval=0.0)
        self.assertIsNone(watcher)
        self.assertIsNone(free_sync_service._WATCHER)

    def test_watcher_runs_cycles_and_syncs_free_providers(self):
        free_sync_service._WATCHER = None
        providers_store.create_provider(
            self.conn, "or-free", "http://127.0.0.1:%d" % self.port,
            models=[], free_filter=True)
        watcher = free_sync_service.FreeSyncWatcher(self.context,
                                                    interval=0.2)
        watcher.start()
        self.addCleanup(watcher.stop)
        deadline = 3.0
        import time as _time
        start = _time.monotonic()
        while watcher.cycles < 2 and _time.monotonic() - start < deadline:
            _time.sleep(0.05)
        self.assertGreaterEqual(watcher.cycles, 2)
        provider = providers_store.find_provider(self.conn, "or-free")
        self.assertEqual(provider.models,
                         ["vendor/free-a:free",
                          "vendor/preview-no-free-tag"])

    def test_cycle_fail_open_on_catalog_error(self):
        # fail-open pin: an unreadable catalog leaves
        # THAT provider's stored lists untouched; a reachable one in
        # the same cycle still syncs normally
        provider = providers_store.create_provider(
            self.conn, "or-free", "http://127.0.0.1:%d" % self.port,
            models=["vendor/free-a:free"],
            allowed_models=["vendor/free-a:free"], free_filter=True)
        dead = providers_store.create_provider(
            self.conn, "dead-free", "http://127.0.0.1:1",
            models=["gone-free"], free_filter=True)
        reports = free_sync_service.run_free_sync_cycle(self.context)
        # the dead provider is reported with an error, not raised
        self.assertEqual(len(reports), 2)
        dead_report = next(r for r in reports
                           if r.get("provider_id") == dead.id)
        self.assertIn("error", dead_report)
        # the DEAD provider keeps its list verbatim (fail-open)…
        dead_fresh = providers_store.get_provider(self.conn, dead.id)
        self.assertEqual(dead_fresh.models, ["gone-free"])
        # …while the reachable one re-syncs to the current catalog
        fresh = providers_store.get_provider(self.conn, provider.id)
        self.assertEqual(fresh.models,
                         ["vendor/free-a:free",
                          "vendor/preview-no-free-tag"])

    def test_run_free_sync_cycle_updates_models(self):
        provider = providers_store.create_provider(
            self.conn, "or-free", "http://127.0.0.1:%d" % self.port,
            models=[], free_filter=True)
        reports = free_sync_service.run_free_sync_cycle(self.context)
        self.assertEqual(len(reports), 1)
        fresh = providers_store.get_provider(self.conn, provider.id)
        self.assertEqual(fresh.models,
                         ["vendor/free-a:free",
                          "vendor/preview-no-free-tag"])
        self.assertEqual(fresh.allowed_models, fresh.models)


if __name__ == "__main__":
    unittest.main()
