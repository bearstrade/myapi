"""GET /v1/providers — envelope, card fields, enabled filter,
invalid query parameter."""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from api import router
from api.http import Request
from storage import providers as providers_store

# secret_set is a LIVE env probe — the fixture seeds the env
# value for the remote provider so the flag is deterministic
SECRET_ENV = "MYAPI_PROVIDER__REMOTE_API_KEY"
SECRET_VALUE = "fixture-remote-secret-005b"


class ProvidersHandlerTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(conn.close)
        self.context = router.AppContext(
            db=conn, db_path=str(Path(self._tmp.name) / "test.db"),
            host="127.0.0.1", port=8800, env_name="test", debug=False)
        import os
        self._saved_env = os.environ.get(SECRET_ENV)
        os.environ[SECRET_ENV] = SECRET_VALUE

        def _restore_env():
            if self._saved_env is None:
                os.environ.pop(SECRET_ENV, None)
            else:
                os.environ[SECRET_ENV] = self._saved_env
        self.addCleanup(_restore_env)
        providers_store.create_provider(
            conn, "ollama-home", "http://127.0.0.1:11434",
            models=["llama3", "qwen2.5"], enabled=True, secret_env="")
        providers_store.create_provider(
            conn, "example-remote", "https://api.example.com/v1",
            models=[], enabled=False,
            secret_env=SECRET_ENV)

    def call(self, query=None):
        request = Request(method="GET", path="/v1/providers", query=query or {})
        return router.handle(request, self.context)

    def test_list_envelope_and_fields(self):
        status, payload = self.call()
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        items = payload["data"]["items"]
        self.assertEqual(payload["data"]["total"], 2)
        self.assertEqual(len(items), 2)
        by_name = {item["name"]: item for item in items}
        home = by_name["ollama-home"]
        self.assertEqual(home["base_url"], "http://127.0.0.1:11434")
        self.assertEqual(home["models"], ["llama3", "qwen2.5"])
        self.assertTrue(home["enabled"])
        self.assertFalse(home["secret_set"])
        remote = by_name["example-remote"]
        self.assertFalse(remote["enabled"])
        self.assertEqual(remote["secret_env"], "MYAPI_PROVIDER__REMOTE_API_KEY")
        self.assertTrue(remote["secret_set"])
        for item in items:
            self.assertNotIn("secret", item)  # no secret VALUE ever

    def test_enabled_true_filter(self):
        status, payload = self.call(query={"enabled": "true"})
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual([item["name"] for item in items], ["ollama-home"])

    def test_enabled_false_filter(self):
        status, payload = self.call(query={"enabled": "false"})
        self.assertEqual(status, 200)
        items = payload["data"]["items"]
        self.assertEqual([item["name"] for item in items], ["example-remote"])

    def test_enabled_false_zero_value(self):
        status, payload = self.call(query={"enabled": "0"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["items"][0]["name"], "example-remote")

    def test_invalid_enabled_value_is_400(self):
        status, payload = self.call(query={"enabled": "maybe"})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")
        self.assertIn("enabled", payload["error"]["details"]["fields"])

    def test_duplicate_enabled_parameter_is_validation_error(self):
        status, payload = self.call(query={"enabled": ["true", "false"]})
        self.assertEqual(status, 400)
        self.assertEqual(payload["error"]["code"], "validation_error")
        self.assertEqual(payload["error"]["message"],
                         "duplicate query parameter")

    def test_single_enabled_parameter_still_filters(self):
        status, payload = self.call(query={"enabled": "true"})
        self.assertEqual(status, 200)
        self.assertEqual(payload["data"]["total"], 1)


if __name__ == "__main__":
    unittest.main()
