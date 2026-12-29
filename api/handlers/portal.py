"""Portal contour API handlers — the read-only user view.

Session canon: POST /portal/login verifies username+password (pbkdf2
in storage/users.py) and sets the `myapi_session` cookie (HttpOnly,
SameSite=Strict, HMAC-signed user_id+exp, 12h — services/sessions.py).
Every /portal/me|keys|usage call re-verifies the session SERVER-SIDE
and re-checks that the user row is still active, so a disable or
delete cuts access immediately, not at cookie expiry.

Isolation is enforced by the SERVER, not the client: /portal/keys and
/portal/usage always join/filter on `api_keys.user_id = session.user`
on top of whatever query parameters arrived — a foreign key_id in the
query can only narrow the requester's own (empty) result, never leak
someone else's facts. Provider identity is NOT exposed to
the portal user (providers are hidden from users), so the
usage rows carry model/key fields only.

Errors: 401 unauthorized (no/invalid/expired session, unknown user,
a session whose version no longer matches the user row),
403 user_disabled, 401 invalid_credentials (login — uniform answer,
no user enumeration). Login brute-force throttling arrives with the
login_guard contour (429 login_rate_limited with
Retry-After, per-IP/per-username failed-attempt windows).

Usability additions on top: /portal/summary (the My keys
preview card), /portal/playground (the "Try your key" server-side
call — the secret NEVER reaches the browser) and last-seen tracking
(users.last_seen_at, written at most every 30s per user; the column
itself arrives with migration v5 — every
read/write here is graceful without it).
"""

from typing import Optional, Tuple

from ..errors import secret_integrity_error, secrets_key_error
from ..http import (ApiError, RawResponse, bound_int_param, json_bytes,
                    log_event, log_warning, parse_json_body, query_get,
                    valid_date_param, validation_error)
from services import login_guard
from services import secrets as secrets_service
from services import sessions
from storage import keys as keys_store
from storage import users as users_store
from .keys import public_row

DEFAULT_LIMIT = 50
MAX_LIMIT = 500
_DAY_END_SUFFIX = "T23:59:59Z"


# ── response helpers ─────────────────────────────────────────────────
def _json_with_headers(status: int, payload: dict,
                       headers: Optional[dict] = None) -> Tuple[int, RawResponse]:
    """Envelope bytes with extra headers (Set-Cookie) + API no-store."""
    all_headers = {"Cache-Control": "no-store"}
    if headers:
        all_headers.update(headers)
    return status, RawResponse(body=json_bytes(payload),
                               content_type="application/json; charset=utf-8",
                               headers=all_headers)


def _session_secret(context) -> str:
    """Signing secret: context value wins, else env, else ephemeral
    (resolved once and cached on the shared context)."""
    secret = getattr(context, "session_secret", "")
    if not secret:
        secret = sessions.resolve_secret("")
        context.session_secret = secret
    return secret


# ── last-seen ────────────────────────────────────────────────────────
LAST_SEEN_WRITE_INTERVAL_S = 30  # throttle: one DB write per 30s/user
LAST_SEEN_ONLINE_WINDOW_S = 300  # "online" = seen in the last 5 minutes

# in-memory throttle stamps: user_id -> monotonic seconds of the last
# write. Process-local by design (one server process); a
# restart forgets the stamps and the next request simply writes again.
_last_seen_stamps: dict = {}
_last_seen_lock = __import__("threading").Lock()


