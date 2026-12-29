"""Usage showcase API: filtered facts + totals + the daily
aggregate that feeds the UI chart.

- Filters: from/to (ISO date YYYY-MM-DD, inclusive), key_id,
  provider_id, model (exact), limit/offset pagination
  (default 50, ceiling 500).
- totals are computed over the FILTERED set BEFORE pagination.
- group_by=day adds `days` — only days that actually have facts;
  the chart renders gaps honestly (no zero-filled days).
- key_label/provider_name come from JOINs; all SQL is parameterized.
"""

import sqlite3
from typing import Optional, Tuple

from ..http import (ApiError, bound_int_param, query_get, valid_date_param,
                    validation_error)

DEFAULT_LIMIT = 50
MAX_LIMIT = 500
_DAY_END_SUFFIX = "T23:59:59Z"


def handle_list(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/usage — the statistics showcase for the UI."""
    query = request.query
    fields = {}
    date_from = valid_date_param("from", query_get(query, "from"), fields)
    date_to = valid_date_param("to", query_get(query, "to"), fields)
    key_id = (query_get(query, "key_id") or "").strip() or None
    provider_id = (query_get(query, "provider_id") or "").strip() or None
    model = (query_get(query, "model") or "").strip() or None
    limit = bound_int_param("limit", query_get(query, "limit"),
                            DEFAULT_LIMIT, 1, MAX_LIMIT, fields)
    offset = bound_int_param("offset", query_get(query, "offset"), 0, 0,
                             10 ** 12, fields)
    group_by = (query_get(query, "group_by") or "").strip().lower()
    if group_by not in ("", "day"):
        fields["group_by"] = "must be 'day'"
    if fields:
        raise validation_error(fields)

    conditions = []
    values = []
    if date_from:
        conditions.append("u.created_at >= ?")
        values.append(date_from)
    if date_to:
        # stored timestamps are …THH:MM:SSZ; include the whole `to` day
        conditions.append("u.created_at <= ?")
        values.append(date_to + _DAY_END_SUFFIX)
    if key_id:
        conditions.append("u.key_id = ?")
        values.append(key_id)
    if provider_id:
        conditions.append("u.provider_id = ?")
        values.append(provider_id)
    if model:
        conditions.append("u.model = ?")
        values.append(model)
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    with context.db_lock:
        totals_row = context.db.execute(
            "SELECT COUNT(*),"
            " COALESCE(SUM(u.tokens_in), 0),"
            " COALESCE(SUM(u.tokens_out), 0),"
            " COALESCE(SUM(u.cache_read), 0)"
            " FROM usage_log u" + where, values).fetchone()
        total, tokens_in, tokens_out, cache_read = totals_row

        item_rows = context.db.execute(
            "SELECT u.id, u.key_id, COALESCE(k.label, '') AS key_label,"
            " u.provider_id, COALESCE(p.name, '') AS provider_name,"
            " u.model, u.tokens_in, u.tokens_out, u.cache_read, u.created_at"
            " FROM usage_log u"
            " LEFT JOIN api_keys k ON k.id = u.key_id"
            " LEFT JOIN providers p ON p.id = u.provider_id"
            + where + " ORDER BY u.created_at DESC, u.id DESC LIMIT ? OFFSET ?",
            values + [limit, offset]).fetchall()

        day_rows = []
        if group_by == "day":
            day_rows = context.db.execute(
                "SELECT substr(u.created_at, 1, 10) AS day,"
                " COALESCE(SUM(u.tokens_in), 0),"
                " COALESCE(SUM(u.tokens_out), 0), COUNT(*)"
                " FROM usage_log u" + where +
                " GROUP BY day ORDER BY day", values).fetchall()

    data = {
        "items": [dict(row) for row in item_rows],
        "total": total,
        "totals": {"tokens_in": tokens_in, "tokens_out": tokens_out,
                   "cache_read": cache_read, "requests": total},
        "limit": limit,
        "offset": offset,
    }
    if group_by == "day":
        data["days"] = [{"date": row[0], "tokens_in": row[1],
                         "tokens_out": row[2], "requests": row[3]}
                        for row in day_rows]
    return 200, {"ok": True, "data": data}
