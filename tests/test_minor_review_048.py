"""Independent-review tails: short-secret masking + HEAD semantics.

Three small tails from the independent review, pinned here:
- services.secrets.mask(): a SHORT secret (len <= prefix+suffix)
  reveals NOTHING — the bare ellipsis marker, not a tail of the
  value; long secrets keep `abc…wxyz`; empty stays empty;
- HEAD support (server.do_HEAD): /health answers with the exact GET
  headers (Content-Length = the GET JSON body length), static paths
  (index, /portal/ pages, /avatars/ presets) take the same ETag
  branch as GET (200, or a bodyless 304 on If-None-Match), and every
  OTHER API path gets the canonical 405 JSON envelope — no HTML, no
  body, GET behavior unchanged on every route.

The skip-guards of tests/test_upgrade_bytecode_042.py (missing `ss`
utility, PYTHONDONTWRITEBYTECODE=1) are exercised by running that
file itself in the restricted environments; nothing to pin here.
"""

import http.client
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api.http import ApiError, envelope_error, json_bytes
from api.router import AppContext
from services import secrets as secrets_service


class MaskTest(unittest.TestCase):
    """services.secrets.mask(): short values reveal zero characters."""

    def test_short_secret_is_the_bare_ellipsis(self):
        # len <= MASK_PREFIX + MASK_SUFFIX (7): no symbol of the value
        self.assertEqual(secrets_service.mask("a"), "…")
        self.assertEqual(secrets_service.mask("abc"), "…")
        self.assertEqual(secrets_service.mask("abcdefg"), "…")  # == 7

    def test_long_secret_keeps_head_tail_shape(self):
        self.assertEqual(secrets_service.mask("abcdefgh"), "abc…efgh")
        self.assertEqual(secrets_service.mask("sk-test-016-live-secret"),
                         "sk-…cret")

    def test_empty_stays_empty(self):
        self.assertEqual(secrets_service.mask(""), "")


