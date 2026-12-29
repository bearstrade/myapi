"""Config resolution — defaults, env file, precedence."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import config


def clear_myapi_env():
    for name in [key for key in os.environ if key.startswith("MYAPI_")]:
        del os.environ[name]


class ConfigDefaultsTest(unittest.TestCase):
    def setUp(self):
        clear_myapi_env()

    def tearDown(self):
        clear_myapi_env()

    def test_defaults_with_clean_env(self):
        self.assertEqual(config.db_path(), str(config.DEFAULT_DB_PATH))
        self.assertEqual(config.host(), "127.0.0.1")
        self.assertEqual(config.port(), 8800)
        self.assertEqual(config.env_name(), "dev")
        self.assertFalse(config.debug_enabled())

    def test_db_default_anchored_to_project_root(self):
        # anchored to the module location, never to the cwd
        self.assertTrue(config.DEFAULT_DB_PATH.is_absolute())
        self.assertEqual(config.DEFAULT_DB_PATH.parent.name, "var")

    def test_process_env_values(self):
        os.environ["MYAPI_DB_PATH"] = "/tmp/somewhere.db"
        os.environ["MYAPI_HOST"] = "127.0.0.2"
        os.environ["MYAPI_PORT"] = "9100"
        os.environ["MYAPI_ENV"] = "stage"
        os.environ["MYAPI_DEBUG"] = "1"
        self.assertEqual(config.db_path(), "/tmp/somewhere.db")
        self.assertEqual(config.host(), "127.0.0.2")
        self.assertEqual(config.port(), 9100)
        self.assertEqual(config.env_name(), "stage")
        self.assertTrue(config.debug_enabled())

    def test_invalid_port_is_startup_error(self):
        os.environ["MYAPI_PORT"] = "not-a-number"
        with self.assertRaises(config.ConfigError):
            config.port()


class EnvFileTest(unittest.TestCase):
    def setUp(self):
        clear_myapi_env()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.env_file = Path(self._tmp.name) / "myapi.env"

    def tearDown(self):
        clear_myapi_env()

    def write(self, text):
        self.env_file.write_text(text, encoding="utf-8")

    def test_load_custom_file(self):
        custom_db = Path(self._tmp.name) / "custom.db"
        self.write("MYAPI_PORT=9111\n"
                   "MYAPI_DB_PATH=%s\n"
                   "# a comment line\n"
                   "\n"
                   "MYAPI_ENV=stage\n" % custom_db)
        resolved = config.resolve_env_file(str(self.env_file))
        self.assertEqual(resolved, self.env_file)
        loaded = config.load_env_file(resolved)
        self.assertEqual(loaded, 3)
        self.assertEqual(config.port(), 9111)
        self.assertEqual(config.env_name(), "stage")
        self.assertEqual(config.db_path(), str(custom_db))

    def test_missing_explicit_file_raises(self):
        with self.assertRaises(config.ConfigError):
            config.resolve_env_file(str(Path(self._tmp.name) / "nope.env"))

    def test_myapi_env_file_variable(self):
        self.write("MYAPI_PORT=9122\n")
        os.environ["MYAPI_ENV_FILE"] = str(self.env_file)
        resolved = config.resolve_env_file("")
        self.assertEqual(resolved, self.env_file)
        config.load_env_file(resolved)
        self.assertEqual(config.port(), 9122)

    def test_missing_myapi_env_file_variable_raises(self):
        os.environ["MYAPI_ENV_FILE"] = str(Path(self._tmp.name) / "gone.env")
        with self.assertRaises(config.ConfigError):
            config.resolve_env_file("")

    def test_no_file_and_no_variable_resolves_none(self):
        self.assertIsNone(config.resolve_env_file(""))

    def test_process_env_wins_over_file(self):
        os.environ["MYAPI_PORT"] = "9222"
        self.write("MYAPI_PORT=9111\n")
        config.load_env_file(self.env_file)
        self.assertEqual(config.port(), 9222)

    def test_malformed_line_raises(self):
        self.write("NOT A PAIR\n")
        with self.assertRaises(config.ConfigError):
            config.load_env_file(self.env_file)

    def test_quoted_value_is_unquoted(self):
        self.write('MYAPI_HOST="127.0.0.3"\n')
        config.load_env_file(self.env_file)
        self.assertEqual(config.host(), "127.0.0.3")


if __name__ == "__main__":
    unittest.main()
