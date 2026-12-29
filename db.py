"""SQLite storage core: connection + forward-only migrations.

The schema lives in MIGRATIONS — a list of (version, statements) applied
strictly forward. The applied version is stored in schema_version(k=1).
A database stamped with a NEWER version than this code supports is a
hard error: downgrades are forbidden (data is not silently
re-shaped or lost).

All SQL is parameterized; timestamps are UTC ISO-8601 strings (see
models.now_utc). No provider secrets are ever read or stored here
 — providers keep only the NAME of their env variable.
"""

import sqlite3
from pathlib import Path

SCHEMA_VERSION_DDL = """
CREATE TABLE IF NOT EXISTS schema_version (
    k       INTEGER PRIMARY KEY CHECK (k = 1),
    version INTEGER NOT NULL
)
"""

# v1 baseline: api_keys / providers / usage_log + indexes.
MIGRATION_V1 = (
    """CREATE TABLE IF NOT EXISTS api_keys (
        id          TEXT PRIMARY KEY,
        label       TEXT,
        secret_hash TEXT NOT NULL UNIQUE,
        status      TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'revoked', 'archived')),
        limit_in    INTEGER,
        limit_out   INTEGER,
        spent_in    INTEGER NOT NULL DEFAULT 0,
        spent_out   INTEGER NOT NULL DEFAULT 0,
        secret_mask TEXT,
        created_at  TEXT NOT NULL,
        revoked_at  TEXT,
        archived_at TEXT
    )""",
    """CREATE TABLE IF NOT EXISTS providers (
        id         TEXT PRIMARY KEY,
        name       TEXT NOT NULL UNIQUE,
        base_url   TEXT NOT NULL,
        models     TEXT NOT NULL DEFAULT '[]',
        enabled    INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        secret_env TEXT,
        created_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS usage_log (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        key_id      TEXT,
        provider_id TEXT,
        model       TEXT,
        tokens_in   INTEGER NOT NULL DEFAULT 0,
        tokens_out  INTEGER NOT NULL DEFAULT 0,
        cache_read  INTEGER NOT NULL DEFAULT 0,
        created_at  TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS ix_api_keys_secret_hash ON api_keys(secret_hash)",
    "CREATE INDEX IF NOT EXISTS ix_usage_log_key_time ON usage_log(key_id, created_at)",
    "CREATE INDEX IF NOT EXISTS ix_usage_log_provider ON usage_log(provider_id)",
)

# v2: portal users + key ownership + the frozen status.
#
# SQLite cannot alter a CHECK constraint in place, so api_keys is
# rebuilt: a new table with the widened status CHECK (active|frozen|
# revoked|archived) and the two new columns, rows copied over, old
# table dropped, rename back. The old data survives verbatim:
# forward-only, nothing is re-shaped or lost. The secret_hash
# index dies with the old table and is re-created, plus a new user_id
# index for the portal isolation filter.
#
# api_keys.user_id references users(id) with ON DELETE SET NULL: a
# user row is metadata and may be physically deleted (admin cleanup,
#), while keys and their statistics are kept — the key just
# loses its owner link (facts keep their key_id either way;
# pin on orphaned facts).
MIGRATION_V2 = (
    """CREATE TABLE users (
        id            TEXT PRIMARY KEY,
        username      TEXT NOT NULL UNIQUE,
        password_hash TEXT NOT NULL,
        display_name  TEXT,
        status        TEXT NOT NULL DEFAULT 'active'
                      CHECK (status IN ('active', 'disabled')),
        created_at    TEXT NOT NULL,
        disabled_at   TEXT
    )""",
    """CREATE TABLE api_keys_v2 (
        id          TEXT PRIMARY KEY,
        label       TEXT,
        secret_hash TEXT NOT NULL UNIQUE,
        status      TEXT NOT NULL DEFAULT 'active'
                    CHECK (status IN ('active', 'frozen', 'revoked',
                                      'archived')),
        limit_in    INTEGER,
        limit_out   INTEGER,
        spent_in    INTEGER NOT NULL DEFAULT 0,
        spent_out   INTEGER NOT NULL DEFAULT 0,
        secret_mask TEXT,
        created_at  TEXT NOT NULL,
        revoked_at  TEXT,
        archived_at TEXT,
        user_id     TEXT REFERENCES users(id) ON DELETE SET NULL,
        frozen_at   TEXT
    )""",
    """INSERT INTO api_keys_v2 (id, label, secret_hash, status, limit_in,
         limit_out, spent_in, spent_out, secret_mask, created_at,
         revoked_at, archived_at, user_id, frozen_at)
       SELECT id, label, secret_hash, status, limit_in, limit_out,
         spent_in, spent_out, secret_mask, created_at, revoked_at,
         archived_at, NULL, NULL
       FROM api_keys""",
    "DROP TABLE api_keys",
    "ALTER TABLE api_keys_v2 RENAME TO api_keys",
    "CREATE INDEX IF NOT EXISTS ix_api_keys_secret_hash ON api_keys(secret_hash)",
    "CREATE INDEX IF NOT EXISTS ix_api_keys_user ON api_keys(user_id)",
)

# v3: server-side key/value settings. The first key is
# i18n_enabled (the Russian localization admin flag). The
# table is intentionally generic (key TEXT PK, value TEXT): future UI
# settings reuse it without another migration; the /v1/settings/{key}
# API whitelists keys, so unknown rows are inert until code uses them.
MIGRATION_V3 = (
    """CREATE TABLE settings (
        key   TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )""",
    "INSERT INTO settings (key, value) VALUES ('i18n_enabled', '0')",
)

# v4: allowed-models contours.
#
# providers.allowed_models — the subset of `models` that may be
# assigned to keys (NULL is not used; json list, possibly empty).
# At migration time every existing provider gets allowed = models —
# the old behavior (everything listed is usable) survives as-is.
#
# api_keys.allowed_models — NULL means "no restriction": the key may
# use every allowed model of every enabled provider; an explicit json
# list restricts the key to exactly those models (exact names, as in
# the provider). Existing keys get NULL (unrestricted legacy canon).
MIGRATION_V4 = (
    "ALTER TABLE providers ADD COLUMN allowed_models TEXT"
    " NOT NULL DEFAULT '[]'",
    "UPDATE providers SET allowed_models = models",
    "ALTER TABLE api_keys ADD COLUMN allowed_models TEXT",
)

# v5: encrypted provider secrets + provider archive stamp
# + the users.last_seen_at column for the portal contour
# (created here, owned by the portal code).
#
# providers.secret_enc — the ciphertext of the provider secret as hex
# (format owned by services/secrets.py: nonce + xor-keystream + tag,
# keyed by MYAPI_SECRETS_KEY). Plaintext never lands in the DB
# NULL = no secret stored.
#
# providers.archived_at — the archive stamp (NULL = live). Archiving
# is enabled=0 plus this stamp: the row stays readable while off.
#
# users.last_seen_at — nullable portal activity stamp; the migration
# only creates the column (NULL for existing rows); the portal code
# writes and reads it.
MIGRATION_V5 = (
    "ALTER TABLE providers ADD COLUMN secret_enc TEXT",
    "ALTER TABLE providers ADD COLUMN archived_at TEXT",
    "ALTER TABLE users ADD COLUMN last_seen_at TEXT",
)

# v6: free-models filter flag for provider cards.
#
# providers.free_filter — 1 = the provider's model list is
# re-computed by price at every sync: only catalog entries with
# pricing.prompt == 0 AND pricing.completion == 0 survive (the
# OpenRouter free canon,: freeness is the PRICE, never the
# model name; -1 router sentinels are not free). New sync arrivals
# land in allowed_models too (auto-allow). DEFAULT 0:
# every existing provider keeps its exact opt-in behavior.
MIGRATION_V6 = (
    "ALTER TABLE providers ADD COLUMN free_filter INTEGER NOT NULL"
    " DEFAULT 0",
)

# v7: provider avatars.
#
# providers.avatar — NULL-able text: NULL = no avatar (the UI renders
# the name-initial fallback); a value is the public URL path of a
# stored file, canonically /avatars/providers/<id>.<ext> (files live
# under var/avatars/, the docker volume; see services/avatars.py).
# The avatar is NOT a secret; the upload endpoint sanitizes SVGs and
# enforces the size/type whitelist before anything is written.
MIGRATION_V7 = (
    "ALTER TABLE providers ADD COLUMN avatar TEXT",
)

# v8: portal session revocation counters.
#
# users.session_version — bumped by the admin contours on a password
# change and on a transition to "disabled": every portal session token
# carries the version it was signed with, and _require_user rejects a
# token whose version no longer matches the row (old cookies die at
# once instead of living out their 12h TTL).
#
# users.password_changed_at — the audit stamp of the last admin-set
# password change (NULL = never changed since creation).
MIGRATION_V8 = (
    "ALTER TABLE users ADD COLUMN session_version INTEGER NOT NULL"
    " DEFAULT 1",
    "ALTER TABLE users ADD COLUMN password_changed_at TEXT",
)

# The registry: append new versions strictly to the end, never edit old
# entries (forward-only; downgrade is rejected in migrate()).
MIGRATIONS = ((1, MIGRATION_V1), (2, MIGRATION_V2), (3, MIGRATION_V3),
              (4, MIGRATION_V4), (5, MIGRATION_V5), (6, MIGRATION_V6),
              (7, MIGRATION_V7), (8, MIGRATION_V8))


def connect(path) -> sqlite3.Connection:
    """Open a WAL connection with Row rows and foreign keys on.

    check_same_thread is off because the server runs
    ThreadingHTTPServer: one shared connection guarded by
    AppContext.db_lock (decision: single-conn-with-lock;
    connect-per-request is the fallback if contention ever shows).
    """
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def current_version(conn) -> int:
    """Applied schema version; 0 for a fresh (or empty) database."""
    row = conn.execute(
        "SELECT version FROM schema_version WHERE k = 1").fetchone()
    return int(row[0]) if row else 0


def migrate(conn) -> int:
    """Apply pending migrations forward; returns the resulting version.

    Re-running on an up-to-date database is a no-op (idempotent). A
    database newer than this code raises RuntimeError with a clear
    message instead of guessing.
    """
    conn.execute(SCHEMA_VERSION_DDL)
    version = current_version(conn)
    if version > len(MIGRATIONS):
        raise RuntimeError(
            "database schema version %d is newer than supported %d: "
            "downgrade is not supported" % (version, len(MIGRATIONS)))
    for expected_version, statements in MIGRATIONS:
        if expected_version <= version:
            continue
        with conn:  # one transaction per migration: all DDL or none
            for statement in statements:
                conn.execute(statement)
            conn.execute(
                "INSERT OR REPLACE INTO schema_version (k, version) "
                "VALUES (1, ?)", (expected_version,))
    return current_version(conn)


def ensure_db(path):
    """Open (creating if needed) the database and apply migrations.

    Returns (conn, created). `created` lets the caller log the fresh
    start (bonus: "fresh db created"); the parent directory
    is created on demand so a clean checkout works out of the box.
    """
    path = Path(path)
    created = not path.exists()
    if created:
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(path)
    migrate(conn)
    return conn, created
