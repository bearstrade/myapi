"""Provider storage — CRUD, enabled flag, models JSON.

Fixtures use only FAKE env-variable names: no real
provider secret names, and no values anywhere.
"""

import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import db
from storage import providers

FIXTURE_SECRET_ENV = "MYAPI_PROVIDER__TEST_FIXTURE"


class ProvidersStorageTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.conn, _ = db.ensure_db(Path(self._tmp.name) / "test.db")
        self.addCleanup(self.conn.close)

    def test_create_defaults(self):
        provider = providers.create_provider(
            self.conn, "ollama-home", "http://127.0.0.1:11434/v1",
            secret_env=FIXTURE_SECRET_ENV)
        self.assertEqual(provider.enabled, 1)
        self.assertEqual(provider.models, [])
        self.assertEqual(provider.secret_env, FIXTURE_SECRET_ENV)

    def test_models_roundtrip_as_json(self):
        providers.create_provider(self.conn, "p1", "http://127.0.0.1:11434/v1",
                                  models=["llama3", "qwen2.5"])
        loaded = providers.find_provider(self.conn, "p1")
        self.assertEqual(loaded.models, ["llama3", "qwen2.5"])
        row = self.conn.execute(
            "SELECT models FROM providers WHERE name = 'p1'").fetchone()
        self.assertEqual(json.loads(row[0]), ["llama3", "qwen2.5"])

    def test_duplicate_name_rejected(self):
        providers.create_provider(self.conn, "p1", "http://a")
        with self.assertRaises(sqlite3.IntegrityError):
            providers.create_provider(self.conn, "p1", "http://b")

    def test_get_find_list(self):
        providers.create_provider(self.conn, "p1", "http://a")
        providers.create_provider(self.conn, "p2", "http://b")
        found = providers.find_provider(self.conn, "p1")
        self.assertIsNotNone(providers.get_provider(self.conn, found.id))
        self.assertIsNone(providers.find_provider(self.conn, "missing"))
        self.assertIsNone(providers.get_provider(self.conn, "missing"))
        self.assertEqual(len(providers.list_providers(self.conn)), 2)

    def test_set_enabled_and_partial_update(self):
        provider = providers.create_provider(self.conn, "p1", "http://a",
                                             models=["m"])
        disabled = providers.set_enabled(self.conn, provider.id, False)
        self.assertEqual(disabled.enabled, 0)
        updated = providers.update_provider(
            self.conn, provider.id, base_url="http://b", models=["m2"],
            secret_env="MYAPI_PROVIDER__OTHER_FIXTURE")
        self.assertEqual(updated.base_url, "http://b")
        self.assertEqual(updated.models, ["m2"])
        self.assertEqual(updated.secret_env, "MYAPI_PROVIDER__OTHER_FIXTURE")
        self.assertEqual(updated.name, "p1")  # untouched field stays

    def test_update_missing_returns_none(self):
        self.assertIsNone(
            providers.update_provider(self.conn, "missing", name="x"))


if __name__ == "__main__":
    unittest.main()