def touch_last_seen(context, user_id: str) -> None:
    """Update users.last_seen_at at most once per 30s per user.

    GRACEFUL on the column: it is created by migration v5 —
    on a database without it the UPDATE raises
    OperationalError and is swallowed (a missing column must not break
    the portal request itself); users_online/last_seen simply answer
    null until the migration lands.
    """
    import time as _time
    now = _time.monotonic()
    with _last_seen_lock:
        previous = _last_seen_stamps.get(user_id, 0.0)
        if now - previous < LAST_SEEN_WRITE_INTERVAL_S:
            return
        _last_seen_stamps[user_id] = now
    try:
        with context.db_lock:
            context.db.execute(
                "UPDATE users SET last_seen_at = ? WHERE id = ?",
                (users_store.now_utc(), user_id))
            context.db.commit()
    except Exception as exc:  # OperationalError until v5 lands
        log_warning("last_seen update skipped (column missing?): %s" % exc)
        with _last_seen_lock:
            _last_seen_stamps.pop(user_id, None)  # retry on next request


def _parse_iso_utc(stamp: Optional[str]) -> Optional[float]:
    """ISO-8601 Z string -> epoch seconds (None for malformed/empty)."""
    if not stamp:
        return None
    try:
        from datetime import datetime, timezone
        return datetime.strptime(
            stamp, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc).timestamp()
    except ValueError:
        return None


def count_users_online(context) -> int:
    """Users whose last_seen_at is within the 5-minute window.

    GRACEFUL without the v5 column: OperationalError -> 0
    with a single warning; the summary keeps its old shape.
    """
    import time as _time
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(
        seconds=LAST_SEEN_ONLINE_WINDOW_S)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with context.db_lock:
            return context.db.execute(
                "SELECT COUNT(*) FROM users"
                " WHERE last_seen_at IS NOT NULL AND last_seen_at >= ?",
                (cutoff,)).fetchone()[0]
    except Exception as exc:
        log_warning("users_online unavailable (column missing?): %s" % exc)
        return 0


def has_last_seen_column(context) -> bool:
    """True when users.last_seen_at exists (v5) — callers use
    this to answer null gracefully on an unmigrated database."""
    with context.db_lock:
        columns = {row[1] for row in context.db.execute(
            "PRAGMA table_info(users)")}
    return "last_seen_at" in columns


# ── session gate ─────────────────────────────────────────────────────
def _session_version_present(context) -> bool:
    """users.session_version exists (v8)? Cached on the
    shared context per process like the last-seen check: one quick
    PRAGMA. Callers run this OUTSIDE db_lock (plain Lock — no
    re-entrancy). On a database not yet migrated the version gate is
    skipped (pre-v8 tokens keep working until the migration lands)."""
    cached = getattr(context, "_portal_session_version_column", None)
    if cached is None:
        with context.db_lock:
            columns = {r[1] for r in context.db.execute(
                "PRAGMA table_info(users)")}
        cached = "session_version" in columns
        context._portal_session_version_column = cached
    return cached


def _require_user(request, context):
    """Valid session + existing, active user — or 401/403. The user row
    is re-loaded on every call: disabling/deleting a user cuts portal
    access at once. Every successful gate also refreshes
    last_seen (throttled to one write per 30s per user).

    the token's session_version must still match the user
    row — a password change or disable (both bump the counter, storage
    canon) kills every outstanding cookie at once instead of letting
    them live out the 12h TTL. The status gate stays AHEAD of the
    version gate so a disabled user keeps the honest 403 user_disabled
    (the pinned answer); a stale cookie for an active user gets the
    uniform 401 unauthorized."""
    token = sessions.token_from_cookie_header(
        request.header("cookie"))
    verified = (sessions.verify_session(token, _session_secret(context))
                if token else None)
    if not verified:
        raise ApiError("portal session required", code="unauthorized",
                       http_status=401)
    user_id, token_version = verified
    with context.db_lock:
        user = users_store.get_user(context.db, user_id)
    if user is None:
        raise ApiError("portal session required", code="unauthorized",
                       http_status=401)
    if user.status != "active":
        raise ApiError("user is disabled", code="user_disabled",
                       http_status=403)
    if _session_version_present(context) \
            and token_version != getattr(user, "session_version", 1):
        # signed before the counter moved (password change / disable):
        # the session is revoked, same uniform 401 as a bad token
        raise ApiError("portal session required", code="unauthorized",
                       http_status=401)
    touch_last_seen(context, user.id)
    return user


