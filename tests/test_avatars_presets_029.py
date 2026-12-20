"""Provider avatars (upload/sanitize/serve/remove, migration
v7 pin), the model-picker preview endpoint, the 14-preset catalog and
the widened _endpoint /v1..v9 path canon."""

import base64
import json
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
from services import avatars as avatars_service
from services import secrets as secrets_service
from services import upstream
from storage import providers as providers_store

# 32-byte hex vault key so create-with-secret_value works (
# contour; the VALUE below is a fixture, never a real secret)
KEY_HEX = "11" * 32
SECRET_VALUE = "sk-fixture-NEVER-LEAK-4a5b6c"

PNG_1PX = bytes.fromhex(
    "89504e470d0a1a0a0000000d4948445200000001000000010806000000"
    "1f15c4890000000d4944415478da636460f8ff9f000101010018dd8db0"
    "0000000049454e44ae426082")

EVIL_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg"'
    b' xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 4 4">'
    b"<script>alert(1)</script>"
    b'<circle cx="2" cy="2" r="2" fill="red" onload="alert(2)"/>'
    b'<image href="https://evil.example/x.png"/>'
    b'<rect width="1" height="1" style="fill:url(https://evil.example/)"/>'
    b'<a xlink:href="https://evil.example/">x</a>'
    b"</svg>")

CLEAN_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 4 4">'
    b'<defs><linearGradient id="g"><stop offset="0" stop-color="red"/>'
    b"</linearGradient></defs>"
    b'<rect width="4" height="4" fill="url(#g)"/></svg>')


def data_url(mime: str, payload: bytes) -> str:
    return "data:%s;base64,%s" % (mime, base64.b64encode(payload).decode())


class ModelsStub(BaseHTTPRequestHandler):
    """Upstream stub: /…/models answers an OpenAI-form list and records
    the request path + Authorization header for the pins."""

    seen_paths = []
    seen_auth = []

    def do_GET(self):
        ModelsStub.seen_paths.append(self.path)
        ModelsStub.seen_auth.append(self.headers.get("Authorization"))
        if not self.path.endswith("/models"):
            self.send_error(404)
            return
        out = json.dumps({"data": [
            {"id": "stub/one"}, {"id": "stub/two"},
            {"id": "stub/three"}]}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args, **kwargs):
        pass