class _LiveServerMixin(unittest.TestCase):
    """A real MyapiHandler on an ephemeral port (in-process).

    Subclassed as `class X(_LiveServerMixin, unittest.TestCase)`: the
    TestCase base here is only for the type checker (setUp/addCleanup
    exist on the TestCase the mixin is combined with); it adds no
    tests."""

    __test__ = False

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        db_path = Path(self._tmp.name) / "test.db"
        self.conn, _ = db.ensure_db(db_path)
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = AppContext(
            db=self.conn, db_path=str(db_path),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          app_server.MyapiHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.port = self.server.server_address[1]

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_server.MyapiHandler.context = self.previous_context

    def _request(self, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.request(method, path, headers=headers or {})
            response = conn.getresponse()
            return (response.status,
                    {name.lower(): value
                     for name, value in response.getheaders()},
                    response.read())
        finally:
            conn.close()


class HeadHealthTest(_LiveServerMixin, unittest.TestCase):
    """HEAD /health: the exact GET headers, no body."""

    def test_head_health_mirrors_get_headers_without_body(self):
        get_status, get_headers, get_body = self._request("GET", "/health")
        self.assertEqual(get_status, 200)
        self.assertTrue(
            get_headers["content-type"].startswith("application/json"))
        self.assertEqual(get_headers["content-length"], str(len(get_body)))

        status, headers, body = self._request("HEAD", "/health")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")  # bodyless — RFC 9110 §9.3.2
        self.assertTrue(
            headers["content-type"].startswith("application/json"))
        self.assertEqual(headers["content-length"], str(len(get_body)))
        self.assertEqual(headers["cache-control"], "no-store")

    def test_get_health_unchanged_alongside(self):
        status, headers, body = self._request("GET", "/health")
        self.assertEqual(status, 200)
        payload_body = json_bytes(envelope_error(ApiError(
            "unused", code="shape_probe", http_status=200)))
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertNotEqual(len(body), 0)
        self.assertGreater(len(payload_body), 0)  # envelope stays JSON


class HeadStaticTest(_LiveServerMixin, unittest.TestCase):
    """HEAD on static paths: the GET ETag branch, never a body."""

    def test_head_index_is_200_without_body(self):
        get_status, _, get_body = self._request("GET", "/")
        self.assertEqual(get_status, 200)
        status, headers, body = self._request("HEAD", "/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len(get_body)))
        self.assertTrue(headers["etag"])
        self.assertEqual(headers["cache-control"], "no-cache")

    def test_head_index_is_304_on_if_none_match(self):
        _, get_headers, _ = self._request("GET", "/")
        etag = get_headers["etag"]
        status, headers, body = self._request(
            "HEAD", "/", {"If-None-Match": etag})
        self.assertEqual(status, 304)
        self.assertEqual(body, b"")
        self.assertEqual(headers["etag"], etag)

    def test_head_portal_index_is_200_without_body(self):
        get_status, _, get_body = self._request("GET", "/portal/")
        self.assertEqual(get_status, 200)
        status, headers, body = self._request("HEAD", "/portal/")
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len(get_body)))

    def test_head_avatar_preset_is_200_without_body(self):
        # /avatars/ rides the avatar branch, not plain static
        path = "/avatars/presets/ollama.svg"
        get_status, _, get_body = self._request("GET", path)
        self.assertEqual(get_status, 200)
        status, headers, body = self._request("HEAD", path)
        self.assertEqual(status, 200)
        self.assertEqual(body, b"")
        self.assertEqual(headers["content-length"], str(len(get_body)))
        self.assertTrue(headers["content-type"].startswith("image/svg"))


class HeadApiMethodNotAllowedTest(_LiveServerMixin, unittest.TestCase):
    """HEAD on non-health API paths: the canonical 405 JSON envelope."""

    def test_head_v1_models_is_405_json_envelope(self):
        status, headers, body = self._request("HEAD", "/v1/models")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")  # bodyless: no HTML anywhere
        self.assertTrue(
            headers["content-type"].startswith("application/json"))
        self.assertEqual(headers["cache-control"], "no-store")
        expected = json_bytes(envelope_error(ApiError(
            "HEAD is not allowed on API paths",
            code="method_not_allowed", http_status=405)))
        self.assertEqual(headers["content-length"], str(len(expected)))

    def test_head_portal_api_route_is_405_json_envelope(self):
        # /portal/me is API_EXACT: the 405 envelope, not the page
        status, headers, body = self._request("HEAD", "/portal/me")
        self.assertEqual(status, 405)
        self.assertEqual(body, b"")
        self.assertTrue(
            headers["content-type"].startswith("application/json"))

    def test_get_on_the_same_routes_is_untouched(self):
        # both stay on the normal API dispatch (401 = auth guard, as
        # without a Bearer key) — no 405 leaked into the GET routes
        self.assertEqual(self._request("GET", "/v1/models")[0], 401)
        self.assertEqual(self._request("GET", "/portal/me")[0], 401)


class StaticMethodNotAllowedTest(_LiveServerMixin, unittest.TestCase):
    """POST/PATCH/DELETE on static paths: the canonical 405 JSON
    envelope (myapi-050) — no HTML, GET untouched."""

    def _assert_405_json_envelope(self, method):
        status, headers, body = self._request(method, "/")
        self.assertEqual(status, 405)
        self.assertTrue(
            headers["content-type"].startswith("application/json"))
        self.assertEqual(headers["cache-control"], "no-store")
        self.assertNotIn(b"<", body)  # no HTML anywhere in the body
        expected = json_bytes(envelope_error(ApiError(
            "%s is not allowed on static paths" % method,
            code="method_not_allowed", http_status=405)))
        self.assertEqual(body, expected)
        self.assertEqual(headers["content-length"], str(len(expected)))

    def test_post_on_index_is_405_json_envelope(self):
        self._assert_405_json_envelope("POST")

    def test_patch_on_index_is_405_json_envelope(self):
        self._assert_405_json_envelope("PATCH")

    def test_delete_on_index_is_405_json_envelope(self):
        self._assert_405_json_envelope("DELETE")

    def test_get_on_index_is_untouched(self):
        status, headers, body = self._request("GET", "/")
        self.assertEqual(status, 200)
        self.assertTrue(
            headers["content-type"].startswith("text/html"))
        self.assertEqual(headers["content-length"], str(len(body)))
        self.assertNotEqual(len(body), 0)


if __name__ == "__main__":
    unittest.main()