#: public alias for the session gate — the portal export handler
#: reuses it; a plain alias keeps the underscore canon internal.
require_user = _require_user


# ── login / logout ───────────────────────────────────────────────────
def handle_login(request, context, params=None) -> Tuple[int, object]:
    """POST /portal/login {username, password} -> 200 + session cookie.

    The uniform 401 for unknown user AND bad password prevents username
    probing; a disabled (but otherwise valid) account answers 403 so
    the operator's message can point at the admin.

    every attempt passes the login_guard rate gate FIRST
    (per-IP / per-username failed-attempt windows — a locked request
    returns 429 login_rate_limited with Retry-After and never reaches
    the pbkdf2 cost); a wrong username/password is recorded as a
    failure; a success wipes the counters. The session token carries
    the row's session_version, and the cookie gains Secure when the
    request provably arrived over HTTPS (loopback + X-Forwarded-Proto
    — the login_guard trusted-proxy canon)."""
    body = parse_json_body(request.raw_body)
    fields = {}
    username = body.get("username")
    password = body.get("password")
    if not isinstance(username, str) or not username.strip():
        fields["username"] = "must be a non-empty string"
    if not isinstance(password, str) or not password:
        fields["password"] = "must be a non-empty string"
    if fields:
        raise validation_error(fields)

    username = username.strip()
    client_ip = login_guard.real_client_ip(request)
    retry_after = login_guard.check_allowed(client_ip, username)
    if retry_after is not None:
        log_event("portal.login_rate_limited", "user", "-",
                  {"username": username, "ip": client_ip,
                   "retry_after": retry_after})
        error = ApiError(
            "too many login attempts; try again in %d seconds"
            % retry_after, code="login_rate_limited", http_status=429,
            details={"retry_after": retry_after})
        return _json_with_headers(
            429, {"ok": False, "error": error.to_dict()},
            {"Retry-After": str(retry_after)})

    with context.db_lock:
        user = users_store.get_user_by_username(context.db, username)
    # pbkdf2 (120k iters) runs OUTSIDE the db lock on purpose: a slow
    # hash must not stall every other request on the shared connection
    if user is None or not users_store.verify_password(
            user.password_hash, password):
        login_guard.record_failure(client_ip, username)
        # the event names the attempt, NEVER the password
        log_event("portal.login_failed", "user", "-",
                  {"username": username, "ip": client_ip})
        raise ApiError("invalid username or password",
                       code="invalid_credentials", http_status=401)
    if user.status != "active":
        raise ApiError("user is disabled", code="user_disabled",
                       http_status=403)

    login_guard.record_success(client_ip, user.username)
    secure = login_guard.is_https_request(request)
    token = sessions.sign(user.id, _session_secret(context),
                          session_version=getattr(user, "session_version", 1))
    log_event("portal.login", "user", user.id, {"username": user.username})
    return _json_with_headers(
        200, {"ok": True, "data": {"username": user.username,
                                   "display_name": user.display_name}},
        {"Set-Cookie": sessions.cookie_value(token, secure=secure)})


def handle_logout(request, context, params=None) -> Tuple[int, object]:
    """POST /portal/logout -> 200 + the cookie is expired. Idempotent:
    a stale or absent session still clears the cookie (200). The clear
    cookie mirrors the login cookie's Secure flag."""
    return _json_with_headers(
        200, {"ok": True, "data": {"logged_out": True}},
        {"Set-Cookie": sessions.clear_cookie_value(
            secure=login_guard.is_https_request(request))})


# ── read-only user views ─────────────────────────────────────────────
def handle_me(request, context, params=None) -> Tuple[int, dict]:
    """GET /portal/me — the signed-in user's own identity."""
    user = _require_user(request, context)
    return 200, {"ok": True, "data": {"username": user.username,
                                      "display_name": user.display_name,
                                      "status": user.status}}


