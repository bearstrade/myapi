"""Users contour API handlers — the admin manages portal
users: create, list, password change, disable/enable, delete.

Envelope canon: {ok: true, data} / {ok: false, error}.
Passwords are accepted in the request body, hashed in storage, and
NEVER returned, echoed or logged: create answers the
user row only; errors never quote the password field value.

Delete gate ('only for disabled OR with keys moved to
archive'): an active user is deleted only with {"archive_keys": true},
which archives their live keys in the same transaction; usage facts
are kept either way (pin — see the report).
"""

from datetime import timedelta
from typing import Tuple

from ..http import (ApiError, log_event, parse_json_body, validation_error)
from services import login_guard
from storage import users as users_store


def _locked_until_iso(remaining_s: int):
    """ISO-8601 Z stamp of the moment the login lockout lifts (None
    when the user is not locked); derived from the login_guard
    remaining seconds so both fields always agree."""
    if remaining_s <= 0:
        return None
    from datetime import datetime, timezone
    moment = datetime.now(timezone.utc) + timedelta(seconds=remaining_s)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _public_row(user_or_dict) -> dict:
    """Wire row without password_hash (never leaves the server).

    last_seen is included ONLY when the column exists
    (migration v5): on an unmigrated database the rows
    answer null — graceful degradation, not an error. The check runs
    once per request list, outside the per-row loop.

    every row also carries the login_guard lockout state
    of the username (locked_until ISO or None + lock_remaining_s, 0 =
    free) so the admin UI can show and lift the block."""
    if isinstance(user_or_dict, dict):  # joined list row (storage)
        row = dict(user_or_dict)
    else:
        row = {
            "id": user_or_dict.id,
            "username": user_or_dict.username,
            "display_name": user_or_dict.display_name,
            "status": user_or_dict.status,
            "created_at": user_or_dict.created_at,
            "disabled_at": user_or_dict.disabled_at,
        }
    row.pop("password_hash", None)
    remaining = login_guard.user_lockout_remaining(row.get("username", ""))
    row["lock_remaining_s"] = remaining
    row["locked_until"] = _locked_until_iso(remaining)
    return row


def _last_seen_present(context) -> bool:
    """users.last_seen_at exists (v5)? Cached on the shared
    context per process: the PRAGMA costs one quick query. Callers run
    this OUTSIDE db_lock (plain Lock — no re-entrancy)."""
    cached = getattr(context, "_users_last_seen_column", None)
    if cached is None:
        with context.db_lock:
            columns = {r[1] for r in context.db.execute(
                "PRAGMA table_info(users)")}
        cached = "last_seen_at" in columns
        context._users_last_seen_column = cached
    return cached


def _not_found(user_id: str) -> ApiError:
    return ApiError("user not found: %s" % user_id,
                    code="not_found", http_status=404)


