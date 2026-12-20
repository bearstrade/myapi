"""Server-side settings storage: the v3 `settings`
key/value table.

The first (and so far only) key is i18n_enabled — the admin flag that
turns the optional Russian localization on (EN is the base
language; ru exists only when the admin enables it). The table itself
is generic: future settings reuse it, and the /v1/settings/{key} API
whitelists keys so unknown rows stay inert.
"""

import sqlite3

I18N_KEY = "i18n_enabled"

# keys this code knows how to read/write; the API rejects anything
# else with 404 (a reserved namespace for future settings)
KNOWN_KEYS = (I18N_KEY,)


def get_flag(conn: sqlite3.Connection, key: str) -> bool:
    """A boolean settings flag; False for a missing/unknown row.

    Unknown keys default to False instead of raising: the caller (the
    i18n handlers) treats anything unrecognized as "off", while the
    PATCH side stays strict (only KNOWN_KEYS are writable).
    """
    if key not in KNOWN_KEYS:
        return False
    row = conn.execute(
        "SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return bool(row and str(row["value"]) == "1")


def set_flag(conn: sqlite3.Connection, key: str, value: bool) -> None:
    """Upsert a boolean flag ('1'/'0' storage form)."""
    conn.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, "1" if value else "0"))
    conn.commit()