def handle_keys(request, context, params=None) -> Tuple[int, dict]:
    """GET /portal/keys — ONLY the session user's keys, all statuses
    (frozen included), no secrets and no hashes."""
    user = _require_user(request, context)
    with context.db_lock:
        keys = keys_store.list_keys_by_user(context.db, user.id)
    return 200, {"ok": True, "data": {
        "items": [public_row(key, detail=True) for key in keys]}}


def handle_usage(request, context, params=None) -> Tuple[int, dict]:
    """GET /portal/usage — usage facts of the session user's keys ONLY.

    The ownership condition (api_keys.user_id = session user) is applied
    server-side on top of every query parameter: a foreign key_id simply
    intersects with an empty key set. Provider columns are omitted —
    providers are hidden from portal users."""
    user = _require_user(request, context)
    query = request.query
    fields = {}
    date_from = valid_date_param("from", query_get(query, "from"), fields)
    date_to = valid_date_param("to", query_get(query, "to"), fields)
    key_id = (query_get(query, "key_id") or "").strip() or None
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

    # the first placeholder of every query below sits in the JOIN ON
    # (k.user_id = ?) — the server-side ownership wall;
    # optional filters stack after it
    conditions = []
    values = [user.id]
    if date_from:
        conditions.append("u.created_at >= ?")
        values.append(date_from)
    if date_to:
        # stored timestamps are …THH:MM:SSZ; include the whole `to` day
        conditions.append("u.created_at <= ?")
        values.append(date_to + _DAY_END_SUFFIX)
    if key_id:
        # the caller's filter ANDs with ownership — foreign ids filter
        # the result down to nothing, they never widen it
        conditions.append("u.key_id = ?")
        values.append(key_id)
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
            " FROM usage_log u"
            " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
            + where, values).fetchone()
        total, tokens_in, tokens_out, cache_read = totals_row

        item_rows = context.db.execute(
            "SELECT u.id, u.key_id, COALESCE(k.label, '') AS key_label,"
            " u.model, u.tokens_in, u.tokens_out, u.cache_read, u.created_at"
            " FROM usage_log u"
            " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
            + where + " ORDER BY u.created_at DESC, u.id DESC"
            " LIMIT ? OFFSET ?", values + [limit, offset]).fetchall()

        day_rows = []
        if group_by == "day":
            day_rows = context.db.execute(
                "SELECT substr(u.created_at, 1, 10) AS day,"
                " COALESCE(SUM(u.tokens_in), 0),"
                " COALESCE(SUM(u.tokens_out), 0), COUNT(*)"
                " FROM usage_log u"
                " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
                + where + " GROUP BY day ORDER BY day", values).fetchall()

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


# ── summary card ─────────────────────────────────────────────────────
def handle_summary(request, context, params=None) -> Tuple[int, dict]:
    """GET /portal/summary — the My keys preview card feed: this
    month's own in/out tokens, per-limit progress across the user's
    own keys and the frozen count. Own data only (the ownership JOIN,
    same wall as /portal/usage)."""
    user = _require_user(request, context)
    with context.db_lock:
        keys = keys_store.list_keys_by_user(context.db, user.id)
        month_prefix = users_store.now_utc()[:7]  # YYYY-MM
        totals = context.db.execute(
            "SELECT COALESCE(SUM(u.tokens_in), 0),"
            " COALESCE(SUM(u.tokens_out), 0)"
            " FROM usage_log u"
            " JOIN api_keys k ON k.id = u.key_id AND k.user_id = ?"
            " WHERE u.created_at >= ?", (user.id, month_prefix)).fetchone()
    month_in, month_out = totals

    limits = []
    for key in keys:
        for side, limit, spent in (("in", key.limit_in, key.spent_in),
                                   ("out", key.limit_out, key.spent_out)):
            if limit is not None:
                limits.append({"key_id": key.id, "label": key.label,
                               "side": side, "limit": limit,
                               "spent": min(spent, limit)})
    frozen = [key.id for key in keys if key.status == "frozen"]
    return 200, {"ok": True, "data": {
        "month": {"tokens_in": month_in, "tokens_out": month_out},
        "month_prefix": month_prefix,
        "limits": limits,
        "keys_total": len(keys),
        "frozen_keys": frozen,
    }}


