"""LOCAL presets (ollama / lmstudio / vllm) — the pins.

Pins per acceptance: the three base_urls through the create
path (the API pre-fill contract), the catalog order (the LOCAL trio
right after Custom, 14 → 17 kinds), the presence of the static logo
files (sanitizer-checked), and the wide-wordmark set (the
data-wide marks are exactly the files wider than 2:1 — measured from
the files themselves, not hand-copied).
"""

import json
import os
import re
import struct
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
from api import router
from api.http import Request
from api.handlers.providers import PRESETS, PRESET_ORDER

STATIC_PRESETS = config.PROJECT_ROOT / "static" / "avatars" / "presets"

LOCAL_PRESETS = ("ollama", "lmstudio", "vllm")
PINNED_BASE_URLS = {
    "ollama": "http://127.0.0.1:11434",
    "lmstudio": "http://127.0.0.1:1234",
    "vllm": "http://127.0.0.1:8000",
}


class LocalPresetsCatalogTest(unittest.TestCase):
    """The catalog grew 14 → 17 with the LOCAL trio."""

    def test_order_local_right_after_custom(self):
        self.assertEqual(PRESET_ORDER[:4],
                         ("custom", "ollama", "lmstudio", "vllm"))
        self.assertEqual(len(PRESET_ORDER), 17)
        # every ordered id exists in the dict and vice versa
        self.assertEqual(set(PRESET_ORDER), set(PRESETS))

    def test_local_preset_rows_are_pinned(self):
        for preset_id, base_url in PINNED_BASE_URLS.items():
            row = PRESETS[preset_id]
            self.assertEqual(row["base_url"], base_url, preset_id)
            self.assertFalse(row["free_filter"], preset_id)
            self.assertTrue(row["name"].endswith("(local)"), preset_id)
            self.assertTrue(row["avatar"], preset_id)

    def test_local_logo_files_exist_and_pass_sanitizer(self):
        from services import svg_sanitize
        for preset_id in LOCAL_PRESETS:
            path = STATIC_PRESETS / ("%s.svg" % preset_id)
            self.assertTrue(path.is_file(), preset_id)
            raw = path.read_bytes()
            self.assertIsNotNone(svg_sanitize.sanitize_svg(raw), preset_id)
            self.assertNotIn(b"<script", raw.lower(), preset_id)
            self.assertNotIn(b"<image", raw.lower(), preset_id)
            self.assertLess(len(raw), 100 * 1024, preset_id)


class WideMarkRatioTest(unittest.TestCase):
    """The data-wide set == brands wider than 2:1.

    The ratios are measured from the shipped files (viewBox for svg,
    PNG header for raster) — a hand-kept list would rot; the test
    fails the moment a logo file changes shape."""

    WIDE = {"groq", "fireworks", "cerebras", "sambanova"}

    @staticmethod
    def _ratio(path):
        if path.suffix == ".png":
            with open(path, "rb") as fh:
                fh.read(16)
                width, height = struct.unpack(">II", fh.read(8))
            return width / height
        head = path.read_bytes()[:600].decode("utf-8", "replace")
        match = re.search(r'viewBox="([-\d. ]+)"', head)
        x, y, w, h = (float(v) for v in match.group(1).split())
        return w / h

    def test_wide_set_matches_file_ratios(self):
        wide = set()
        for path in STATIC_PRESETS.iterdir():
            if self._ratio(path) > 2.0:
                wide.add(path.stem)
        self.assertEqual(wide, self.WIDE, sorted(wide))

    def test_local_marks_are_not_wide(self):
        for preset_id in LOCAL_PRESETS:
            self.assertLessEqual(
                self._ratio(STATIC_PRESETS / ("%s.svg" % preset_id)),
                2.0, preset_id)


class LocalPresetsCreatePathTest(unittest.TestCase):
    """The API contract (same canon as AvatarTestBase): fresh
    db + router.handle; preset=<local> pre-fills the pinned base_url
    and stamps the logo; explicit body values still win."""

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
                os.environ[self._saved_dir] = self._saved_dir
        self.addCleanup(_restore)

    def call(self, method, path, body=None):
        request = Request(method=method, path=path, query={},
                          raw_body=json.dumps(body) if body is not None
                          else "")
        return router.handle(request, self.context)

    def test_create_with_local_preset_pins_base_url(self):
        for preset_id, base_url in PINNED_BASE_URLS.items():
            # no explicit name/base_url: the preset pre-fills BOTH
            # (the name "… (local)" and the pinned local port)
            status, payload = self.call(
                "POST", "/v1/providers",
                {"preset": preset_id, "models": []})
            self.assertEqual(status, 201, preset_id)
            self.assertEqual(payload["data"]["base_url"], base_url,
                             preset_id)
            self.assertEqual(payload["data"]["name"],
                             PRESETS[preset_id]["name"], preset_id)
            self.assertFalse(payload["data"]["free_filter"], preset_id)
            # canon: the logo is stamped at creation
            self.assertTrue(payload["data"]["avatar"], preset_id)
            self.assertTrue(payload["data"]["avatar"].startswith(
                "/avatars/providers/"), preset_id)
            # cleanup for the next iteration (unique names per run)
            self.call("POST", "/v1/providers/%s/archive"
                      % payload["data"]["id"])
            self.call("DELETE", "/v1/providers/%s"
                      % payload["data"]["id"])

    def test_create_local_preset_explicit_base_url_wins(self):
        # the owner's docker canon: point ollama at host.docker.internal
        status, payload = self.call(
            "POST", "/v1/providers",
            {"preset": "ollama", "name": "ollama-docker",
             "base_url": "http://host.docker.internal:11434",
             "models": []})
        self.assertEqual(status, 201)
        self.assertEqual(payload["data"]["base_url"],
                         "http://host.docker.internal:11434")
        self.call("POST", "/v1/providers/%s/archive"
                  % payload["data"]["id"])
        self.call("DELETE", "/v1/providers/%s" % payload["data"]["id"])
