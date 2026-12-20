"""Configuration resolution for myapi.

All settings come from MYAPI_* variables with local defaults. The env
file (myapi.env) is loaded ONLY when explicitly requested: via the
--env CLI flag or the MYAPI_ENV_FILE variable. There is NO cwd
auto-pickup (a hard lesson: silent dev/stage config drift).

Provider secrets are referenced BY NAME in the DB (secret_env); their
values never enter the DB, code or logs.
"""

import os
from pathlib import Path

VERSION = "0.5.0"

PROJECT_ROOT = Path(__file__).resolve().parent
DEFAULT_DB_PATH = PROJECT_ROOT / "var" / "myapi.db"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8800
DEFAULT_ENV_NAME = "dev"


class ConfigError(Exception):
    """Invalid explicit configuration: fail fast at startup."""


def db_path() -> str:
    """SQLite path from MYAPI_DB_PATH (default <project>/var/myapi.db).

    The default is anchored to the project root via __file__, not to
    the current working directory, so the storage stays inside the
    project even when the server is started from elsewhere.
    """
    return os.environ.get("MYAPI_DB_PATH") or str(DEFAULT_DB_PATH)


def host() -> str:
    """Bind host from MYAPI_HOST (default 127.0.0.1: single tenant,
    local-only launch)."""
    return os.environ.get("MYAPI_HOST") or DEFAULT_HOST


def port() -> int:
    """Port from MYAPI_PORT (default 8800). A non-integer value is a
    startup error, not a silent fallback."""
    raw = (os.environ.get("MYAPI_PORT") or "").strip()
    if not raw:
        return DEFAULT_PORT
    try:
        return int(raw)
    except ValueError:
        raise ConfigError("MYAPI_PORT=%r is not an integer" % raw)


def env_name() -> str:
    """Environment name from MYAPI_ENV (default dev)."""
    return (os.environ.get("MYAPI_ENV") or DEFAULT_ENV_NAME).strip().lower() \
        or DEFAULT_ENV_NAME


def debug_enabled() -> bool:
    """Debug flag from MYAPI_DEBUG (1 = on, anything else = off)."""
    return (os.environ.get("MYAPI_DEBUG") or "0").strip() == "1"


DEFAULT_FREE_SYNC_INTERVAL_S = 21600  #: 6 hours


def free_sync_interval() -> float:
    """Free-models background sync period from MYAPI_FREE_SYNC_INTERVAL
    (seconds; default 21600 = 6h, 0 = disabled). A negative or
    non-integer value is a startup error, not a silent fallback."""
    raw = (os.environ.get("MYAPI_FREE_SYNC_INTERVAL") or "").strip()
    if not raw:
        return float(DEFAULT_FREE_SYNC_INTERVAL_S)
    try:
        value = int(raw)
    except ValueError:
        raise ConfigError("MYAPI_FREE_SYNC_INTERVAL=%r is not an integer"
                          % raw)
    if value < 0:
        raise ConfigError("MYAPI_FREE_SYNC_INTERVAL=%r is negative"
                          % raw)
    return float(value)


def resolve_env_file(explicit_path: str = ""):
    """Path of the env file to load, or None (canon).

    Priority: --env CLI flag, then the MYAPI_ENV_FILE variable. An
    explicitly named but missing file is a hard error (the operator
    asked for it — silent skip would hide typos). No flag and no
    variable -> None: built-in defaults and process env apply.
    """
    if explicit_path:
        path = Path(explicit_path).expanduser()
        if not path.is_file():
            raise ConfigError("env file not found: %s" % path)
        return path
    raw = (os.environ.get("MYAPI_ENV_FILE") or "").strip()
    if raw:
        path = Path(raw).expanduser()
        if not path.is_file():
            raise ConfigError("MYAPI_ENV_FILE points to a missing file: %s" % path)
        return path
    return None


def load_env_file(path) -> int:
    """Load KEY=VALUE pairs from `path` into os.environ; returns count.

    Existing process variables WIN over file values (setdefault): the
    file fills only what the environment does not already provide, so
    an operator can override a single value per invocation without
    editing the file. Blank lines and #-comments are skipped; a
    malformed line is a hard error (silent misconfiguration is worse
    than a crash at startup).
    """
    loaded = 0
    with open(path, "r", encoding="utf-8") as handle:
        for number, line in enumerate(handle, start=1):
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            if "=" not in text:
                raise ConfigError(
                    "%s:%d: expected KEY=VALUE, got %r" % (path, number, text))
            key, _, value = text.partition("=")
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            if not key or key[0].isdigit() or not key.replace("_", "a").isalnum():
                raise ConfigError(
                    "%s:%d: invalid variable name %r" % (path, number, key))
            os.environ.setdefault(key, value)
            loaded += 1
    return loaded
