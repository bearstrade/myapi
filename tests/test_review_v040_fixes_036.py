"""Regression pins for the independent v0.4.0 review fixes:

- Playground secret: /portal/playground reads the provider secret through the
  sanctioned vault read (services.secrets.resolve, the proxy.py canon)
  — a DB-stored secret works with NO env variable present, the fake
  upstream REQUIREing Authorization sees a correct Bearer header, and
  the vault error branches map like proxy.py (503 secrets_key_missing /
  500 secret_integrity_error). The plaintext secret never reaches the
  answer body or the log.
- Log noise: MyapiHandler.log_message is restored — stdlib access
  lines route through the single project logger ("myapi"), no raw
  `127.0.0.1 - - [` lines.
- Caching: the RawResponse branch stamps Cache-Control: no-store
  unless payload.headers already carries an explicit value.
"""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import cast
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api import router
from api.http import RawResponse, Request
from services import secrets as secrets_service
from storage import providers as providers_store

PASSWORD = "correct-horse-036"
KEY_HEX = "ab" * 32  # MYAPI_SECRETS_KEY canon (32 bytes hex)
KEY_HEX_OTHER = "cd" * 32  # a DIFFERENT vault key (integrity branch)
SECRET_ENV = "MYAPI_PROVIDER__TEST_036"
SECRET_VALUE = "sk-test-036-db-stored-secret"  # fake, test-only
MODEL = "qwen-tiny"


def _call_router(context, method, path, body=None, headers=None,
                 query=None):
    raw = json.dumps(body) if body is not None else ""
    request = Request(method=method, path=path, raw_body=raw,
                      query=query or {},
                      headers={k.lower(): v
                               for k, v in (headers or {}).items()})
    return router.handle(request, context)


class PlaygroundDbSecretTest(unittest.TestCase):
    """The playground secret read follows the proxy.py canon.

    The fake upstream REQUIRES `Authorization: Bearer <secret>` (the
    acceptance methodology): without the header it 401s — so a 200
    playground answer
    proves the DB-stored secret really reached the upstream call.
    """

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False,
            session_secret="unit-test-session-secret")

        # vault key ON, the named env variable OFF (the
        # secret lives in the DB; the variable is a legacy source)
        self._saved_key = os.environ.get(secrets_service.ENV_KEY)
        self._saved_env = os.environ.get(SECRET_ENV)
        os.environ[secrets_service.ENV_KEY] = KEY_HEX
        os.environ.pop(SECRET_ENV, None)
        self.addCleanup(self._restore_env)

        # fake upstream on an ephemeral port, seeing Authorization facts
        self.notes = []
        handler = _make_fake_upstream(self.notes)
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.addCleanup(self._stop_fake)
        threading.Thread(target=self.fake.serve_forever,
                         daemon=True).start()

        provider = providers_store.create_provider(
            self.context.db, "pg-secret",
            "http://127.0.0.1:%d" % self.fake.server_address[1],
            models=[MODEL], secret_env=SECRET_ENV,
            secret_enc=secrets_service.encrypt(SECRET_VALUE))
        self.provider = provider

        self.alice = self._user_with_key_and_cookie()

    def _restore_env(self):
        if self._saved_key is None:
            os.environ.pop(secrets_service.ENV_KEY, None)
        else:
            os.environ[secrets_service.ENV_KEY] = self._saved_key
        if self._saved_env is None:
            os.environ.pop(SECRET_ENV, None)
        else:
            os.environ[SECRET_ENV] = self._saved_env

    def _stop_fake(self):
        self.fake.shutdown()
        self.fake.server_close()

    def _user_with_key_and_cookie(self):
        status, payload = _call_router(self.context, "POST", "/v1/users",
                                       {"username": "alice",
                                        "password": PASSWORD})
        self.assertEqual(status, 201, payload)
        user_id = payload["data"]["id"]
        status, payload = _call_router(self.context, "POST", "/v1/keys",
                                       {"label": "alice-key",
                                        "user_id": user_id})
        self.assertEqual(status, 201, payload)
        status, payload = _call_router(self.context, "POST",
                                       "/portal/login",
                                       {"username": "alice",
                                        "password": PASSWORD})
        self.assertEqual(status, 200)
        # router.handle is annotated `-> Tuple[int, dict]` although the
        # login answers a RawResponse (Set-Cookie) — cast, not narrow
        login_answer = cast(RawResponse, payload)
        cookie = login_answer.headers["Set-Cookie"].split(";")[0]
        return {"cookie": cookie}

    def _playground(self, headers="default"):
        if headers == "default":
            headers = self.alice
        return _call_router(self.context, "POST", "/portal/playground",
                            {"model": MODEL, "prompt": "hi"},
                            headers=headers)

    # ── the regression itself ────────────────────────────────────────

    def test_db_secret_reaches_upstream_without_env_var(self):
        """The finding: a DB-stored secret, no env variable → the
        playground must answer 200 and the upstream must see the
        correct Bearer secret (before the fix this was a 503 raised
        before any upstream call — fake saw nothing)."""
        self.assertNotIn(SECRET_ENV, os.environ)  # the setup contract
        status, payload = self._playground()
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["data"]["text"], "FAKE-OK")
        self.assertEqual(self.notes, ["authorized"])
        # the model made it to the upstream payload untouched
        self.assertEqual(payload["data"]["model"], MODEL)

    # ── negative vault branches (same codes/events as proxy.py) ─────

    def test_secrets_key_missing_is_503(self):
        """The vault key is gone while a stored secret exists → the
        honest 503 secrets_key_missing, no upstream attempt."""
        os.environ.pop(secrets_service.ENV_KEY, None)
        status, payload = self._playground()
        self.assertEqual(status, 503, payload)
        self.assertEqual(payload["error"]["code"], "secrets_key_missing")
        self.assertEqual(self.notes, [])  # never reached the upstream
        # the plaintext secret must not surface in the error either
        self.assertNotIn(SECRET_VALUE, json.dumps(payload))

    def test_secret_integrity_error_is_500(self):
        """The stored secret no longer verifies under the current vault
        key (rotated/lost) → 500 secret_integrity_error, server alive,
        no upstream attempt."""
        os.environ[secrets_service.ENV_KEY] = KEY_HEX_OTHER
        status, payload = self._playground()
        self.assertEqual(status, 500, payload)
        self.assertEqual(payload["error"]["code"],
                         "secret_integrity_error")
        self.assertEqual(self.notes, [])
        self.assertNotIn(SECRET_VALUE, json.dumps(payload))

    # ── secret hygiene: body + log greps ─────────────────────────────

    def test_secret_value_absent_in_body_and_logs(self):
        """The plaintext secret never travels: not in the response body
        and not in any project log line of the playground call."""
        with self.assertLogs("myapi", level="INFO") as captured:
            status, payload = self._playground()
        self.assertEqual(status, 200, payload)
        blob = json.dumps(payload)
        self.assertNotIn(SECRET_VALUE, blob)
        self.assertNotIn("Bearer ", blob)
        log_text = "\n".join(captured.output)
        self.assertNotIn(SECRET_VALUE, log_text)
        self.assertEqual(self.notes, ["authorized"])


