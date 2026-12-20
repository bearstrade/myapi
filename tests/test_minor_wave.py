"""Static ETag revalidation and upstream stream-close regression
pins (the consumer breaks before the first chunk).

ETag pins: a static file answers 200 with an ETag (mtime+size) and
Cache-Control: no-cache; a repeated request with If-None-Match gets a
bodyless 304; a changed file (mtime/size) gets 200 with a NEW ETag.

Stream-close pins: a stream generator created but never consumed is closed
from the outside (what the server does on client disconnect) — the
upstream connection must drop to zero; the normal streaming path is
unchanged (chunks transit verbatim, [DONE] last, fact recorded).
"""

import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
import server as app_server
from api import router
from api.http import Request, StreamingResponse
from storage import keys as keys_store
from storage import providers as providers_store
from storage import usage as usage_store

STATIC_ROOT = Path(__file__).resolve().parent.parent / "static"


class _Raw:
    """Minimal raw HTTP response reader (status line, headers, body)."""

    def __init__(self, sock):
        self.buf = bytearray()
        sock.settimeout(3)
        while b"\r\n\r\n" not in self.buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            self.buf.extend(chunk)
        head, _, rest = bytes(self.buf).partition(b"\r\n\r\n")
        lines = head.decode("iso-8859-1").split("\r\n")
        self.status = int(lines[0].split()[1])
        self.headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            self.headers[name.strip().lower()] = value.strip()
        length = int(self.headers.get("content-length", "0"))
        self.body = bytearray(rest)
        while len(self.body) < length:
            chunk = sock.recv(4096)
            if not chunk:
                break
            self.body.extend(chunk)
        self.body = bytes(self.body[:length])


def _get(port, target, extra_headers=""):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        sock.sendall(("GET %s HTTP/1.1\r\nHost: t\r\nConnection: close\r\n%s"
                      "\r\n" % (target, extra_headers)).encode("ascii"))
        return _Raw(sock)


