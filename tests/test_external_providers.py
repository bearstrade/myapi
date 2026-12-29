"""External providers — Bearer header from env by name at
request time, 503 on a missing value, providers CRUD + validation +
409 duplicates, secret VALUE never in answers (grep pin)."""

import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from services import upstream
from services.upstream import UpstreamSecretMissing
from storage import keys as keys_store
from storage import providers as providers_store

# a value that MUST NEVER appear in any answer or log — used for the
# grep pin: the wire carries the NAME only
SECRET_VALUE = "sk-test-011-NEVER-LEAK-9f8e7d6c"
SECRET_ENV = "MYAPI_PROVIDER__TEST_011"


class AuthCheckingStub(BaseHTTPRequestHandler):
    """Upstream stub that REQUIRES `Authorization: Bearer <SECRET_VALUE>`
    and records what actually arrived (the header pin of)."""

    seen_auth = []  # class-level; read by tests after the request

    def do_POST(self):
        AuthCheckingStub.seen_auth.append(self.headers.get("Authorization"))
        if self.headers.get("Authorization") != "Bearer " + SECRET_VALUE:
            out = json.dumps({"error": {"message": "missing bearer"}}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(out)))
            self.end_headers()
            self.wfile.write(out)
            return
        out = json.dumps({"id": "stub-011", "usage": {
            "prompt_tokens": 1, "completion_tokens": 1}}).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *args):
        pass