class _LiveServerBase(unittest.TestCase):
    """Real MyapiHandler over an ephemeral port (server-layer pins)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        self.addCleanup(self._restore_context)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0),
                                          app_server.MyapiHandler)
        self.addCleanup(self._stop_server)
        thread = threading.Thread(target=self.server.serve_forever,
                                  daemon=True)
        thread.start()
        self._thread = thread

    def _restore_context(self):
        app_server.MyapiHandler.context = self.previous_context

    def _stop_server(self):
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2)

    def _get(self, path):
        url = "http://127.0.0.1:%d%s" % (self.server.server_address[1],
                                         path)
        with urlopen(UrlRequest(url), timeout=3) as response:
            return response.status, response.headers, response.read()


class LogMessageRestoredTest(_LiveServerBase):
    """The lost `def log_message` is back — stdlib access lines
    go through the project logger, no raw stdlib-format lines."""

    def test_log_message_is_a_class_override(self):
        from http.server import SimpleHTTPRequestHandler
        self.assertTrue(hasattr(app_server.MyapiHandler, "log_message"))
        # restored in myapi, not the inherited stderr printer
        self.assertIsNot(app_server.MyapiHandler.log_message,
                         SimpleHTTPRequestHandler.log_message)

    def test_log_message_routes_through_project_logger(self):
        with self.assertLogs("myapi", level="INFO") as captured:
            # the body never touches `self` — a bare instance (no socket
            # scaffolding) keeps the call honest for the type checker too
            handler = app_server.MyapiHandler.__new__(
                app_server.MyapiHandler)
            handler.log_message("%s %s HTTP/1.1", "GET", "/health")
        self.assertIn("http GET /health HTTP/1.1",
                      "\n".join(captured.output))

    def test_live_server_has_no_stdlib_access_lines(self):
        """The acceptance probe: a live GET /health produces the project
        `http …` line and never a raw `127.0.0.1 - - [` line."""
        with self.assertLogs("myapi", level="INFO") as captured:
            status, _headers, _body = self._get("/health")
            # the `api …` line is emitted by the SERVER thread right
            # AFTER the response bytes are flushed; under full-suite
            # load the client can observe the answer before that —
            # wait for the record deterministically instead of racing
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if any(r.getMessage().startswith("api GET /health")
                       for r in captured.records):
                    break
                time.sleep(0.01)
        self.assertEqual(status, 200)
        messages = [record.getMessage() for record in captured.records]
        # BaseHTTPRequestHandler logs requestline quoted: 'http "GET …"'
        self.assertTrue(any(m.startswith('http "GET /health')
                            for m in messages), messages)
        self.assertFalse(any(m.startswith("127.0.0.1 - - [")
                             for m in messages), messages)
        # the API request line is still there, in the project format
        self.assertTrue(any(m.startswith("api GET /health")
                            for m in messages), messages)


class RawResponseCacheHeaderTest(_LiveServerBase):
    """N-2: the RawResponse branch stamps Cache-Control: no-store
    unless payload.headers already carries an explicit value."""

    def _write_raw(self, payload):
        """Drive the unbound _write_response with a duck-typed handler:
        only the RawResponse plumbing (send_response/send_header/
        end_headers/wfile) is needed."""
        class _Recorder:
            def __init__(self):
                self.wfile = io.BytesIO()
                self.headers_sent = []

            def send_response(self, code):
                self.status = code

            def send_header(self, name, value):
                self.headers_sent.append((name, str(value)))

            def end_headers(self):
                pass

        recorder = _Recorder()
        # duck-typed stand-in: _write_response touches only the four
        # members above on this branch
        app_server.MyapiHandler._write_response(
            cast(app_server.MyapiHandler, recorder), 200, payload)
        return recorder.headers_sent

    @staticmethod
    def _cache_values(headers_sent):
        return [value for name, value in headers_sent
                if name.lower() == "cache-control"]

    def test_raw_response_defaults_to_no_store(self):
        headers = self._write_raw(RawResponse(body=b"csv-bytes",
                                              content_type="text/csv"))
        values = self._cache_values(headers)
        self.assertEqual(values, ["no-store"])

    def test_explicit_cache_control_not_overwritten(self):
        payload = RawResponse(
            body=b"x", content_type="text/csv",
            headers={"Cache-Control": "private, max-age=0"})
        values = self._cache_values(self._write_raw(payload))
        self.assertEqual(values, ["private, max-age=0"])

    def test_lowercase_cache_control_not_duplicated(self):
        """The check is case-insensitive: an explicitly given (any-case)
        header is never doubled."""
        payload = RawResponse(body=b"x", content_type="text/csv",
                              headers={"cache-control": "no-store"})
        values = self._cache_values(self._write_raw(payload))
        self.assertEqual(values, ["no-store"])  # exactly one

    def test_export_http_carries_no_store(self):
        """The live probe (N-2 acceptance): CSV and JSON exports leave
        the real server with exactly one Cache-Control: no-store."""
        from models import UsageFact
        from storage import keys as keys_store
        from storage.usage import record_fact
        live_context = app_server.MyapiHandler.context
        assert live_context is not None  # set by _LiveServerBase.setUp
        conn = live_context.db
        key, _ = keys_store.create_key(conn, label="export-key")
        record_fact(conn, UsageFact(key_id=key.id, provider_id="p",
                                    model="m1", tokens_in=3,
                                    tokens_out=1))
        for fmt in ("csv", "json"):
            with self.subTest(fmt=fmt):
                _status, headers, _body = self._get(
                    "/v1/usage/export?format=%s" % fmt)
                self.assertEqual(headers.get_all("Cache-Control"),
                                 ["no-store"])


def _make_fake_upstream(notes):
    """A chat-completions fake that REQUIRES the exact Bearer secret
    (acceptance methodology); everything else gets a 401."""

    class FakeUpstream(BaseHTTPRequestHandler):
        def _reply(self, code, payload):
            body = json.dumps(payload).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            auth = self.headers.get("Authorization") or ""
            if auth == "Bearer " + SECRET_VALUE:
                notes.append("authorized")
                self._reply(200, {"id": "fake", "object":
                                  "chat.completion",
                                  "model": MODEL,
                                  "choices": [{"index": 0,
                                               "message": {
                                                   "role": "assistant",
                                                   "content": "FAKE-OK"},
                                               "finish_reason": "stop"}],
                                  "usage": {"prompt_tokens": 3,
                                            "completion_tokens": 1,
                                            "total_tokens": 4}})
            else:
                notes.append("NO-AUTH-HEADER" if not auth else "BAD-AUTH")
                self._reply(401, {"error": {
                    "message": "unauthorized",
                    "type": "invalid_request_error"}})

        def log_message(self, format, *args):
            pass  # silence the stdlib echo of the fake itself

    return FakeUpstream


if __name__ == "__main__":
    unittest.main()
