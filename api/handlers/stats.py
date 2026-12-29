"""Dashboard summary API: windowed usage counters plus
key/provider counts straight from the DB.

Provider liveness is NOT probed here (no upstream pings in MVP) — the
dashboard shows enabled/disabled counts, and the latency column of the
mock is intentionally absent.

 adds users_online: portal users seen in the last 5 minutes
(users.last_seen_at is written by the portal contour, throttled).
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Tuple


def _window(conn: sqlite3.Connection, since_day: str) -> dict:
    row = conn.execute(
        "SELECT COALESCE(SUM(tokens_in), 0),"
        " COALESCE(SUM(tokens_out), 0), COUNT(*)"
        " FROM usage_log WHERE created_at >= ?", (since_day,)).fetchone()
    return {"tokens_in": row[0], "tokens_out": row[1], "requests": row[2]}


def handle_summary(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/stats/summary — the Dashboard stat cards feed."""
    now = datetime.now(timezone.utc)
    day = lambda offset: (now - timedelta(days=offset)).strftime("%Y-%m-%d")

    with context.db_lock:
        today = _window(context.db, day(0))
        days7 = _window(context.db, day(6))
        days30 = _window(context.db, day(29))
        cache30 = context.db.execute(
            "SELECT COALESCE(SUM(cache_read), 0) FROM usage_log"
            " WHERE created_at >= ?", (day(29),)).fetchone()[0]
        keys_active = context.db.execute(
            "SELECT COUNT(*) FROM api_keys WHERE status = 'active'"
        ).fetchone()[0]
        keys_total = context.db.execute(
            "SELECT COUNT(*) FROM api_keys").fetchone()[0]
        providers_enabled = context.db.execute(
            "SELECT COUNT(*) FROM providers WHERE enabled = 1").fetchone()[0]
        providers_disabled = context.db.execute(
            "SELECT COUNT(*) FROM providers WHERE enabled = 0").fetchone()[0]
        # users_online runs INSIDE this same db_lock take — the lock is
        # NOT reentrant, so the count must not re-acquire it (see
        # _users_online below)
        users_online = _users_online(context)

    return 200, {"ok": True, "data": {
        "date_today": day(0),
        "today": today,
        "days7": days7,
        "days30": days30,
        "cache_read_30d": cache30,
        "keys": {"active": keys_active, "total": keys_total},
        "providers": {"enabled": providers_enabled,
                      "disabled": providers_disabled},
        # portal users seen in the last 5 minutes (0 until
        # the last_seen_at column lands with migration v5)
        "users_online": users_online,
    }}


def _users_online(context) -> int:
    """users_online — the caller MUST already hold context.db_lock
    (handle_summary does): this helper runs its query WITHOUT
    re-acquiring the lock, which would deadlock (plain Lock, not
    RLock). The graceful no-column fallback is canon-identical to
    api/handlers/portal.py:count_users_online."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(
        seconds=300)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        return context.db.execute(
            "SELECT COUNT(*) FROM users"
            " WHERE last_seen_at IS NOT NULL AND last_seen_at >= ?",
            (cutoff,)).fetchone()[0]
    except Exception:
        return 0  # pre-v5 database: honest zero, no 500