# ── playground ───────────────────────────────────────────────────────
PLAYGROUND_MAX_TOKENS = 64
PLAYGROUND_READ_TIMEOUT_S = 30
PLAYGROUND_PROMPT_MAX_CHARS = 2000
PLAYGROUND_RATE_INTERVAL_S = 5  # 1 request per 5s per user (in-memory)

# user_id -> monotonic stamp of the last playground call
_playground_stamps: dict = {}
_playground_lock = __import__("threading").Lock()


def _playground_rate_limited(user_id: str) -> bool:
    """True when the user fired a playground request in the last 5s."""
    import time as _time
    now = _time.monotonic()
    with _playground_lock:
        previous = _playground_stamps.get(user_id, 0.0)
        if now - previous < PLAYGROUND_RATE_INTERVAL_S:
            return True
        _playground_stamps[user_id] = now
        return False


def _playground_pick_key_and_provider(context, user, model: str):
    """Resolve (key, provider) for the playground call SERVER-SIDE.

    Key rule: the FIRST of the user's ACTIVE keys whose
    allowed_models permits `model` — frozen/revoked/archived keys are
    never picked. Provider rule: the enabled provider serving `model`
    (both in `models` and in `allowed_models`, the resolve
    canon). Returns (key, provider, reason): reason is "" on success,
    "model_not_allowed" when the model EXISTS on an enabled provider
    (honest 403, canon) but none of the user's active keys may
    use it, and "not_found" when the model is served by no enabled
    provider at all (nothing to try, — the portal's honest
    answer is 404, not 403: the user cannot fix an unknown name).
    """
    from storage import providers as providers_store
    with context.db_lock:
        keys = [k for k in keys_store.list_keys_by_user(context.db, user.id)
                if k.status == "active"]
        providers = [p for p in providers_store.list_providers(context.db)
                     if p.enabled == 1]
    model_exists = any(model in p.models for p in providers)
    for key in keys:  # creation order = list_keys_by_user order
        allowed = key.allowed_models
        if allowed is not None and model not in allowed:
            continue
        for provider in providers:
            if model in provider.models and model in provider.allowed_models:
                return key, provider, ""
    if model_exists and keys:
        return None, None, "model_not_allowed"
    return None, None, "not_found"


