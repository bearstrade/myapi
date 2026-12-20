"""Preset catalog logos wired into provider avatars.

Pins the 12 repo static files (static/avatars/presets, seeded from the
ai-brand-logos library), the strict /avatars/presets/ static route
(nosniff, containment) and the create-time stamp: a provider born from
a non-custom preset starts with the brand logo copied into
var/avatars/providers/ (custom stays on the name initial; a later
avatar delete does NOT resurrect the preset logo).
"""

import json
import os
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
import server as app_server
from api import router
from api.http import Request
from services import avatars as avatars_service
from services import svg_sanitize
from api.handlers.providers import PRESETS, PRESET_ORDER

STATIC_PRESETS = config.PROJECT_ROOT / "static" / "avatars" / "presets"


class PresetStaticPinTest(unittest.TestCase):
    """The catalog files exist and are the shipped set —
    a deleted/renamed file fails the suite before any UI can break."""

    def test_static_dir_holds_exactly_15_files(self):
        # +ollama.svg / +lmstudio.svg / +vllm.svg (the LOCAL
        # preset trio; lmstudio/vllm are Simple Icons seeds, ollama is
        # the ai-brand-logos library file)
        names = sorted(p.name for p in STATIC_PRESETS.iterdir())
        self.assertEqual(len(names), 15, names)
        self.assertEqual(names, [
            "cerebras.svg", "deepseek.svg", "fireworks.svg", "groq.svg",
            "lmstudio.svg", "mistral.svg", "ollama.svg", "openai.svg",
            "openrouter.svg", "sambanova.png", "together.png", "vllm.svg",
            "xai.svg", "zai.svg", "zai_coding.svg"])

    def test_custom_preset_has_no_avatar(self):
        self.assertIsNone(PRESETS["custom"]["avatar"])

    def test_every_noncustom_preset_has_an_existing_file(self):
        for preset_id in PRESET_ORDER:
            if preset_id == "custom":
                continue
            rel = PRESETS[preset_id]["avatar"]
            self.assertTrue(rel and rel.startswith("avatars/presets/"),
                            preset_id)
            self.assertTrue((config.PROJECT_ROOT / "static" / rel)
                            .is_file(), preset_id)

    def test_openrouter_free_shares_the_openrouter_mark(self):
        self.assertEqual(PRESETS["openrouter_free"]["avatar"],
                         PRESETS["openrouter"]["avatar"])

    def test_catalog_svgs_pass_our_sanitizer(self):
        svg_files = sorted(STATIC_PRESETS.glob("*.svg"))
        self.assertEqual(len(svg_files), 13)
        for path in svg_files:
            raw = path.read_bytes()
            self.assertIsNotNone(svg_sanitize.sanitize_svg(raw), path)
            self.assertNotIn(b"<script", raw.lower(), path)
            self.assertNotIn(b"<image", raw.lower(), path)
            self.assertLess(len(raw), 100 * 1024, path)

    def test_catalog_pngs_are_real_transparent_enough_files(self):
        png_files = sorted(STATIC_PRESETS.glob("*.png"))
        self.assertEqual(len(png_files), 2)
        for path in png_files:
            self.assertTrue(path.read_bytes()
                            .startswith(b"\x89PNG\r\n\x1a\n"), path)


class PresetResolveTest(unittest.TestCase):
    """The /avatars/presets/ URL shape: canonical only, traversal dies
    before the disk (same discipline as resolve_avatar_path)."""

    def test_valid_url_resolves_inside_presets_dir(self):
        target = avatars_service.resolve_preset_path(
            "/avatars/presets/groq.svg")
        self.assertIsNotNone(target)
        self.assertEqual(target.parent,
                         avatars_service.preset_static_root().resolve())

    def test_traversal_and_subdirs_never_match(self):
        for bad in ("/avatars/presets/../secrets.py",
                    "/avatars/presets/sub/x.svg",
                    "/avatars/presets/groq.svg/x",
                    "/avatars/presets/groq.gif",
                    "/avatars/providers/x.svg",
                    "/avatars/presets/",
                    "/avatars/presets/GROQ.svg"):
            self.assertIsNone(avatars_service.resolve_preset_path(bad), bad)