def _stub_server():
    server = ThreadingHTTPServer(("127.0.0.1", 0), AuthCheckingStub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class EnvFixture(unittest.TestCase):
    """Set/unset the env variable around each test (no leakage)."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)
        self.context = router.AppContext(
            db=self.conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        self._saved = None

    def set_secret(self, value):
        import os
        if self._saved is None:
            self._saved = os.environ.pop(SECRET_ENV, None)
        if value is None:
            os.environ.pop(SECRET_ENV, None)
        else:
            os.environ[SECRET_ENV] = value

    def tearDown(self):
        import os
        if self._saved is None:
            os.environ.pop(SECRET_ENV, None)
        else:
            os.environ[SECRET_ENV] = self._saved


class UpstreamBearerTest(EnvFixture):
    """The header is added/omitted per env state."""

    def setUp(self):
        super().setUp()
        self.server = _stub_server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        AuthCheckingStub.seen_auth = []
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.payload = {"model": "m", "messages": [{"role": "user",
                                                    "content": "hi"}]}

    def test_bearer_header_sent_when_env_has_value(self):
        self.set_secret(SECRET_VALUE)
        status, _headers, body = upstream.post_chat(
            self.base, self.payload, secret_env=SECRET_ENV)
        self.assertEqual(status, 200)
        self.assertEqual(AuthCheckingStub.seen_auth[-1],
                         "Bearer " + SECRET_VALUE)

    def test_no_header_without_secret_env(self):
        # local Ollama path: empty secret_env -> NO Authorization header.
        # The strict stub answers 401 to anything but the exact bearer,
        # so the assert target is the SEEN header, not the status.
        self.set_secret(None)  # no leftover value from sibling tests
        status, _headers, _body = upstream.post_chat(
            self.base, self.payload, secret_env="")
        self.assertEqual(status, 401)  # no header -> stub rejects
        self.assertIsNone(AuthCheckingStub.seen_auth[-1])

    def test_missing_env_value_raises_secret_missing_before_connect(self):
        self.set_secret(None)
        with self.assertRaises(UpstreamSecretMissing) as ctx:
            upstream.post_chat(self.base, self.payload, secret_env=SECRET_ENV)
        # the exception carries the NAME, never the value
        self.assertNotIn(SECRET_VALUE, str(ctx.exception))

    def test_env_change_applies_without_rebuild(self):
        # value is read at REQUEST time — flip between calls
        self.set_secret("wrong-first")
        status, _h, _b = upstream.post_chat(self.base, self.payload,
                                            secret_env=SECRET_ENV)
        self.assertEqual(status, 401)  # stub rejects the wrong bearer
        self.set_secret(SECRET_VALUE)
        status, _h, _b = upstream.post_chat(self.base, self.payload,
                                            secret_env=SECRET_ENV)
        self.assertEqual(status, 200)

    def test_empty_env_value_counts_as_missing(self):
        import os
        os.environ[SECRET_ENV] = ""
        with self.assertRaises(UpstreamSecretMissing):
            upstream.post_chat(self.base, self.payload,
                               secret_env=SECRET_ENV)


class ProviderSecretMissingHttpTest(EnvFixture):
    """503 provider_secret_missing through the proxy contour."""

    def setUp(self):
        super().setUp()
        self.server = _stub_server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.key, self.secret = keys_store.create_key(self.conn, label="k")
        providers_store.create_provider(
            self.conn, "remote-011", self.base,
            models=["remote-model"], secret_env=SECRET_ENV)

    def chat(self):
        req = Request(method="POST", path="/v1/chat/completions",
                      headers={"authorization": "Bearer " + self.secret},
                      raw_body=json.dumps({"model": "remote-model",
                                           "messages": [{"role": "user",
                                                         "content": "x"}]}))
        return router.handle(req, self.context)

    def test_503_when_env_value_missing(self):
        self.set_secret(None)
        status, payload = self.chat()
        self.assertEqual(status, 503)
        self.assertEqual(payload["error"]["code"], "provider_secret_missing")
        # no usage fact was recorded for a request that never left
        rows = self.conn.execute("SELECT COUNT(*) c FROM usage_log"
                                 ).fetchone()["c"]
        self.assertEqual(rows, 0)

    def test_200_with_usage_when_env_value_present(self):
        self.set_secret(SECRET_VALUE)
        status, _payload = self.chat()
        self.assertEqual(status, 200)
        rows = self.conn.execute("SELECT COUNT(*) c FROM usage_log"
                                 ).fetchone()["c"]
        self.assertEqual(rows, 1)


class ProvidersCrudTest(EnvFixture):
    """POST/PATCH /v1/providers — validations, 409, the
    live secret_set flag; the VALUE never appears in any answer."""

    def post(self, body):
        req = Request(method="POST", path="/v1/providers",
                      raw_body=json.dumps(body))
        return router.handle(req, self.context)

    def patch(self, provider_id, body):
        req = Request(method="PATCH", path="/v1/providers/" + provider_id,
                      raw_body=json.dumps(body))
        return router.handle(req, self.context)

    def test_create_ok_and_fields(self):
        self.set_secret(None)
        status, payload = self.post({
            "name": "ext-011", "base_url": "https://api.example.com/v1",
            "models": ["m1", "m2"], "enabled": False,
            "secret_env": SECRET_ENV})
        self.assertEqual(status, 201)
        data = payload["data"]
        self.assertEqual(data["name"], "ext-011")
        self.assertEqual(data["models"], ["m1", "m2"])
        self.assertFalse(data["enabled"])
        self.assertEqual(data["secret_env"], SECRET_ENV)
        self.assertFalse(data["secret_set"])  # env holds no value yet

    def test_create_duplicate_name_409(self):
        self.post({"name": "dup", "base_url": "http://x",
                   "models": []})
        status, payload = self.post({"name": "dup", "base_url": "http://y",
                                     "models": []})
        self.assertEqual(status, 409)
        self.assertEqual(payload["error"]["code"], "already_exists")

    def test_create_validations(self):
        cases = [
            {"name": "", "base_url": "http://x", "models": []},
            {"name": "   ", "base_url": "http://x", "models": []},
            {"base_url": "http://x", "models": []},  # no name
            {"name": "n", "base_url": "", "models": []},
            {"name": "n", "models": []},  # no base_url
            {"name": "n", "base_url": "no-scheme", "models": []},
            {"name": "n", "base_url": "http://x", "models": "m1"},
            {"name": "n", "base_url": "http://x", "models": ["", " "]},
            {"name": "n", "base_url": "http://x", "models": [1]},
            {"name": "n", "base_url": "http://x", "models": [],
             "secret_env": "OPENAI_API_KEY"},  # foreign prefix -> 400
            {"name": "n", "base_url": "http://x", "models": [],
             "secret_env": "MYAPI_PROVIDER__bad-name!"},  # bad chars
            {"name": "n", "base_url": "http://x", "models": [],
             "secret_env": 42},
            {"name": "n", "base_url": "http://x", "models": [],
             "enabled": "yes"},  # not a bool
        ]
        for body in cases:
            status, payload = self.post(body)
            self.assertEqual(status, 400, body)
            self.assertEqual(payload["error"]["code"], "validation_error")

    def test_create_rolls_all_offending_fields_into_one_400(self):
        status, payload = self.post({"name": "", "base_url": "",
                                     "models": "x",
                                     "secret_env": "WRONG"})
        fields = payload["error"]["details"]["fields"]
        self.assertEqual(set(fields),
                         {"name", "base_url", "models", "secret_env"})

    def test_secret_value_is_never_accepted(self):
        for field in ("secret", "secret_value", "api_key", "key"):
            status, payload = self.post({
                "name": "n-%s" % field, "base_url": "http://x",
                "models": [], field: "sk-super-secret"})
            self.assertEqual(status, 400, field)
            self.assertIn(field,
                          payload["error"]["details"]["fields"])

    def test_patch_updates_fields_and_enabled(self):
        _s, payload = self.post({"name": "patch-me",
                                 "base_url": "http://x", "models": ["a"]})
        provider_id = payload["data"]["id"]
        status, payload = self.patch(provider_id, {
            "base_url": "https://api.example.com/v2",
            "models": ["b", "c"],
            "enabled": False,
            "secret_env": SECRET_ENV})
        self.assertEqual(status, 200)
        data = payload["data"]
        self.assertEqual(data["base_url"], "https://api.example.com/v2")
        self.assertEqual(data["models"], ["b", "c"])
        self.assertFalse(data["enabled"])
        self.assertEqual(data["secret_env"], SECRET_ENV)

    def test_patch_clearing_secret_env_makes_provider_local(self):
        _s, payload = self.post({"name": "clear-me",
                                 "base_url": "http://x", "models": [],
                                 "secret_env": SECRET_ENV})
        provider_id = payload["data"]["id"]
        status, payload = self.patch(provider_id, {"secret_env": ""})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["secret_env"], "")
        self.assertFalse(payload["data"]["secret_set"])

    def test_patch_name_is_rejected(self):
        _s, payload = self.post({"name": "fixed-name",
                                 "base_url": "http://x", "models": []})
        provider_id = payload["data"]["id"]
        status, payload = self.patch(provider_id, {"name": "new-name"})
        self.assertEqual(status, 400)
        self.assertIn("name", payload["error"]["details"]["fields"])

    def test_patch_unknown_provider_404(self):
        status, payload = self.patch("no-such-id",
                                     {"base_url": "http://y"})
        self.assertEqual(status, 404)
        self.assertEqual(payload["error"]["code"], "not_found")

    def test_patch_validations(self):
        _s, payload = self.post({"name": "pv", "base_url": "http://x",
                                 "models": []})
        provider_id = payload["data"]["id"]
        for body in ({"base_url": ""}, {"models": [1]},
                     {"enabled": 1}, {"secret_env": "FOREIGN_KEY"},
                     {"secret_env": "MYAPI_PROVIDER__ ok"}):
            status, payload = self.patch(provider_id, body)
            self.assertEqual(status, 400, body)

    def test_list_secret_set_reflects_live_env(self):
        self.post({"name": "live-flag", "base_url": "http://x",
                   "models": [], "secret_env": SECRET_ENV})
        self.set_secret(SECRET_VALUE)
        req = Request(method="GET", path="/v1/providers")
        _s, payload = router.handle(req, self.context)
        by_name = {i["name"]: i for i in payload["data"]["items"]}
        self.assertTrue(by_name["live-flag"]["secret_set"])
        self.set_secret(None)  # value disappears — no restart needed
        req = Request(method="GET", path="/v1/providers")
        _s, payload = router.handle(req, self.context)
        by_name = {i["name"]: i for i in payload["data"]["items"]}
        self.assertFalse(by_name["live-flag"]["secret_set"])

    def test_secret_value_never_in_any_answer(self):
        """The grep pin: with the env value SET, every
        create/patch/list answer is checked for the VALUE substring."""
        self.set_secret(SECRET_VALUE)
        answers = []
        _s, p = self.post({"name": "grep-me", "base_url": "http://x",
                           "models": ["m"], "secret_env": SECRET_ENV})
        answers.append(p)
        provider_id = p["data"]["id"]
        _s, p = self.patch(provider_id, {"enabled": True})
        answers.append(p)
        req = Request(method="GET", path="/v1/providers")
        _s, p = router.handle(req, self.context)
        answers.append(p)
        for payload in answers:
            self.assertNotIn(SECRET_VALUE, json.dumps(payload))


if __name__ == "__main__":
    unittest.main()
