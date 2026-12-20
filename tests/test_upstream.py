"""Upstream client — SSE parsing with keep-alive comments,
transparent non-stream body, read-timeout and connection-refused."""

import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from services import upstream
from services.upstream import UpstreamError

JSON_BODY = {"id": "stub-1", "usage": {
    "prompt_tokens": 3, "completion_tokens": 2,
    "prompt_tokens_details": {"cached_tokens": 1}}}
SSE_LINES = (
    b": ping\n\n",
    b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\n',
    b"\n",
    b'data: {"usage":{"prompt_tokens":3,"completion_tokens":2}}\n\n',
    b"data: [DONE]\n\n",
)


class StubHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if payload.get("model") == "slow":
            time.sleep(1.2)
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in SSE_LINES:
                self.wfile.write(chunk)
            return
        out = json.dumps(JSON_BODY).encode("utf-8")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
        except BrokenPipeError:
            # the timeout tests drop the client before the stub's
            # delayed answer is written — expected, not a failure
            pass

    def log_message(self, *args):
        pass


class UpstreamTest(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d" % self.port
        self.payload = {"model": "stub", "messages": [{"role": "user",
                                                       "content": "hi"}]}

    def test_non_stream_body_is_transparent(self):
        status, headers, body = upstream.post_chat(self.base, self.payload)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), JSON_BODY)

    def test_stream_parse_drops_comments_and_ends_on_done(self):
        stream_payload = dict(self.payload, stream=True)
        status, headers, lines = upstream.post_chat(self.base, stream_payload,
                                                    stream=True)
        self.assertEqual(status, 200)
        payloads = list(upstream.parse_chat_stream(lines))
        lines.close()
        self.assertEqual(payloads[-1], "[DONE]")
        self.assertTrue(payloads[0].startswith('{"choices"'))
        for payload in payloads:
            self.assertNotIn("ping", payload)  # keep-alive comment dropped
        usage = json.loads(payloads[1])["usage"]
        self.assertEqual(usage["prompt_tokens"], 3)

    def test_read_timeout_raises_upstream_error(self):
        with self.assertRaises(UpstreamError):
            upstream.post_chat(self.base, {"model": "slow",
                                           "messages": [{"role": "user",
                                                         "content": "x"}]},
                               connect_timeout=1, read_timeout=0.3)

    def test_non_stream_read_uses_read_timeout_not_connect(self):
        # regression 004 (live session): a slow non-stream answer must
        # wait for the READ timeout, not die on the 5s connect timeout
        status, headers, body = upstream.post_chat(
            self.base, {"model": "slow",
                        "messages": [{"role": "user", "content": "x"}]},
            connect_timeout=0.5, read_timeout=5)
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body.decode("utf-8")), JSON_BODY)

    def test_connection_refused_raises_upstream_error(self):
        with self.assertRaises(UpstreamError):
            upstream.post_chat("http://127.0.0.1:1", self.payload)

    def test_timeout_defaults_per_tz(self):
        self.assertEqual(upstream.CONNECT_TIMEOUT_S, 5)
        # raised from 300 in step with the deploy nginx
        # proxy_read_timeout 600s (long reasoning must not die mid-read)
        self.assertEqual(upstream.READ_TIMEOUT_S, 600)


if __name__ == "__main__":
    unittest.main()