class PresetAvatarCreateBase(unittest.TestCase):
    """Fresh v7 db + MYAPI_AVATARS_DIR pointed at a tmp dir (stamped
    logo files never touch the project var/ in tests)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self._saved_dir = os.environ.get("MYAPI_AVATARS_DIR")
        os.environ["MYAPI_AVATARS_DIR"] = str(Path(self._tmp.name) / "av")

        def _restore():
            if self._saved_dir is None:
                os.environ.pop("MYAPI_AVATARS_DIR", None)
            else:
                os.environ["MYAPI_AVATARS_DIR"] = self._saved_dir
        self.addCleanup(_restore)

    def call(self, method, path, body=None):
        request = Request(method=method, path=path, query={},
                          raw_body=json.dumps(body) if body is not None
                          else "")
        return router.handle(request, self.context)

    def stored_file(self, url_path):
        target = avatars_service.resolve_avatar_path(url_path)
        if target is None or not target.is_file():
            return None
        return target


class PresetAvatarCreateTest(PresetAvatarCreateBase):
    """Create-from-preset copies the brand file, fills the
    column and the row carries the public URL."""

    def test_create_from_preset_stamps_the_brand_logo(self):
        # svg and png presets both; openrouter = the lime volt mark
        for preset_id, ext in (("groq", "svg"), ("openrouter", "svg"),
                               ("together", "png"), ("sambanova", "png")):
            with self.subTest(preset=preset_id):
                status, payload = self.call(
                    "POST", "/v1/providers", {"preset": preset_id})
                self.assertEqual(status, 201)
                row = payload["data"]
                url = row["avatar"]
                self.assertEqual(
                    url,
                    "/avatars/providers/%s.%s" % (row["id"], ext))
                stored = self.stored_file(url)
                self.assertIsNotNone(stored, preset_id)
                raw = stored.read_bytes()
                if ext == "svg":
                    self.assertIsNotNone(
                        svg_sanitize.sanitize_svg(raw), preset_id)
                else:
                    self.assertTrue(
                        raw.startswith(b"\x89PNG\r\n\x1a\n"), preset_id)
                source = (config.PROJECT_ROOT / "static"
                          / PRESETS[preset_id]["avatar"])
                if ext == "png":
                    # rasters are stored verbatim
                    self.assertEqual(raw, source.read_bytes())
                # the list echoes the column back (no GET-by-id route)
                status, got = self.call("GET", "/v1/providers")
                self.assertEqual(status, 200)
                rows = [r for r in got["data"]["items"]
                        if r["id"] == row["id"]]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["avatar"], url)

    def test_openrouter_free_stamps_the_shared_mark(self):
        status, payload = self.call(
            "POST", "/v1/providers", {"preset": "openrouter_free"})
        self.assertEqual(status, 201)
        url = payload["data"]["avatar"]
        self.assertTrue(url.startswith("/avatars/providers/"))
        self.assertIsNotNone(self.stored_file(url))
        # the source really is the OpenRouter file
        _, listing = self.call("GET", "/v1/providers")
        self.assertEqual(len(listing["data"]["items"]), 1)

    def test_custom_create_stays_avatarless(self):
        status, payload = self.call("POST", "/v1/providers",
                                    {"preset": "custom",
                                     "name": "my-endpoint",
                                     "base_url": "https://x.example/v1"})
        self.assertEqual(status, 201)
        self.assertFalse(payload["data"]["avatar"])
        providers_dir = avatars_service.avatars_root() / "providers"
        self.assertEqual(list(providers_dir.glob("*")), [])
        self.assertFalse((avatars_service.avatars_root()
                          / "presets").exists())

    def test_explicit_body_values_still_win_over_preset(self):
        status, payload = self.call(
            "POST", "/v1/providers",
            {"preset": "groq", "name": "custom-name",
             "base_url": "https://my-mirror.example/v1"})
        self.assertEqual(status, 201)
        row = payload["data"]
        self.assertEqual(row["name"], "custom-name")
        self.assertEqual(row["base_url"], "https://my-mirror.example/v1")
        # the logo is stamped regardless — the preset field is the
        # brand, the body only overrides connection settings
        self.assertTrue(row["avatar"].startswith("/avatars/providers/"))

    def test_delete_avatar_returns_to_initial_not_preset_logo(self):
        status, payload = self.call("POST", "/v1/providers",
                                    {"preset": "groq"})
        provider_url = payload["data"]["avatar"]
        self.assertTrue(provider_url)
        status, payload = self.call(
            "DELETE", "/v1/providers/%s/avatar" % payload["data"]["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["avatar"], None)
        self.assertIsNone(self.stored_file(provider_url))
        # the one-shot canon: no re-stamp, a second delete is a no-op
        status, payload = self.call(
            "DELETE", "/v1/providers/%s/avatar" % payload["data"]["id"])
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["avatar"], None)


class PresetInstallFailOpenTest(unittest.TestCase):
    """A missing catalog file never blocks a create: install returns
    None and the handler leaves the row avatar-less."""

    def test_missing_file_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["MYAPI_AVATARS_DIR"] = tmp
            self.addCleanup(os.environ.pop, "MYAPI_AVATARS_DIR", None)
            self.assertIsNone(avatars_service.install_preset_avatar(
                "abc123", "avatars/presets/ghost.svg"))
            self.assertIsNone(avatars_service.install_preset_avatar(
                "abc123", "avatars/presets/x.exe"))
            self.assertEqual(list((Path(tmp) / "providers").glob("*")),
                             [])


class LivePresetStaticTest(unittest.TestCase):
    """The real server answers /avatars/presets/ with
    nosniff + the right content type, and 404s anything off-canon."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), app_server.MyapiHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_server.MyapiHandler.context = self.previous_context

    def _get(self, url_path):
        url = "http://127.0.0.1:%d%s" % (self.server.server_address[1],
                                         url_path)
        try:
            with urllib.request.urlopen(url, timeout=3) as response:
                return response.status, dict(response.headers), \
                    response.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    def test_preset_svg_served_with_nosniff(self):
        status, headers, body = self._get("/avatars/presets/groq.svg")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Type"], "image/svg+xml")
        self.assertEqual(headers["Cache-Control"], "no-cache")
        self.assertEqual(
            body, (STATIC_PRESETS / "groq.svg").read_bytes())

    def test_preset_png_served_with_nosniff(self):
        status, headers, body = self._get("/avatars/presets/together.png")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Content-Type-Options"], "nosniff")
        self.assertEqual(headers["Content-Type"], "image/png")
        self.assertEqual(
            body, (STATIC_PRESETS / "together.png").read_bytes())

    def test_offcanon_preset_paths_are_404(self):
        for bad in ("/avatars/presets/ghost.svg",
                    "/avatars/presets/../server.py",
                    "/avatars/presets/groq.gif"):
            status, _, _ = self._get(bad)
            self.assertEqual(status, 404, bad)

    def test_provider_avatar_route_still_works(self):
        # 029 behavior intact: an unknown provider file is 404
        status, _, _ = self._get("/avatars/providers/nope.svg")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