def handle_playground(request, context, params=None) -> Tuple[int, dict]:
    """POST /portal/playground {model, prompt} — "Try your key".

    The browser NEVER sees the secret: the server picks the user's
    first active key allowed for the model, calls the provider itself
    (max_tokens=64, 30s read timeout) and answers with the assistant
    text, the spent tokens and the key MASK only. The usage fact is
    recorded and spent atomically exactly like a proxy call, so the
    playground shows up in My usage. Rate gate: 1 request per 5s per
    user, in-memory (429 playground_rate_limited)."""
    import json as _json

    from services import upstream
    from models import UsageFact
    from storage import usage as usage_store

    user = _require_user(request, context)

    body = parse_json_body(request.raw_body)
    fields = {}
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        fields["model"] = "must be a non-empty string"
    prompt = body.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        fields["prompt"] = "must be a non-empty string"
    elif len(prompt) > PLAYGROUND_PROMPT_MAX_CHARS:
        fields["prompt"] = "must be at most %d characters" \
            % PLAYGROUND_PROMPT_MAX_CHARS
    if fields:
        raise validation_error(fields)
    model = model.strip()

    # the rate gate sits AFTER validation (a malformed request never
    # consumes the quota) and BEFORE any upstream work
    if _playground_rate_limited(user.id):
        raise ApiError(
            "playground allows one request every %d seconds"
            % PLAYGROUND_RATE_INTERVAL_S,
            code="playground_rate_limited", http_status=429)

    key, provider, reason = _playground_pick_key_and_provider(
        context, user, model)
    if key is None:
        if reason == "model_not_allowed":
            raise ApiError(
                "model is not allowed for any of your active keys: %s"
                % model, code="model_not_allowed", http_status=403)
        # the model is unknown/disabled or the user has no active keys:
        # the honest portal answer is 404 (nothing to try)
        raise ApiError("no active key of yours can serve model %s" % model,
                       code="not_found", http_status=404)
    # the resolver returns key and provider together: a live
    # key always comes with its provider — narrowed here for the type
    # checker, the invariant itself is unchanged
    assert provider is not None

    payload = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "max_tokens": PLAYGROUND_MAX_TOKENS,
    }
    try:
        status, _headers, result = upstream.post_chat(
            provider.base_url, payload, stream=False,
            read_timeout=PLAYGROUND_READ_TIMEOUT_S,
            secret_env=provider.secret_env,
            # the sanctioned secret read (review-v040 N-3): the vault
            # canon of proxy.py — the DB-stored secret travels as
            # secret_value; resolve() raises the two vault errors
            # mapped below, the value itself never lands anywhere
            secret_value=secrets_service.resolve(
                context.db, context.db_lock, provider))
    except secrets_service.SecretsKeyMissing as exc:
        # the vault key is absent while a stored secret exists — same
        # codes and log events as the proxy contour (proxy.py)
        raise secrets_key_error(exc, provider)
    except secrets_service.SecretIntegrityError as exc:
        raise secret_integrity_error(provider, exc)
    except upstream.UpstreamSecretMissing as exc:
        log_warning("playground provider %s secret %s has no value"
                    % (provider.id, exc.secret_env))
        raise ApiError("provider secret is not set",
                       code="provider_secret_missing", http_status=503)
    except upstream.UpstreamError as exc:
        log_warning("playground upstream failed for model %s: %s"
                    % (model, exc))
        raise ApiError("upstream provider failed", code="upstream_error",
                       http_status=502)

    if status != 200:
        log_warning("playground upstream http %s for model %s"
                    % (status, model))
        raise ApiError("upstream provider answered HTTP %s" % status,
                       code="upstream_error", http_status=502)

    text = ""
    usage = {}
    try:
        obj = _json.loads(result.decode("utf-8", errors="replace"))
        choices = obj.get("choices") if isinstance(obj, dict) else None
        if isinstance(choices, list) and choices:
            message = choices[0].get("message") \
                if isinstance(choices[0], dict) else None
            if isinstance(message, dict):
                text = message.get("content") or ""
        if isinstance(obj, dict) and isinstance(obj.get("usage"), dict):
            usage = obj["usage"]
    except (ValueError, TypeError):
        text = ""  # non-JSON answer: empty text, zeros — never a 500

    tokens_in = max(0, int(usage.get("prompt_tokens") or 0))
    tokens_out = max(0, int(usage.get("completion_tokens") or 0))
    with context.db_lock:
        usage_store.record_usage(
            context.db, UsageFact(
                key_id=key.id, provider_id=provider.id, model=model,
                tokens_in=tokens_in, tokens_out=tokens_out))
    log_event("portal.playground", "user", user.id,
              {"model": model, "key_mask": key.secret_mask,
               "in": tokens_in, "out": tokens_out})

    # The answer carries the key MASK only — the secret never leaves
    # the server, not even hashed (grep-tested).
    return 200, {"ok": True, "data": {
        "model": model,
        "text": text,
        "tokens": {"in": tokens_in, "out": tokens_out},
        "key_mask": key.secret_mask,
        "max_tokens": PLAYGROUND_MAX_TOKENS,
    }}
