"""Usage export API: CSV/JSON download of the usage
facts that match the CURRENT Usage-page filters.

The selection is the /v1/usage one (same from/to/key_id/provider_id/
model filters, same JOIN labels) minus pagination: the whole filtered
set up to a hard ceiling of 10 000 rows; above it — 400
export_too_large with a hint to narrow the period (a giant export
would hold db_lock too long).

- CSV: RFC 4180 (quotes when needed, CRLF), UTF-8 with a BOM so Excel
  opens it with correct encoding; Content-Disposition: attachment.
- JSON: the standard {ok, data} envelope with items + totals over the
  filtered set (identical to /v1/usage totals) + generated_at +
  filters echo.
- format anything but csv|json -> 400 (duplicate query params are
  already rejected by query_get, the shared validation canon).
- Portal contour: GET /portal/usage/export?format=csv|json
  runs the same shape over the "own facts only" isolation filter — the
  session user's ownership JOIN is FORCED server-side (k.user_id = ?)
  BEFORE any query filter, so a foreign key_id in the query intersects
  with the user's own key set and can only narrow the result (the
  ownership wall). provider_id filters are ignored: the
  portal never sees provider identity.
"""

import csv
import io
import json
from datetime import datetime, timezone
from typing import Tuple

from ..http import (ApiError, RawResponse, query_get, valid_date_param,
                    validation_error)
from . import usage as usage_handler
from.portal import require_user  # the session gate

MAX_EXPORT_ROWS = 10_000
CSV_COLUMNS = ("created_at", "key_id", "key_label", "provider_id",
               "provider_name", "model", "tokens_in", "tokens_out",
               "cache_read")
_DAY_END_SUFFIX = usage_handler._DAY_END_SUFFIX


def _parse_filters(query: dict) -> dict:
    """Shared filter parsing: the /v1/usage subset (no pagination)."""
    fields = {}
    date_from = valid_date_param("from", query_get(query, "from"), fields)
    date_to = valid_date_param("to", query_get(query, "to"), fields)
    key_id = (query_get(query, "key_id") or "").strip() or None
    provider_id = (query_get(query, "provider_id") or "").strip() or None
    model = (query_get(query, "model") or "").strip() or None
    if fields:
        raise validation_error(fields)
    return {"from": date_from, "to": date_to, "key_id": key_id,
            "provider_id": provider_id, "model": model}


def _filtered_facts(context, filters: dict) -> Tuple[int, list, dict]:
    """The filtered set + totals + row count under one db_lock take."""
    conditions = []
    values = []
    if filters["from"]:
        conditions.append("u.created_at >= ?")
        values.append(filters["from"])
    if filters["to"]:
        conditions.append("u.created_at <= ?")
        values.append(filters["to"] + _DAY_END_SUFFIX)
    if filters["key_id"]:
        conditions.append("u.key_id = ?")
        values.append(filters["key_id"])
    if filters["provider_id"]:
        conditions.append("u.provider_id = ?")
        values.append(filters["provider_id"])
    if filters["model"]:
        conditions.append("u.model = ?")
        values.append(filters["model"])
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    with context.db_lock:
        totals_row = context.db.execute(
            "SELECT COUNT(*),"
            " COALESCE(SUM(u.tokens_in), 0),"
            " COALESCE(SUM(u.tokens_out), 0),"
            " COALESCE(SUM(u.cache_read), 0)"
            " FROM usage_log u" + where, values).fetchone()
        total, tokens_in, tokens_out, cache_read = totals_row
        if total > MAX_EXPORT_ROWS:
            raise ApiError(
                "export exceeds the %d-row ceiling; narrow the period or "
                "filters" % MAX_EXPORT_ROWS,
                code="export_too_large", http_status=400,
                details={"rows": total, "max": MAX_EXPORT_ROWS})
        item_rows = context.db.execute(
            "SELECT u.id, u.key_id, COALESCE(k.label, '') AS key_label,"
            " u.provider_id, COALESCE(p.name, '') AS provider_name,"
            " u.model, u.tokens_in, u.tokens_out, u.cache_read, u.created_at"
            " FROM usage_log u"
            " LEFT JOIN api_keys k ON k.id = u.key_id"
            " LEFT JOIN providers p ON p.id = u.provider_id"
            + where + " ORDER BY u.created_at DESC, u.id DESC",
            values).fetchall()
    totals = {"tokens_in": tokens_in, "tokens_out": tokens_out,
              "cache_read": cache_read, "requests": total}
    return total, [dict(row) for row in item_rows], totals


_CSV_FORMULA_CHARS = ("=", "+", "-", "@")  # DDE vectors


def _csv_cell(value) -> str:
    """Cell text with the Excel-formula guard: a leading =,+,-,@ is
    prefixed with an apostrophe so spreadsheets show it as text
    instead of executing it (plain cells and JSON stay untouched)."""
    if value is None:
        return ""
    text = str(value)
    if text.startswith(_CSV_FORMULA_CHARS):
        return "'" + text
    return text


def _build_csv(rows: list) -> bytes:
    """CSV body: BOM + header + CRLF lines (RFC 4180 minimal quoting)."""
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in rows:
        writer.writerow([_csv_cell(row.get(col)) for col in CSV_COLUMNS])
    return b"\xef\xbb\xbf" + out.getvalue().encode("utf-8")


def _stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d-%H%M")


