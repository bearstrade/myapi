"""Usage storage: fact recording + period aggregates.

The proxy contour calls record_fact() in the same
transaction as the atomic conditional budget UPDATE; the skeleton only
lays the fact/aggregate groundwork. Aggregates sum raw counters;
"cache_read counts toward input" is applied by callers.

Aggregates filter via a condition list of fixed fragments with
parameterized values only — no string-glued SQL.
"""

import sqlite3
from typing import Optional

from models import UsageFact, now_utc


def record_fact(conn, fact: UsageFact) -> str:
    """Insert one usage fact; returns the stored UTC timestamp."""
    created_at = fact.created_at or now_utc()
    conn.execute(
        "INSERT INTO usage_log (key_id, provider_id, model, tokens_in,"
        " tokens_out, cache_read, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (fact.key_id, fact.provider_id, fact.model, fact.tokens_in,
         fact.tokens_out, fact.cache_read, created_at))
    conn.commit()
    return created_at


def aggregates(conn, key_id: Optional[str] = None,
               provider_id: Optional[str] = None,
               since: Optional[str] = None,
               until: Optional[str] = None) -> dict:
    """Totals over usage_log with optional filters.

    Timestamps are ISO-8601 UTC strings, so `since`/`until` compare
    lexicographically against created_at (inclusive bounds).
    """
    conditions = []
    params = []
    if key_id:
        conditions.append("key_id = ?")
        params.append(key_id)
    if provider_id:
        conditions.append("provider_id = ?")
        params.append(provider_id)
    if since:
        conditions.append("created_at >= ?")
        params.append(since)
    if until:
        conditions.append("created_at <= ?")
        params.append(until)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    row = conn.execute(
        "SELECT COUNT(*) AS facts,"
        " COALESCE(SUM(tokens_in), 0) AS tokens_in,"
        " COALESCE(SUM(tokens_out), 0) AS tokens_out,"
        " COALESCE(SUM(cache_read), 0) AS cache_read"
        " FROM usage_log" + where, params).fetchone()
    return dict(row)


def record_usage(conn, fact: UsageFact, spend: bool = True) -> dict:
    """Atomic accounting (p.7): conditional spend UPDATE +
    fact INSERT in ONE transaction.

    The fact row lands unconditionally; the spend UPDATE matches only
    the still-active key (`WHERE id = ? AND status = 'active'`) — a
    key revoked mid-flight leaves rowcount 0: the fact is kept, spent
    stays (the handler logs usage.spent_skipped). cache_read is
    expected to be INSIDE tokens_in (invariant) — never
    added on top here.

    Returns {"created_at", "spent_applied"}.
    """
    tokens_in = max(0, fact.tokens_in)
    tokens_out = max(0, fact.tokens_out)
    cache_read = max(0, fact.cache_read)
    created_at = fact.created_at or now_utc()
    spent_applied = False
    with conn:  # ONE transaction: spend + fact, all or nothing
        if spend:
            cursor = conn.execute(
                "UPDATE api_keys SET spent_in = spent_in + ?,"
                " spent_out = spent_out + ?"
                " WHERE id = ? AND status = 'active'",
                (tokens_in, tokens_out, fact.key_id))
            spent_applied = cursor.rowcount == 1
        conn.execute(
            "INSERT INTO usage_log (key_id, provider_id, model, tokens_in,"
            " tokens_out, cache_read, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?)",
            (fact.key_id, fact.provider_id, fact.model, tokens_in,
             tokens_out, cache_read, created_at))
    return {"created_at": created_at, "spent_applied": spent_applied}