class StaticEtagTest(unittest.TestCase):
    """ETag + 304 revalidation for static files."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.conn, _ = db.ensure_db(Path(cls._tmp.name) / "test.db")
        cls.previous_context = app_server.MyapiHandler.context
        app_server.MyapiHandler.context = router.AppContext(
            db=cls.conn, db_path=str(Path(cls._tmp.name) / "test.db"),
            host="127.0.0.1", port=0, env_name="test", debug=False)
        cls.server = ThreadingHTTPServer(
            ("127.0.0.1", 0), app_server.MyapiHandler)
        cls.port = cls.server.server_address[1]
        threading.Thread(target=cls.server.serve_forever,
                         daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        app_server.MyapiHandler.context = cls.previous_context
        cls.conn.close()
        cls._tmp.cleanup()

    def test_etag_304_and_refetch_on_change(self):
        # keep a copy of the original file to restore it afterwards
        css = STATIC_ROOT / "css" / "theme.css"
        original = css.read_bytes()
        try:
            first = _get(self.port, "/css/theme.css")
            self.assertEqual(first.status, 200)
            etag = first.headers.get("etag")
            self.assertTrue(etag, first.headers)
            self.assertEqual(first.headers.get("cache-control"), "no-cache")
            self.assertIn(b"--accent-green", first.body)

            # same ETag back -> bodyless 304
            second = _get(self.port, "/css/theme.css",
                          "If-None-Match: %s\r\n" % etag)
            self.assertEqual(second.status, 304)
            self.assertEqual(second.body, b"")
            self.assertEqual(second.headers.get("etag"), etag)

            # file changes -> new ETag, full 200 with the new body
            css.write_bytes(original + b"\n/* etag-probe */\n")
            time.sleep(0.01)
            third = _get(self.port, "/css/theme.css",
                         "If-None-Match: %s\r\n" % etag)
            self.assertEqual(third.status, 200)
            self.assertNotEqual(third.headers.get("etag"), etag)
            self.assertIn(b"etag-probe", third.body)
        finally:
            css.write_bytes(original)

    def test_api_responses_keep_no_store(self):
        response = _get(self.port, "/health")
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers.get("cache-control"), "no-store")
        self.assertIsNone(response.headers.get("etag"))


class StreamCloseTest(unittest.TestCase):
    """The upstream stream closes even when never consumed."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.opened = 0
        self.closed = 0
        outer = self

        class CountingStub(BaseHTTPRequestHandler):
            # HTTP/1.0 by default (like the other stubs). Two shapes:
            # - model "hold": a long-running upstream — the stub sends
            #   headers + one chunk and then BLOCKS until the client
            #   (the proxy) closes the connection. This is the exact
            #   leak scenario: open==1 stays deterministic
            #   for as long as the proxy keeps its side open.
            # - model "done": a complete SSE answer, closed at once.

            def do_POST(self):
                outer.opened += 1
                length = int(self.headers.get("Content-Length") or 0)
                payload = json.loads(self.rfile.read(length) or b"{}")
                if payload.get("model") == "hold":
                    self.send_response(200)
                    self.send_header("Content-Type",
                                     "text/event-stream")
                    self.end_headers()
                    self.wfile.write(b'data: {"partial":true}\n\n')
                    self.wfile.flush()
                    # block until the proxy closes its end
                    while self.rfile.read(1):
                        pass
                    return
                body = b"".join([
                    b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n',
                    b"data: [DONE]\n\n"])
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def finish(self):
                try:
                    super().finish()
                finally:
                    outer.closed += 1

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), CountingStub)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.server.shutdown)
        self.addCleanup(self.server.server_close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        # upstream reads the secret VALUE from the env by name
        # at request time — seed the fixture value (restored on cleanup)
        import os
        self._saved_env = os.environ.get("MYAPI_PROVIDER__TEST_FIXTURE")
        os.environ["MYAPI_PROVIDER__TEST_FIXTURE"] = "fixture-secret-011"

        def _restore_env():
            if self._saved_env is None:
                os.environ.pop("MYAPI_PROVIDER__TEST_FIXTURE", None)
            else:
                os.environ["MYAPI_PROVIDER__TEST_FIXTURE"] = self._saved_env
        self.addCleanup(_restore_env)
        providers_store.create_provider(
            self.conn, "stub", "http://127.0.0.1:%d" % self.port,
            models=["hold", "done"],
            secret_env="MYAPI_PROVIDER__TEST_FIXTURE")
        self.key, self.secret = keys_store.create_key(self.conn, label="k")

    def _wait_open(self, expected):
        for _ in range(60):  # up to ~3s for the stub thread to settle
            if self.opened - self.closed == expected:
                return True
            time.sleep(0.05)
        return False

    def _chat(self, model, stream=False):
        req = Request(
            method="POST", path="/v1/chat/completions",
            headers={"authorization": "Bearer %s" % self.secret},
            raw_body=json.dumps({
                "model": model, "messages": [{"role": "user", "content": "x"}],
                "stream": stream}))
        return router.handle(req, self.context)

    def test_never_consumed_stream_close_closes_upstream(self):
        status, payload = self._chat("hold", stream=True)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, StreamingResponse)
        self.assertTrue(self._wait_open(1),
                        "stub did not see the connection")

        # the server-side close on client disconnect (server.py wraps
        # the iterator and closes it deterministically in its finally)
        wrapped = app_server.MyapiHandler._wrap_stream_iter(payload.body_iter)
        wrapped.close()

        self.assertTrue(self._wait_open(0),
                        "upstream still open: %d" % (self.opened - self.closed))
        # the usage fact still lands (zeros without a usage chunk)
        totals = usage_store.aggregates(self.conn, key_id=self.key.id)
        self.assertEqual(totals["facts"], 1)
        self.assertEqual(totals["tokens_in"], 0)

    def test_normal_stream_path_unchanged(self):
        status, payload = self._chat("done", stream=True)
        self.assertEqual(status, 200)
        wrapped = app_server.MyapiHandler._wrap_stream_iter(payload.body_iter)
        chunks = list(wrapped)
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
        self.assertTrue(self._wait_open(0))
        totals = usage_store.aggregates(self.conn, key_id=self.key.id)
        self.assertEqual(totals["facts"], 1)


if __name__ == "__main__":
    unittest.main()
