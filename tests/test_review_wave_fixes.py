"""Regression tests for the code-review fixes.

- A non-ASCII session cookie must collapse to a uniform 401,
  never a 500 (UnicodeEncodeError inside sessions.verify used to
  escape before the try/except).
- limit_in/limit_out above MAX_LIMIT (10**15) are a 400
  validation_error (a giant int used to reach SQLite INSERT and blow
  up as OverflowError -> 500).
- POST/PATCH /v1/providers dedupe models/allowed_models
  keeping order (the sync path canon, storage/providers.sync_models).
- CSV export prefixes cells starting with =,+,-,@ with an
  apostrophe so Excel does not execute them as formulas (JSON is
  untouched).
"""

import json
import socket
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api import router
from api.http import Request
from services import sessions
from storage import keys as keys_store
from storage import providers as providers_store
from storage.usage import record_fact
from models import UsageFact

SECRET = "unit-test-secret-015"
PASSWORD = "correct-horse-8"


class ContextBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False,
            session_secret="unit-test-session-secret")

    def call(self, method, path, body=None, headers=None, query=None):
        raw = json.dumps(body) if body is not None else ""
        request = Request(method=method, path=path, raw_body=raw,
                          query=query or {},
                          headers={k.lower(): v
                                   for k, v in (headers or {}).items()})
        return router.handle(request, self.context)


# ── non-ASCII cookie → 401, not 500 ─────────────────────────---------