class AvatarTestBase(unittest.TestCase):
    """Fresh v7 db + a provider + MYAPI_AVATARS_DIR pointed at a tmp
    dir (avatar files never touch the project var/ in tests)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self.provider = providers_store.create_provider(
            self.conn, "prov-fixture", "http://127.0.0.1:9", models=["m"])
        self._saved_dir = os.environ.get("MYAPI_AVATARS_DIR")
        os.environ["MYAPI_AVATARS_DIR"] = str(Path(self._tmp.name) / "av")

        def _restore():
            if self._saved_dir is None:
                os.environ.pop("MYAPI_AVATARS_DIR", None)
            else:
                os.environ[self._saved_dir] = self._saved_dir
        self.addCleanup(_restore)

    def call(self, method, path, body=None):
        request = Request(method=method, path=path, query={},
                          raw_body=json.dumps(body) if body is not None
                          else "")
        return router.handle(request, self.context)

    def stored_file(self, url_path):
        target = avatars_service.resolve_avatar_path(url_path)
        if target is None:
            return None
        return target if target.is_file() else None


class AvatarUploadTest(AvatarTestBase):
    def test_png_data_url_saved_as_file(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", PNG_1PX)})
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        url = payload["data"]["avatar"]
        self.assertEqual(url, "/avatars/providers/%s.png" % self.provider.id)
        stored = self.stored_file(url)
        assert stored is not None
        self.assertEqual(stored.read_bytes(), PNG_1PX)

    def test_list_row_carries_avatar(self):
        _, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", PNG_1PX)})
        url = payload["data"]["avatar"]
        _, listing = self.call("GET", "/v1/providers")
        self.assertEqual(listing["data"]["items"][0]["avatar"], url)

    def test_migration_v7_avatar_column_nullable(self):
        cols = {row["name"] for row in self.conn.execute(
            "PRAGMA table_info(providers)")}
        self.assertIn("avatar", cols)
        # existing provider untouched by the migration: NULL avatar
        self.assertIsNone(self.provider.avatar)

    def test_evil_svg_is_sanitized_before_storage(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/svg+xml", EVIL_SVG)})
        self.assertEqual(status, 200)
        stored = self.stored_file(payload["data"]["avatar"])
        assert stored is not None
        raw = stored.read_bytes()
        # every injection vector is gone …
        self.assertNotIn(b"<script", raw.lower())
        self.assertNotIn(b"onload", raw.lower())
        self.assertNotIn(b"evil.example", raw.lower())
        # … while the harmless shape survives (ET serializes with an
        # ns0: prefix — namespace-correct XML, renders the same)
        self.assertIn(b"circle", raw.lower())
        self.assertTrue(raw.lower().strip().endswith(b"svg>"))

    def test_valid_svg_with_internal_refs_passes(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/svg+xml", CLEAN_SVG)})
        self.assertEqual(status, 200)
        clean_file = self.stored_file(payload["data"]["avatar"])
        assert clean_file is not None
        raw = clean_file.read_bytes()
        self.assertIn(b"linearGradient", raw)
        self.assertIn(b"url(#g)", raw)  # internal fragment ref kept

    def test_broken_svg_is_rejected_wholesale(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/svg+xml", b"<svg><oops")})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "invalid_svg")
        self.assertIsNone(self.provider.avatar)

    def test_non_xml_svg_payload_rejected(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/svg+xml", b"not xml at all")})
        self.assertEqual(status, 400)

    def test_declared_type_mismatch_rejected(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png",
                                  b"\xff\xd8\xff" + b"x" * 32)})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "type_mismatch")

    def test_unsupported_mime_rejected(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/gif", b"GIF89a" + b"0" * 16)})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "unsupported_type")

    def test_size_limit_is_413(self):
        big = PNG_1PX + b"\x00" * (avatars_service.AVATAR_MAX_BYTES
                                   - len(PNG_1PX) + 1)
        self.assertEqual(len(big), avatars_service.AVATAR_MAX_BYTES + 1)
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", big)})
        self.assertEqual(status, 413)
        self.assertEqual(payload["error"]["code"], "too_large")

    def test_missing_data_url_is_400(self):
        status, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id, {})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")

    def test_unknown_provider_is_404(self):
        status, _ = self.call("POST", "/v1/providers/nope/avatar",
                              {"data_url": data_url("image/png", PNG_1PX)})
        self.assertEqual(status, 404)

    def test_reupload_replaces_the_old_file(self):
        _, first = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", PNG_1PX)})
        self.assertIsNotNone(self.stored_file(first["data"]["avatar"]))
        _, second = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/svg+xml", CLEAN_SVG)})
        self.assertIsNone(self.stored_file(first["data"]["avatar"]))
        self.assertIsNotNone(self.stored_file(second["data"]["avatar"]))
        self.assertEqual(second["data"]["avatar"].rsplit(".", 1)[-1],
                         "svg")

    def test_delete_avatar_clears_column_and_file(self):
        _, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", PNG_1PX)})
        url = payload["data"]["avatar"]
        status, removed = self.call(
            "DELETE", "/v1/providers/%s/avatar" % self.provider.id)
        self.assertEqual(status, 200)
        self.assertIsNone(removed["data"]["avatar"])
        self.assertIsNone(self.stored_file(url))
        # idempotent: a second delete on an avatar-less provider is 200
        status, _ = self.call(
            "DELETE", "/v1/providers/%s/avatar" % self.provider.id)
        self.assertEqual(status, 200)

    def test_provider_delete_removes_the_avatar_file(self):
        _, payload = self.call(
            "POST", "/v1/providers/%s/avatar" % self.provider.id,
            {"data_url": data_url("image/png", PNG_1PX)})
        url = payload["data"]["avatar"]
        # delete gate: archived providers only
        self.call("POST", "/v1/providers/%s/archive" % self.provider.id)
        status, _ = self.call("DELETE", "/v1/providers/%s"
                              % self.provider.id)
        self.assertEqual(status, 200)
        self.assertIsNone(self.stored_file(url))


class AvatarPathTest(unittest.TestCase):
    """The static-route resolver: canonical shapes map, everything
    else (traversal, foreign dirs, odd extensions) is None."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._saved = os.environ.get("MYAPI_AVATARS_DIR")
        os.environ["MYAPI_AVATARS_DIR"] = self._tmp.name

        def _restore():
            if self._saved is None:
                os.environ.pop("MYAPI_AVATARS_DIR", None)
            else:
                os.environ[self._saved] = self._saved
        self.addCleanup(_restore)

    def test_canonical_shape_resolves(self):
        target = avatars_service.resolve_avatar_path(
            "/avatars/providers/abc123.png")
        assert target is not None
        self.assertEqual(target.name, "abc123.png")
        self.assertEqual(target.parent.name, "providers")

    def test_traversal_is_rejected(self):
        for bad in (
            "/avatars/providers/../../etc/passwd",
            "/avatars/providers/..%2f..%2fetc",
            "/avatars/other/x.png",
            "/avatars/providers/x.php",
            "/avatars/providers/x.png%00.svg",
            "relative/path.png",
            "/avatars/providers/",
        ):
            self.assertIsNone(
                avatars_service.resolve_avatar_path(bad), bad)


