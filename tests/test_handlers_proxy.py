"""Proxy handler — 401/403/400/404/429/502 gates, full
non-stream and stream paths with facts and atomic spend, transparent
upstream rejection, revoked-on-the-fly accounting, concurrent spends."""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Iterator, cast

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import RawResponse, Request, StreamingResponse
from models import UsageFact
from storage import keys as keys_store
from storage import providers as providers_store
from storage import usage as usage_store

STUB_USAGE = {"prompt_tokens": 3, "completion_tokens": 2,
              "prompt_tokens_details": {"cached_tokens": 1}}
STUB_JSON = {"id": "stub-1", "usage": STUB_USAGE}
SSE_CHUNKS = (
    b'data: {"choices":[{"delta":{"content":"He"}}]}\n\n',
    b'data: {"choices":[{"delta":{"content":"y"}}]}\n\n',
    b'data: {"usage": ' + json.dumps(STUB_USAGE).encode("utf-8") + b'}\n\n',
    b"data: [DONE]\n\n",
)


class StubHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        payload = json.loads(self.rfile.read(length) or b"{}")
        if payload.get("model") == "negative-usage":
            out = json.dumps({
                "id": "negative-usage",
                "usage": {
                    "prompt_tokens": -100,
                    "completion_tokens": -50,
                    "prompt_tokens_details": {"cached_tokens": -5},
                },
            }).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if payload.get("model") == "reject-me":
            out = json.dumps({"error": {"message": "nope"}}).encode("utf-8")
            self.send_response(404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        if payload.get("model") == "empty-keepalive":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(b"data:\n\n")  # bare `data:` — no payload
            self.wfile.write(
                b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
            self.wfile.write(
                b'data: {"usage": '
                + json.dumps(STUB_USAGE).encode("utf-8") + b'}\n\n')
            self.wfile.write(b"data: [DONE]\n\n")
            return
        if payload.get("stream"):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for chunk in SSE_CHUNKS:
                self.wfile.write(chunk)
            return
        out = json.dumps(STUB_JSON).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


class ProxyHandlerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        # the upstream now reads the secret VALUE from the env
        # by name at request time — seed the fixture value (and restore
        # the env on cleanup; the value itself is a dummy, never real)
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
            self.conn, "stub-ollama", "http://127.0.0.1:%d" % self.port,
            models=["stub-model"], secret_env="MYAPI_PROVIDER__TEST_FIXTURE")
        providers_store.create_provider(
            self.conn, "dead-ollama", "http://127.0.0.1:1",
            models=["dead-model"], secret_env="MYAPI_PROVIDER__TEST_FIXTURE")
        providers_store.create_provider(
            self.conn, "rejector", "http://127.0.0.1:%d" % self.port,
            models=["reject-me"], secret_env="MYAPI_PROVIDER__TEST_FIXTURE")
        providers_store.create_provider(
            self.conn, "negative-usage",
            "http://127.0.0.1:%d" % self.port,
            models=["negative-usage"],
            secret_env="MYAPI_PROVIDER__TEST_FIXTURE")
        providers_store.create_provider(
            self.conn, "keepalive-ollama",
            "http://127.0.0.1:%d" % self.port,
            models=["empty-keepalive"],
            secret_env="MYAPI_PROVIDER__TEST_FIXTURE")

    def request(self, body=None, secret=None, raw_body=None):
        headers = {}
        raw = raw_body if raw_body is not None else (
            json.dumps(body) if body is not None else "")
        if secret is not None:
            headers["authorization"] = "Bearer %s" % secret
        req = Request(method="POST", path="/v1/chat/completions",
                      headers=headers, raw_body=raw)
        return router.handle(req, self.context)

    def issue(self, label="k", **limits):
        return keys_store.create_key(self.conn, label=label, **limits)

    def chat_body(self, **overrides):
        body = {"model": "stub-model",
                "messages": [{"role": "user", "content": "hi"}]}
        body.update(overrides)
        return body

    # ── 401 / 403 ─────────────────────────────────────────────────────
    def test_401_missing_garbage_and_malformed(self):
        for kwargs in ({"body": self.chat_body()},
                       {"body": self.chat_body(), "secret": "myapi-" + "0" * 32},
                       {"body": self.chat_body(), "secret": "not-a-key"}):
            status, payload = self.request(**kwargs)
            self.assertEqual(status, 401, payload)
            self.assertEqual(payload["error"]["code"], "key_invalid")
        # malformed scheme
        req = Request(method="POST", path="/v1/chat/completions",
                      headers={"authorization": "Token abc"},
                      raw_body=json.dumps(self.chat_body()))
        status, payload = router.handle(req, self.context)
        self.assertEqual(status, 401)
        self.assertEqual(payload["error"]["code"], "key_invalid")

    def test_403_revoked_and_archived(self):
        key, secret = self.issue(label="r")
        keys_store.revoke_key(self.conn, key.id)
        status, payload = self.request(self.chat_body(), secret=secret)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "key_revoked")
        key2, secret2 = self.issue(label="a")
        keys_store.revoke_key(self.conn, key2.id)
        keys_store.archive_key(self.conn, key2.id)
        status, payload = self.request(self.chat_body(), secret=secret2)
        self.assertEqual(status, 403)
        self.assertEqual(payload["error"]["code"], "key_revoked")

    # ── 400 validation ────────────────────────────────────────────────
    def test_400_validation_lists_fields(self):
        key, secret = self.issue(label="v")
        cases = [
            {},
            {"model": "", "messages": [{"role": "user", "content": "x"}]},
            {"model": "stub-model", "messages": "not-a-list"},
            {"model": "stub-model", "messages": []},
            self.chat_body(stream="yes"),
        ]
        for body in cases:
            with self.subTest(body=body):
                status, payload = self.request(body, secret=secret)
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"]["code"], "validation_error")
                self.assertTrue(payload["error"]["details"]["fields"])
        status, payload = self.request(secret=secret, raw_body="{nope")
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "bad_json")

    # ── 404 model + hint ──────────────────────────────────────────────
    def test_404_model_not_found_with_available_hint(self):
        key, secret = self.issue(label="m")
        status, payload = self.request(
            self.chat_body(model="no-such"), secret=secret)
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "model_not_found")
        self.assertIn("stub-model", payload["error"]["details"]["available"])

    # ── stream=false full path ────────────────────────────────────────
    def test_non_stream_full_path_fact_and_spend(self):
        key, secret = self.issue(label="full", limit_in=100, limit_out=50)
        status, payload = self.request(self.chat_body(), secret=secret)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, RawResponse)
        self.assertEqual(payload.body, json.dumps(STUB_JSON).encode("utf-8"))
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 1)
        self.assertEqual(totals["tokens_in"], 3)
        self.assertEqual(totals["tokens_out"], 2)
        self.assertEqual(totals["cache_read"], 1)  # inside tokens_in
        fresh = keys_store.get_key(self.conn, key.id)
        self.assertEqual(fresh.spent_in, 3)  # cache NOT added on top
        self.assertEqual(fresh.spent_out, 2)
        self.assertEqual(fresh.limit_in - fresh.spent_in, 97)

    def test_negative_upstream_usage_is_clamped_and_spend_does_not_decrease(self):
        key, secret = self.issue(label="negative", limit_in=1000,
                                 limit_out=1000)
        before = self.conn.execute(
            "SELECT spent_in, spent_out FROM api_keys WHERE id = ?",
            (key.id,)).fetchone()

        status, _payload = self.request(
            self.chat_body(model="negative-usage"), secret=secret)

        after = self.conn.execute(
            "SELECT spent_in, spent_out FROM api_keys WHERE id = ?",
            (key.id,)).fetchone()
        fact = self.conn.execute(
            "SELECT tokens_in, tokens_out, cache_read FROM usage_log"
            " WHERE key_id = ? AND model = ?",
            (key.id, "negative-usage")).fetchone()
        self.assertEqual(status, 200)
        self.assertEqual(tuple(before), (0, 0))
        self.assertEqual(tuple(after), (0, 0))
        self.assertEqual(tuple(fact), (0, 0, 0))

    def test_limit_pregate_429(self):
        key, secret = self.issue(label="lim", limit_in=3)
        status, payload = self.request(self.chat_body(), secret=secret)
        self.assertEqual(status, 200)
        status, payload = self.request(self.chat_body(), secret=secret)
        self.assertEqual(status, 429)
        self.assertEqual(payload["error"]["code"], "limit_exhausted")
        self.assertEqual(payload["error"]["details"]["remaining_in"], 0)

    # ── stream=true full path ─────────────────────────────────────────
    def test_stream_chunks_transit_and_fact(self):
        key, secret = self.issue(label="sse", limit_in=10, limit_out=10)
        status, payload = self.request(self.chat_body(stream=True),
                                       secret=secret)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, StreamingResponse)
        chunks = list(payload.body_iter)
        joined = b"".join(chunks)
        self.assertIn(b'"content":"He"', joined)
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 1)
        self.assertEqual(totals["tokens_in"], 3)
        self.assertEqual(totals["tokens_out"], 2)
        fresh = keys_store.get_key(self.conn, key.id)
        self.assertEqual(fresh.spent_in, 3)

    # ── empty upstream `data:` is skipped, verbatim transit kept ──────
    def test_stream_empty_upstream_data_skipped_usage_kept(self):
        key, secret = self.issue(label="ka", limit_in=10, limit_out=10)
        status, payload = self.request(
            self.chat_body(model="empty-keepalive", stream=True),
            secret=secret)
        self.assertEqual(status, 200)
        self.assertIsInstance(payload, StreamingResponse)
        # StreamingResponse.body_iter is deliberately typed `object`
        # (api/http.py); the explicit cast keeps this test pyright-clean
        # without touching the product annotation
        chunks = list(cast(Iterator[bytes],
                           cast(StreamingResponse, payload).body_iter))
        joined = b"".join(chunks)
        # the bare upstream `data:` is not re-emitted as a `data: ` event
        self.assertNotIn(b"data: \n\n", joined)
        # the non-empty chunk transits verbatim, [DONE] still last
        self.assertEqual(
            chunks[0],
            b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
        # usage from the usage chunk is still accounted
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 1)
        self.assertEqual(totals["tokens_in"], 3)
        self.assertEqual(totals["tokens_out"], 2)

    # ── upstream rejection: transparent, no fact ──────────────────────
    def test_upstream_rejection_transparent_no_fact(self):
        key, secret = self.issue(label="rej")
        status, payload = self.request(self.chat_body(model="reject-me"),
                                       secret=secret)
        self.assertEqual(status, 404)
        self.assertIsInstance(payload, RawResponse)
        self.assertIn(b"nope", payload.body)
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 0)

    # ── 502 dead upstream ─────────────────────────────────────────────
    def test_502_dead_upstream_envelope(self):
        key, secret = self.issue(label="dead")
        status, payload = self.request(self.chat_body(model="dead-model"),
                                       secret=secret)
        self.assertEqual(status, 502)
        self.assertEqual(payload["error"]["code"], "upstream_error")

    # ── revoked on the fly: fact yes, spend no ────────────────────────
    def test_revoked_on_the_fly_fact_without_spend(self):
        key, secret = self.issue(label="mid")
        keys_store.revoke_key(self.conn, key.id)
        summary = usage_store.record_usage(
            self.conn,
            UsageFact(key_id=key.id, provider_id="p", model="m",
                      tokens_in=5, tokens_out=2))
        self.assertFalse(summary["spent_applied"])
        fresh = keys_store.get_key(self.conn, key.id)
        self.assertEqual(fresh.spent_in, 0)
        self.assertEqual(fresh.spent_out, 0)
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 1)
        self.assertEqual(totals["tokens_in"], 5)

    # ── concurrent spends under the context lock ──────────────────────
    def test_concurrent_spends_sum_exact(self):
        key, secret = self.issue(label="conc")
        def worker():
            for _ in range(5):
                with self.context.db_lock:
                    usage_store.record_usage(
                        self.conn,
                        UsageFact(key_id=key.id, provider_id="p", model="m",
                                  tokens_in=1, tokens_out=1))
        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        fresh = keys_store.get_key(self.conn, key.id)
        self.assertEqual(fresh.spent_in, 10)
        self.assertEqual(fresh.spent_out, 10)
        totals = usage_store.aggregates(self.conn, key_id=key.id)
        self.assertEqual(totals["facts"], 10)


if __name__ == "__main__":
    unittest.main()