class NonAsciiSessionTest(ContextBase):
    """Unit + router level: any garbage token — including non-ASCII —
    collapses to None / a uniform 401 with no traceback."""

    def _user(self, username="alice"):
        status, payload = self.call("POST", "/v1/users", {
            "username": username, "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        return payload["data"]["id"]

    def test_verify_non_ascii_token_is_none(self):
        # RED on the old code: body.encode("ascii") raised
        # UnicodeEncodeError outside the try/except
        for token in ("мусор.абс", "не-ascii.подпись", "abc.подпись",
                      "mixed-тело.deadbeef"):
            with self.subTest(token=token):
                self.assertIsNone(sessions.verify(token, SECRET))

    def test_router_non_ascii_cookie_is_401_not_500(self):
        self._user()
        status, payload = self.call("GET", "/portal/me", headers={
            "Cookie": "myapi_session=мусор.абс"})
        self.assertEqual(status, 401)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["code"], "unauthorized")


class NonAsciiCookieHttpTest(unittest.TestCase):
    """HTTP level through the real socket server: raw UTF-8 bytes in
    the Cookie header answer 401 once, with no 500 in between."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False,
            session_secret="unit-test-session-secret")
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

    def test_raw_socket_non_ascii_cookie_single_401(self):
        cookie = "myapi_session=мусор.абс".encode("utf-8")
        request = (
            b"GET /portal/me HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"Cookie: " + cookie + b"\r\n"
            b"Connection: close\r\n"
            b"\r\n"
        )
        response = bytearray()
        with socket.create_connection(self.server.server_address,
                                      timeout=3) as client:
            client.settimeout(3)
            client.sendall(request)
            while True:
                chunk = client.recv(4096)
                if not chunk:
                    break
                response.extend(chunk)
        raw = bytes(response)
        self.assertTrue(raw.startswith(b"HTTP/1.1 401 "), raw)
        self.assertEqual(raw.count(b"HTTP/1.1 "), 1, raw)
        self.assertIn(b'"unauthorized"', raw)


# ── integer limit ceiling → 400, not 500 ────────────────────---------

class LimitCeilingTest(ContextBase):
    def issue(self, body):
        return self.call("POST", "/v1/keys", body)

    def test_ceiling_10_pow_15_is_accepted(self):
        status, payload = self.issue({"label": "max",
                                      "limit_in": 10 ** 15,
                                      "limit_out": 10 ** 15})
        self.assertEqual(status, 201, payload)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["data"]["limit_in"], 10 ** 15)
        self.assertEqual(payload["data"]["limit_out"], 10 ** 15)

    def test_over_ceiling_is_400_validation_error(self):
        for name, value in (("limit_in", 10 ** 15 + 1),
                            ("limit_out", 10 ** 15 + 1),
                            ("limit_in", 10 ** 20),
                            ("limit_out", 2 ** 63 - 1)):
            with self.subTest(field=name, value=value):
                status, payload = self.issue({"label": "over", name: value})
                self.assertEqual(status, 400, payload)
                self.assertFalse(payload["ok"])
                self.assertEqual(payload["error"]["code"],
                                 "validation_error")
                fields = payload["error"]["details"]["fields"]
                self.assertEqual(sorted(fields), [name])
                self.assertIn("10^15", fields[name])


# ── provider models dedupe (create/patch) ───────────────────---------

class ProviderModelsDedupeTest(ContextBase):
    def create(self, body):
        return self.call("POST", "/v1/providers", body)

    def test_create_dedupes_models_keeping_order(self):
        status, payload = self.create({
            "name": "dedup", "base_url": "http://127.0.0.1:11434",
            "models": ["m1", "m1", "m2", "m1"]})
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["models"], ["m1", "m2"])

    def test_create_dedupes_allowed_models_too(self):
        status, payload = self.create({
            "name": "dedup-all", "base_url": "http://127.0.0.1:11434",
            "models": ["m1", "m1", "m2"],
            "allowed_models": ["m1", "m1", "m2"]})
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["data"]["models"], ["m1", "m2"])
        self.assertEqual(payload["data"]["allowed_models"], ["m1", "m2"])

    def test_patch_dedupes_models_and_prunes_allowed(self):
        _st, created = self.create({
            "name": "patchme", "base_url": "http://127.0.0.1:11434",
            "models": ["m1"], "allowed_models": ["m1"]})
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % created["data"]["id"],
            {"models": ["m2", "m2", "m3"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["models"], ["m2", "m3"])
        # allowed pruned to the new models (the sync canon)
        self.assertEqual(payload["data"]["allowed_models"], [])

    def test_patch_dedupes_allowed_models(self):
        _st, created = self.create({
            "name": "patchall", "base_url": "http://127.0.0.1:11434",
            "models": ["m1", "m2"]})
        status, payload = self.call(
            "PATCH", "/v1/providers/%s" % created["data"]["id"],
            {"allowed_models": ["m2", "m2", "m1"]})
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["allowed_models"], ["m2", "m1"])


# ── CSV formula guard (=,+,-,@ → apostrophe prefix) ─────────---------

class CsvFormulaGuardTest(ContextBase):
    def setUp(self):
        super().setUp()
        self.key = keys_store.create_key(
            self.conn, label='=HYPERLINK("http://evil","x")')[0]
        record_fact(self.conn, UsageFact(
            key_id=self.key.id, provider_id="p1", model="+cmd-model",
            tokens_in=1, tokens_out=1, cache_read=0))

    def export_csv(self):
        request = Request(method="GET", path="/v1/usage/export",
                          query={"format": "csv"})
        return router.handle(request, self.context)

    def test_csv_prefixes_formula_cells(self):
        import csv as csv_mod
        _st, payload = self.export_csv()
        self.assertEqual(_st, 200)
        text = payload.body.decode("utf-8-sig")
        lines = text.strip("\r\n").split("\r\n")
        self.assertEqual(len(lines), 2)
        cells = next(csv_mod.reader([lines[1]]))
        # both dangerous starts are neutralized: '=HYPERLINK… and '+cmd-model
        self.assertTrue(cells[2].startswith("'="), cells[2])
        self.assertTrue(cells[5].startswith("'"), cells[5])

    def test_csv_plain_cells_untouched(self):
        record_fact(self.conn, UsageFact(
            key_id=self.key.id, provider_id="p1", model="plain-model",
            tokens_in=2, tokens_out=2, cache_read=0))
        _st, payload = self.export_csv()
        text = payload.body.decode("utf-8-sig")
        self.assertIn("plain-model", text)
        self.assertNotIn("'plain-model", text)

    def test_json_export_untouched_by_guard(self):
        request = Request(method="GET", path="/v1/usage/export",
                          query={"format": "json"})
        _st, payload = router.handle(request, self.context)
        body = json.loads(payload.body.decode("utf-8"))
        # the label goes to JSON verbatim — no apostrophe anywhere
        self.assertEqual(body["data"]["items"][0]["key_label"],
                         '=HYPERLINK("http://evil","x")')


if __name__ == "__main__":
    unittest.main()