class ModelsPreviewTest(AvatarTestBase):
    """POST /v1/providers/models-preview (picker source)."""

    def setUp(self):
        super().setUp()
        ModelsStub.seen_paths = []
        ModelsStub.seen_auth = []
        server = ThreadingHTTPServer(("127.0.0.1", 0), ModelsStub)
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever,
                         daemon=True).start()
        self.base = "http://127.0.0.1:%d" % server.server_port
        self._saved_key = os.environ.get(secrets_service.ENV_KEY)
        os.environ[secrets_service.ENV_KEY] = KEY_HEX

        def _restore_key():
            if self._saved_key is None:
                os.environ.pop(secrets_service.ENV_KEY, None)
            else:
                os.environ[secrets_service.ENV_KEY] = self._saved_key
        self.addCleanup(_restore_key)

    def test_preview_returns_the_live_list(self):
        status, payload = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": self.base})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["models"],
                         ["stub/one", "stub/two", "stub/three"])
        self.assertEqual(payload["data"]["total"], 3)
        self.assertEqual(ModelsStub.seen_paths[-1], "/v1/models")

    def test_preview_without_base_url_is_400(self):
        status, payload = self.call(
            "POST", "/v1/providers/models-preview", {})
        self.assertEqual(status, 400)
        self.assertIn("base_url", payload["error"]["details"]["fields"])

    def test_preview_unreachable_is_502(self):
        status, payload = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": "http://127.0.0.1:9"})
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "upstream_error")

    def test_preview_secret_value_used_as_bearer(self):
        self.call("POST", "/v1/providers/models-preview",
                  {"base_url": self.base, "secret_value": SECRET_VALUE})
        self.assertEqual(ModelsStub.seen_auth[-1],
                         "Bearer " + SECRET_VALUE)
        # nothing echoes the secret back
        status, payload = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": self.base, "secret_value": SECRET_VALUE})
        self.assertNotIn(SECRET_VALUE, json.dumps(payload))

    def test_preview_provider_id_resolves_stored_secret(self):
        # store a secret on the provider, then probe with provider_id
        # and NO secret_value — the stored ciphertext must resolve
        status, _ = self.call(
            "PATCH", "/v1/providers/%s" % self.provider.id,
            {"secret_value": SECRET_VALUE})
        self.assertEqual(status, 200)
        status, payload = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": self.base, "provider_id": self.provider.id})
        self.assertEqual(status, 200)
        self.assertEqual(ModelsStub.seen_auth[-1],
                         "Bearer " + SECRET_VALUE)

    def test_preview_unknown_provider_id_is_404(self):
        status, _ = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": self.base, "provider_id": "ghost"})
        self.assertEqual(status, 404)

    def test_preview_versioned_base_skips_extra_v1(self):
        # the z.ai coding shape .../v4: _endpoint must NOT add /v1
        status, _ = self.call(
            "POST", "/v1/providers/models-preview",
            {"base_url": self.base + "/api/coding/paas/v4"})
        self.assertEqual(status, 200)
        self.assertEqual(ModelsStub.seen_paths[-1],
                         "/api/coding/paas/v4/models")