def handle_create(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/users {username, display_name?, password} -> 201."""
    body = parse_json_body(request.raw_body)
    fields = {}
    username = body.get("username")
    username_err = users_store.username_error(username)
    if username_err:
        fields["username"] = username_err
    password = body.get("password")
    password_err = users_store.password_error(password)
    if password_err:
        fields["password"] = password_err
    display_name = body.get("display_name")
    display_name_err = users_store.display_name_error(display_name)
    if display_name_err:
        fields["display_name"] = display_name_err
    if fields:
        raise validation_error(fields)

    with context.db_lock:
        try:
            user = users_store.create_user(context.db, username.strip(),
                                           display_name, password)
        except users_store.DuplicateUsernameError as err:
            raise ApiError(str(err), code="username_taken", http_status=409)
    # event carries id + username only — never the password
    log_event("user.create", "user", user.id, {"username": user.username})
    return 201, {"ok": True, "data": _public_row(user)}


def handle_list(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/users — all users + per-user key aggregates (JOIN).

    last_seen: the raw column is joined in ONLY when it
    exists (v5); otherwise every row answers null — the
    admin UI can render the column either way. The PRAGMA check runs
    BEFORE the db_lock take (the lock is a plain Lock, not RLock —
    re-acquiring from inside would deadlock).
    """
    column_present = _last_seen_present(context)
    with context.db_lock:
        if column_present:
            # the wire name is `last_seen`; the raw column
            # is last_seen_at (v5) — aliased right in SQL
            rows = context.db.execute(
                "SELECT u.id, u.username, u.display_name, u.status,"
                " u.created_at, u.disabled_at,"
                " u.last_seen_at AS last_seen,"
                " COUNT(k.id) AS keys_count,"
                " COALESCE(SUM(k.spent_in), 0) AS spent_in,"
                " COALESCE(SUM(k.spent_out), 0) AS spent_out"
                " FROM users u LEFT JOIN api_keys k ON k.user_id = u.id"
                " GROUP BY u.id ORDER BY u.created_at, u.id").fetchall()
            rows = [dict(row) for row in rows]
        else:
            rows = users_store.list_users_with_key_stats(context.db)
            for row in rows:
                row["last_seen"] = None
    return 200, {"ok": True, "data": {"items": [_public_row(r) for r in rows]}}


def handle_patch(request, context, params=None) -> Tuple[int, dict]:
    """PATCH /v1/users/{id} {"display_name":...} -> 200.

    The display name is the ONLY editable field: a string replaces it,
    null or "" clears it (stored as NULL). The key must be present in
    the body — a bare PATCH must not silently wipe the name; a wrong
    type/length answers 400 (users_store.display_name_error), an
    unknown id answers 404."""
    body = parse_json_body(request.raw_body)
    if "display_name" not in body:
        raise validation_error(
            {"display_name": "must be present (string or null)"})
    display_name = body.get("display_name")
    display_name_err = users_store.display_name_error(display_name)
    if display_name_err:
        raise validation_error({"display_name": display_name_err})
    user_id = params["id"] if params else ""
    with context.db_lock:
        user = users_store.update_display_name(context.db, user_id,
                                               display_name)
    if user is None:
        raise _not_found(user_id)
    log_event("user.update", "user", user.id, {"username": user.username})
    return 200, {"ok": True, "data": _public_row(user)}


def handle_password(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/users/{id}/password {new_password} -> 200 (admin set).

    the change bumps session_version (storage canon —
    outstanding portal cookies stop verifying at once) and lifts any
    login_guard lockout on the username, so the admin can immediately
    hand the user the new password even mid-lockout."""
    body = parse_json_body(request.raw_body)
    password = body.get("new_password")
    password_err = users_store.password_error(password)
    if password_err:
        raise validation_error({"new_password": password_err})
    with context.db_lock:
        user = users_store.set_password(context.db, params["id"], password)
    if user is None:
        raise _not_found(params["id"])
    login_guard.clear_user(user.username)
    log_event("user.password_set", "user", user.id,
              {"username": user.username})
    return 200, {"ok": True, "data": _public_row(user)}


def handle_disable(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/users/{id}/disable — portal access gate (keys untouched)."""
    with context.db_lock:
        user = users_store.set_status(context.db, params["id"], "disabled")
    if user is None:
        raise _not_found(params["id"])
    log_event("user.disable", "user", user.id, {"username": user.username})
    return 200, {"ok": True, "data": _public_row(user)}


def handle_enable(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/users/{id}/enable — back to the portal.

    the enable also lifts a login_guard lockout on the
    username (the admin explicitly returns this user to service)."""
    with context.db_lock:
        user = users_store.set_status(context.db, params["id"], "active")
    if user is None:
        raise _not_found(params["id"])
    login_guard.clear_user(user.username)
    log_event("user.enable", "user", user.id, {"username": user.username})
    return 200, {"ok": True, "data": _public_row(user)}


def handle_delete(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/users/{id}/delete — physical delete of the user row.

    Body: {"archive_keys": true} archives the user's live keys first
    (default false). A disabled user needs no flag; an active user with
    live keys and no flag -> 409. Facts are kept (pin)."""
    body = parse_json_body(request.raw_body)
    archive_keys = body.get("archive_keys", False)
    if not isinstance(archive_keys, bool):
        raise validation_error(
            {"archive_keys": "must be a boolean"})
    with context.db_lock:
        try:
            result = users_store.delete_user(context.db, params["id"],
                                             archive_keys=archive_keys)
        except users_store.UserHasLiveKeysError as err:
            raise ApiError(str(err), code="user_has_live_keys",
                           http_status=409)
    if result is None:
        raise _not_found(params["id"])
    log_event("user.delete", "user", result["id"],
              {"username": result["username"],
               "keys_archived": result["keys_archived"]})
    return 200, {"ok": True, "data": result}