def handle_export(request, context, params=None) -> Tuple[int, RawResponse]:
    """GET /v1/usage/export?format=csv|json — download the filtered set."""
    # TODO: GET /portal/usage/export — the same handler
    # shape with the session user's key set forced into key_id filtering
    # ("own facts only" isolation); implement as a
    # portal route reusing _filtered_facts.
    fmt = (query_get(request.query, "format") or "").strip().lower() or None
    if fmt not in ("csv", "json"):
        raise validation_error(
            {"format": "must be 'csv' or 'json'"})
    filters = _parse_filters(request.query)
    total, rows, totals = _filtered_facts(context, filters)

    if fmt == "csv":
        return 200, RawResponse(
            body=_build_csv(rows),
            content_type="text/csv; charset=utf-8",
            filename="myapi-usage-%s.csv" % _stamp(),
            headers={"X-Export-Rows": str(total)})

    # JSON download: the standard envelope as an attachment
    data = {"items": rows, "totals": totals,
            "generated_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "filters": {k: v for k, v in filters.items() if v}}
    body = json.dumps(
        {"ok": True, "data": data}, ensure_ascii=False).encode("utf-8")
    return 200, RawResponse(
        body=body,
        content_type="application/json; charset=utf-8",
        filename="myapi-usage-%s.json" % _stamp(),
        headers={"X-Export-Rows": str(total)})


# ── portal contour ───────────────────────────────────────────────────
# Everything below is the ONLY export.py surface the portal wave owns;
# the admin handler above stays untouched.

PORTAL_CSV_COLUMNS = ("created_at", "key_id", "key_label", "model",
                      "tokens_in", "tokens_out", "cache_read")


def _portal_facts(context, user_id: str, filters: dict) -> Tuple[int, list, dict]:
    """The session user's own facts + totals under one db_lock take.

    The ownership JOIN (k.user_id = ?) is welded into BOTH queries
    ahead of every optional condition: no query parameter can widen
    the set — a foreign key_id narrows the user's own (empty) result,
    exactly like /portal/usage (canon reused verbatim).
    """
    conditions = []
    values = [user_id]
    if filters["from"]:
        conditions.append("u.created_at >= ?")
        values.append(filters["from"])
    if filters["to"]:
        conditions.append("u.created_at <= ?")
        values.append(filters["to"] + _DAY_END_SUFFIX)
    if filters["key_id"]:
        # ANDs with ownership — a foreign id filters to nothing
        conditions.append("u.key_id = ?")
        values.append(filters["key_id"])
    if filters["model"]:
        conditions.append("u.model = ?")
        values.append(filters["model"])
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""

    with context.db_lock:
        totals_row = context.db.execute(
            "SELECT COUNT(*),"
            " COALESCE(SUM(u.tokens_in), 0),"
            " COALESCE(SUM(u.tokens_out), 0),"
            " COALESCE(SUM(u.cache_read), 0)"
            " FROM usage_log u"
            " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
            + where, values).fetchone()
        total, tokens_in, tokens_out, cache_read = totals_row
        if total > MAX_EXPORT_ROWS:
            raise ApiError(
                "export exceeds the %d-row ceiling; narrow the period or "
                "filters" % MAX_EXPORT_ROWS,
                code="export_too_large", http_status=400,
                details={"rows": total, "max": MAX_EXPORT_ROWS})
        item_rows = context.db.execute(
            "SELECT u.id, u.key_id, COALESCE(k.label, '') AS key_label,"
            " u.model, u.tokens_in, u.tokens_out, u.cache_read, u.created_at"
            " FROM usage_log u"
            " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
            + where + " ORDER BY u.created_at DESC, u.id DESC",
            values).fetchall()
    totals = {"tokens_in": tokens_in, "tokens_out": tokens_out,
              "cache_read": cache_read, "requests": total}
    return total, [dict(row) for row in item_rows], totals


def handle_portal_export(request, context, params=None) -> Tuple[int, RawResponse]:
    """GET /portal/usage/export?format=csv|json — the session user's
    own facts ONLY. Same CSV canon as the admin export
    (BOM + formula guard) but WITHOUT provider columns — providers are
    hidden from portal users (the /portal/usage shape)."""
    user = require_user(request, context)  # 401/403 without a session
    fmt = (query_get(request.query, "format") or "").strip().lower() or None
    if fmt not in ("csv", "json"):
        raise validation_error(
            {"format": "must be 'csv' or 'json'"})

    fields = {}
    date_from = valid_date_param("from", query_get(request.query, "from"),
                                 fields)
    date_to = valid_date_param("to", query_get(request.query, "to"), fields)
    key_id = (query_get(request.query, "key_id") or "").strip() or None
    model = (query_get(request.query, "model") or "").strip() or None
    if fields:
        raise validation_error(fields)
    filters = {"from": date_from, "to": date_to, "key_id": key_id,
               "model": model}

    total, rows, totals = _portal_facts(context, user.id, filters)

    if fmt == "csv":
        out = io.StringIO()
        writer = csv.writer(out, lineterminator="\r\n")
        writer.writerow(PORTAL_CSV_COLUMNS)
        for row in rows:
            writer.writerow([_csv_cell(row.get(col))
                             for col in PORTAL_CSV_COLUMNS])
        return 200, RawResponse(
            body=b"\xef\xbb\xbf" + out.getvalue().encode("utf-8"),
            content_type="text/csv; charset=utf-8",
            filename="myapi-portal-usage-%s.csv" % _stamp(),
            headers={"X-Export-Rows": str(total)})

    data = {"items": rows, "totals": totals,
            "generated_at": datetime.now(timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"),
            "filters": {k: v for k, v in filters.items() if v}}
    body = json.dumps(
        {"ok": True, "data": data}, ensure_ascii=False).encode("utf-8")
    return 200, RawResponse(
        body=body,
        content_type="application/json; charset=utf-8",
        filename="myapi-portal-usage-%s.json" % _stamp(),
        headers={"X-Export-Rows": str(total)})
