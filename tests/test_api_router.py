"""Router — health shape, full route map
(no 501 stubs remain), 404 envelope, static UI shell. Key/proxy/usage
routes live in their own test files."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config
import db
from api import router
from api.http import Request

# the complete route map — every entry is live
EXPECTED_ROUTES = {
    ("GET", "/health"),
    ("POST", "/v1/keys"),
    ("GET", "/v1/keys"),
    ("GET", "/v1/keys/{id}"),
    ("POST", "/v1/keys/{id}/revoke"),
    ("POST", "/v1/keys/{id}/archive"),
    ("POST", "/v1/keys/{id}/freeze"),
    ("POST", "/v1/keys/{id}/unfreeze"),
    ("DELETE", "/v1/keys/{id}"),
    ("POST", "/v1/chat/completions"),
    ("GET", "/v1/models"),  #: OpenAI-compatible listing (Bearer)
    ("GET", "/v1/providers"),
    ("POST", "/v1/providers"),
    # model-picker live listing + avatar upload/remove
    ("POST", "/v1/providers/models-preview"),
    ("POST", "/v1/providers/{id}/avatar"),
    ("DELETE", "/v1/providers/{id}/avatar"),
    ("PATCH", "/v1/providers/{id}"),
    ("POST", "/v1/providers/{id}/test"),  #: availability probe
    ("POST", "/v1/providers/{id}/sync-models"),  #: model sync
    ("POST", "/v1/providers/{id}/archive"),  #: archive provider
    ("POST", "/v1/providers/{id}/restore"),  #: restore provider
    ("DELETE", "/v1/providers/{id}"),  #: delete archived only
    ("GET", "/v1/models/available"),  #: allowed-models summary
    ("GET", "/v1/usage"),
    ("GET", "/v1/usage/export"),  # export route
    ("GET", "/v1/stats/summary"),
    ("GET", "/v1/i18n"),          #: i18n flag contour
    ("PATCH", "/v1/settings/{key}"),
    ("POST", "/v1/users"),
    ("GET", "/v1/users"),
    ("PATCH", "/v1/users/{id}"),  #: display-name edit
    ("POST", "/v1/users/{id}/password"),
    ("POST", "/v1/users/{id}/disable"),
    ("POST", "/v1/users/{id}/enable"),
    ("POST", "/v1/users/{id}/delete"),
    ("POST", "/portal/login"),
    ("POST", "/portal/logout"),
    ("GET", "/portal/me"),
    ("GET", "/portal/keys"),
    ("GET", "/portal/usage"),
    # (parallel wave): portal summary/export/playground
    ("GET", "/portal/summary"),
    ("GET", "/portal/usage/export"),
    ("POST", "/portal/playground"),
    # (parallel wave): operations — version/upgrade/restart
    ("GET", "/v1/ops/version"),
    ("POST", "/v1/ops/upgrade"),
    ("GET", "/v1/ops/upgrade/status"),
    ("POST", "/v1/ops/restart"),
}


def make_request(method, path):
    return Request(method=method, path=path)


class RouterTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)

    def test_health_exact_shape(self):
        status, payload = router.handle(
            make_request("GET", "/health"), self.context)
        self.assertEqual(status, 200)
        self.assertEqual(payload, {"status": "ok",
                                   "version": config.VERSION, "db": "ok"})

    def test_full_route_map_no_stubs(self):
        registered = {(method, pattern)
                      for method, pattern, _regex, _names, _handler
                      in router.ROUTES}
        self.assertEqual(registered, EXPECTED_ROUTES)

    def test_unknown_route_is_404_envelope(self):
        status, payload = router.handle(
            make_request("GET", "/v1/nope"), self.context)
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "not_found")
        self.assertEqual(payload["error"]["details"]["route"], "GET /v1/nope")

    def test_unmatched_method_is_404(self):
        status, payload = router.handle(
            make_request("DELETE", "/v1/keys"), self.context)
        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "not_found")

    def test_key_routes_are_registered(self):
        # dispatch reaches the keys handlers: empty list is a valid 200
        status, payload = router.handle(
            make_request("GET", "/v1/keys"), self.context)
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["items"], [])

    def test_static_ui_shell_content(self):
        # the UI shell after: all six sections are live
        # containers (Users joins too), no "soon" badges remain;
        # real serving is proven live by the browser checklist
        text = (config.PROJECT_ROOT / "static" / "index.html").read_text(
            encoding="utf-8")
        for marker in ("page-keys", "page-providers", "page-dashboard",
                       "page-usage", "page-users", "page-settings",
                       "health-dot", "btn-issue-key", "dash-content",
                       "usage-content", "users-content", "settings-content"):
            self.assertIn(marker, text)
        self.assertEqual(text.count('class="nav-item"'), 6)
        self.assertNotIn("nav-badge", text)
        self.assertNotIn("coming soon", text)
        for script in ("js/ui.js", "js/chart.js", "js/pages/dashboard.js",
                       "js/pages/keys.js", "js/pages/users.js",
                       "js/pages/providers.js",
                       "js/pages/usage.js", "js/pages/settings.js",
                       "js/app.js"):
            self.assertIn(script, text)


if __name__ == "__main__":
    unittest.main()
