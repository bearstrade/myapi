""" regression: the combat user portal is STATIC at /portal/*
(static/portal/), while the five /portal API routes stay
API. The handler classifies /portal/{login,logout,me,keys,usage} as
exact API paths and everything else under /portal/ as static files —
this test keeps both halves honest over a live HTTP server."""

import json
import sys
import tempfile
import threading
import unittest
import urllib.error
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api.router import AppContext

STATIC_PORTAL = Path(__file__).resolve().parent.parent / "static" / "portal"


class ServerPortalStaticTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), app_server.MyapiHandler)
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.addCleanup(self._stop_server)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
        app_server.MyapiHandler.context = self.previous_context

    def _get(self, path):
        try:
            with urlopen(self.base + path, timeout=3) as response:
                return response.status, response.headers, response.read()
        except urllib.error.HTTPError as err:  # 4xx/5xx answers too
            return err.code, err.headers, err.read()

    def test_portal_login_page_is_static(self):
        status, headers, body = self._get("/portal/login.html")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("text/html"))
        text = body.decode("utf-8")
        self.assertIn("Sign in", text)
        self.assertTrue((STATIC_PORTAL / "login.html").exists())

    def test_portal_index_is_served_at_directory_root(self):
        status, headers, body = self._get("/portal/")
        self.assertEqual(status, 200)
        text = body.decode("utf-8")
        self.assertIn("user portal", text)

    def test_portal_api_routes_stay_api(self):
        # no session cookie -> the JSON envelope 401, not an HTML page
        status, headers, body = self._get("/portal/me")
        self.assertEqual(status, 401)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["error"]["code"], "unauthorized")

    def test_portal_login_route_still_dispatches(self):
        request = Request(
            self.base + "/portal/login",
            data=json.dumps({"username": "nobody", "password": "wrong-pw"}
                            ).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(request, timeout=5) as response:
                status = response.status
                body = response.read()
        except Exception as err:
            status = getattr(err, "code", None)
            body = err.read() if hasattr(err, "read") else b""
        self.assertEqual(status, 401)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload["error"]["code"], "invalid_credentials")

    def test_v1_prefix_unaffected(self):
        status, headers, body = self._get("/v1/keys")
        self.assertEqual(status, 200)
        self.assertTrue(headers["Content-Type"].startswith("application/json"))


if __name__ == "__main__":
    unittest.main()