class PresetCatalogTest(AvatarTestBase):
    """The 17-preset catalog: ids, order,
    pinned base_urls through the create path.: the LOCAL trio
    (ollama / lmstudio / vllm) sits right after Custom."""

    def test_preset_order_custom_first(self):
        from api.handlers import providers as handlers
        self.assertEqual(handlers.PRESET_ORDER[0], "custom")
        self.assertEqual(len(handlers.PRESET_ORDER), 17)
        self.assertEqual(
            list(handlers.PRESET_ORDER),
            ["custom", "ollama", "lmstudio", "vllm",
             "openrouter", "openrouter_free", "openai",
             "zai", "zai_coding", "groq", "deepseek", "mistral",
             "together", "xai", "fireworks", "cerebras", "sambanova"])
        # every ordered id exists in the dict and vice versa
        self.assertEqual(set(handlers.PRESET_ORDER),
                         set(handlers.PRESETS))

    def test_create_with_zai_coding_preset_pins_v4_base(self):
        status, payload = self.call(
            "POST", "/v1/providers",
            {"preset": "zai_coding", "name": "zaic",
             "models": ["glm-4.6"]})
        self.assertEqual(status, 201)
        self.assertEqual(payload["data"]["base_url"],
                         "https://api.z.ai/api/coding/paas/v4")

    def test_create_with_each_catalog_preset_prefills_base(self):
        pinned = {
            "ollama": "http://127.0.0.1:11434",
            "lmstudio": "http://127.0.0.1:1234",
            "vllm": "http://127.0.0.1:8000",
            "openrouter": "https://openrouter.ai/api/v1",
            "openrouter_free": "https://openrouter.ai/api/v1",
            "openai": "https://api.openai.com/v1",
            "zai": "https://api.z.ai/api/v1",
            "zai_coding": "https://api.z.ai/api/coding/paas/v4",
            "groq": "https://api.groq.com/openai/v1",
            "deepseek": "https://api.deepseek.com/v1",
            "mistral": "https://api.mistral.ai/v1",
            "together": "https://api.together.ai/v1",
            "xai": "https://api.x.ai/v1",
            "fireworks": "https://api.fireworks.ai/inference/v1",
            "cerebras": "https://api.cerebras.ai/v1",
            "sambanova": "https://api.sambanova.ai/v1",
        }
        for preset, base_url in pinned.items():
            status, payload = self.call(
                "POST", "/v1/providers",
                {"preset": preset, "name": "n-%s" % preset,
                 "models": []})
            self.assertEqual(status, 201, preset)
            self.assertEqual(payload["data"]["base_url"], base_url,
                             preset)
            self.call("POST", "/v1/providers/%s/archive"
                      % payload["data"]["id"])
            self.call("DELETE", "/v1/providers/%s"
                      % payload["data"]["id"])

    def test_create_custom_preset_leaves_fields_empty(self):
        status, payload = self.call(
            "POST", "/v1/providers",
            {"preset": "custom", "name": "plain",
             "base_url": "http://127.0.0.1:11434", "models": []})
        self.assertEqual(status, 201)
        self.assertEqual(payload["data"]["base_url"],
                         "http://127.0.0.1:11434")

    def test_unknown_preset_is_400(self):
        status, payload = self.call(
            "POST", "/v1/providers",
            {"preset": "utopia", "name": "x",
             "base_url": "http://127.0.0.1:9", "models": []})
        self.assertEqual(status, 400)
        self.assertIn("preset", payload["error"]["details"]["fields"])


class EndpointVersionMatrix(unittest.TestCase):
    """_endpoint /vN canon: single-digit versioned bases
    take the tail directly; everything else still gets /v1."""

    def test_matrix(self):
        cases = [
            ("", "/models", "/v1/models"),
            ("/api", "/models", "/api/v1/models"),
            ("/v1", "/chat/completions", "/v1/chat/completions"),
            ("/api/v1", "/models", "/api/v1/models"),
            # the z.ai shapes (live-checked)
            ("/api/paas", "/models", "/api/paas/v1/models"),
            ("/api/coding/paas/v4", "/chat/completions",
             "/api/coding/paas/v4/chat/completions"),
            ("/api/coding/paas/v4", "/models",
             "/api/coding/paas/v4/models"),
            # every single digit is versioned
            ("/v2", "/models", "/v2/models"),
            ("/v9", "/models", "/v9/models"),
            ("/base/v3/v5", "/models", "/base/v3/v5/models"),
            # multi-digit is NOT the canon: still gets /v1
            ("/v10", "/models", "/v10/v1/models"),
            ("/x/live", "/models", "/x/live/v1/models"),
        ]
        for prefix, tail, expected in cases:
            self.assertEqual(upstream._endpoint(prefix, tail), expected,
                             (prefix, tail))


if __name__ == "__main__":
    unittest.main()
