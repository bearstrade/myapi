"""Health endpoint: liveness plus DB reachability.

`db: ok` is proven by a real select from schema_version, not by
assuming the connection is fine; a degraded database is answered
honestly instead of a green liveness lie.
"""

import sqlite3

from config import VERSION


def handle_health(request, context, params=None) -> tuple:
    try:
        with context.db_lock:  # shared connection under ThreadingHTTPServer
            row = context.db.execute(
                "SELECT version FROM schema_version WHERE k = 1").fetchone()
        db_ok = row is not None and int(row[0]) >= 1
    except sqlite3.Error:
        db_ok = False
    return 200, {
        "status": "ok" if db_ok else "degraded",
        "version": VERSION,
        "db": "ok" if db_ok else "error",
    }
