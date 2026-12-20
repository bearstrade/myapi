"""Keys contour API handlers.

Envelope canon: success is {ok: true, data}; errors are
{ok: false, error} (handlers raise ApiError, the dispatcher renders
the envelope). The plaintext secret exists ONLY in the issue response
(POST /v1/keys) — every other answer carries the mask, never the
secret or its hash; lifecycle logs carry id and mask only
.

Validation: label — non-empty string, trimmed, at most 64
characters; limit_in/limit_out — integers >= 0, 0 means "no limit"
(stored as NULL, wire value null). All offending fields are listed in
one 400.
"""

from typing import Any, Dict, Optional, Tuple

from ..http import ApiError, log_event, parse_json_body
from storage import keys as keys_store
from storage import providers as providers_store
from storage import users as users_store

LABEL_MAX_LEN = 64
# A products-wise ceiling — a quadrillion tokens is
# enough for any key, and anything above used to pass validation and
# blow up the SQLite INSERT with OverflowError (500).
MAX_LIMIT = 10 ** 15
_LIMIT_RANGE_MSG = "must be an integer between 0 and 10^15"


def _validation_error(fields: Dict[str, str]) -> ApiError:
    """400 with the list of offending fields."""
    return ApiError("request has invalid fields", code="validation_error",
                    http_status=400, details={"fields": fields})


def _label_error(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return "must be a string"
    trimmed = raw.strip()
    if not trimmed:
        return "must be a non-empty string"
    if len(trimmed) > LABEL_MAX_LEN:
        return "must be at most %d characters" % LABEL_MAX_LEN
    return None


def _limit_error(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    # bool is an int subclass in Python — reject it explicitly
    if isinstance(raw, bool) or not isinstance(raw, int):
        return _LIMIT_RANGE_MSG
    if raw < 0 or raw > MAX_LIMIT:
        return _LIMIT_RANGE_MSG
    return None


def _normalize_limit(raw: Any) -> Optional[int]:
    """0 means no limit -> None (the UI shows 'no limit')."""
    if raw is None:
        return None
    return raw or None


def _collect_limits(body: dict, fields: Dict[str, str]) -> tuple:
    limit_in = _normalize_limit(body.get("limit_in"))
    limit_out = _normalize_limit(body.get("limit_out"))
    for name, raw in (("limit_in", body.get("limit_in")),
                      ("limit_out", body.get("limit_out"))):
        error = _limit_error(raw)
        if error:
            fields[name] = error
    return limit_in, limit_out


def _remaining(limit: Optional[int], spent: int) -> Optional[int]:
    if limit is None:
        return None
    return max(0, limit - spent)


def _collect_allowed_models(context, body: dict,
                            fields: Dict[str, str]) -> Optional[list]:
    """allowed_models: optional list of exact model names.

    None (absent/null) = no restriction. Every entry must be an
    allowed model of some ENABLED provider, else 400 with the list of
    available models as a hint. Validation mirrors the providers
    shape rules (strings, max count/length).
    """
    raw = body.get("allowed_models")
    if raw is None:
        return None
    if not isinstance(raw, list):
        fields["allowed_models"] = "must be a list of strings or null"
        return None
    if len(raw) > 256:
        fields["allowed_models"] = "must hold at most 256 items"
        return None
    models = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            fields["allowed_models"] = "every model must be a non-empty string"
            return None
        if len(item.strip()) > 128:
            fields["allowed_models"] = (
                "every model must be at most 128 characters")
            return None
        models.append(item.strip())
    with context.db_lock:
        available = {m for p in providers_store.list_providers(context.db)
                     if p.enabled == 1 for m in p.allowed_models}
    foreign = [m for m in models if m not in available]
    if foreign:
        fields["allowed_models"] = (
            "unknown or not allowed models: %s; available: %s"
            % (", ".join(foreign),
               ", ".join(sorted(available)) if available else "(none)"))
    return models


def public_row(key, detail: bool = False) -> dict:
    """Wire row: no secret_hash, no secret — the mask only.

    user_id is public on purpose: the admin list shows
    the assignment, the portal shows the owner's own id back.
    allowed_models: None = no restriction, an explicit
    list is shown verbatim.
    """
    row = {
        "id": key.id,
        "label": key.label,
        "status": key.status,
        "limit_in": key.limit_in,
        "limit_out": key.limit_out,
        "spent_in": key.spent_in,
        "spent_out": key.spent_out,
        "remaining_in": _remaining(key.limit_in, key.spent_in),
        "remaining_out": _remaining(key.limit_out, key.spent_out),
        "secret_mask": key.secret_mask,
        "user_id": key.user_id,
        "allowed_models": key.allowed_models,
        "created_at": key.created_at,
    }
    if detail:
        row["revoked_at"] = key.revoked_at
        row["archived_at"] = key.archived_at
        row["frozen_at"] = key.frozen_at
    return row


def _not_found(key_id: str) -> ApiError:
    return ApiError("key not found: %s" % key_id,
                    code="not_found", http_status=404)


def _transition_conflict(err: Exception) -> ApiError:
    return ApiError(str(err), code="illegal_status", http_status=409)


def handle_create(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/keys — issue; the secret is returned EXACTLY ONCE."""
    body = parse_json_body(request.raw_body)
    fields: Dict[str, str] = {}
    label = None
    label_error = _label_error(body.get("label"))
    if label_error:
        fields["label"] = label_error
    else:
        label = body.get("label").strip()
    limit_in, limit_out = _collect_limits(body, fields)
    user_id = body.get("user_id")
    if user_id is not None:
        if not isinstance(user_id, str) or not user_id.strip():
            fields["user_id"] = "must be a non-empty string or null"
            user_id = None
        else:
            user_id = user_id.strip()
            with context.db_lock:
                if users_store.get_user(context.db, user_id) is None:
                    fields["user_id"] = "unknown user"
    allowed_models = _collect_allowed_models(context, body, fields)
    if fields:
        raise _validation_error(fields)
    with context.db_lock:  # shared connection under ThreadingHTTPServer
        key, secret = keys_store.create_key(context.db, label=label,
                                            limit_in=limit_in,
                                            limit_out=limit_out,
                                            user_id=user_id,
                                            allowed_models=allowed_models)
    # id and mask only — the secret never enters logs
    log_event("key.create", "api_key", key.id,
              {"mask": key.secret_mask, "user_id": key.user_id})
    data = {
        "id": key.id,
        "label": key.label,
        "status": key.status,
        "limit_in": key.limit_in,
        "limit_out": key.limit_out,
        "user_id": key.user_id,
        "allowed_models": key.allowed_models,
        "created_at": key.created_at,
        "secret": secret,  # shown exactly once, only here
    }
    return 201, {"ok": True, "data": data}


def handle_list(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/keys — list without secrets (mask + spent/remaining)."""
    with context.db_lock:
        items = [public_row(key) for key in keys_store.list_keys(context.db)]
    return 200, {"ok": True, "data": {"items": items}}


def handle_get(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/keys/{id} — details + status timestamps, still no secret."""
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
    if key is None:
        raise _not_found(params["id"])
    return 200, {"ok": True, "data": public_row(key, detail=True)}


def handle_revoke(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/keys/{id}/revoke — idempotent (revoked -> 200 as is)."""
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
        if key is None:
            raise _not_found(params["id"])
        try:
            updated = keys_store.revoke_key(context.db, params["id"])
        except keys_store.IllegalTransitionError as err:
            raise _transition_conflict(err)
    log_event("key.revoke", "api_key", updated.id,
              {"mask": updated.secret_mask})
    return 200, {"ok": True, "data": public_row(updated, detail=True)}


def handle_archive(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/keys/{id}/archive — only from revoked (active -> 409)."""
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
        if key is None:
            raise _not_found(params["id"])
        try:
            updated = keys_store.archive_key(context.db, params["id"])
        except keys_store.IllegalTransitionError as err:
            raise _transition_conflict(err)
    log_event("key.archive", "api_key", updated.id,
              {"mask": updated.secret_mask})
    return 200, {"ok": True, "data": public_row(updated, detail=True)}


def handle_freeze(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/keys/{id}/freeze — admin pause.

    active -> frozen (403 key_frozen in the proxy while frozen);
    frozen -> idempotent 200; revoked/archived -> 409 (revoke on frozen
    is allowed, freeze on revoked is not).
    """
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
        if key is None:
            raise _not_found(params["id"])
        try:
            updated = keys_store.freeze_key(context.db, params["id"])
        except keys_store.IllegalTransitionError as err:
            raise _transition_conflict(err)
    log_event("key.freeze", "api_key", updated.id,
              {"mask": updated.secret_mask, "status": updated.status})
    return 200, {"ok": True, "data": public_row(updated, detail=True)}


def handle_unfreeze(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/keys/{id}/unfreeze — frozen -> active.

    frozen -> active, the pause stamp is cleared; active -> idempotent
    200; revoked/archived -> 409.
    """
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
        if key is None:
            raise _not_found(params["id"])
        try:
            updated = keys_store.unfreeze_key(context.db, params["id"])
        except keys_store.IllegalTransitionError as err:
            raise _transition_conflict(err)
    log_event("key.unfreeze", "api_key", updated.id,
              {"mask": updated.secret_mask, "status": updated.status})
    return 200, {"ok": True, "data": public_row(updated, detail=True)}


def handle_delete(request, context, params=None) -> Tuple[int, dict]:
    """DELETE /v1/keys/{id} — physical delete of an ARCHIVED key only
    (admin cleanup). Not archived -> 409 with the "archive
    first" hint; usage facts are kept and reported (pin)."""
    with context.db_lock:
        key = keys_store.get_key(context.db, params["id"])
        if key is None:
            raise _not_found(params["id"])
        try:
            result = keys_store.delete_archived_key(context.db, params["id"])
        except keys_store.IllegalTransitionError as err:
            raise _transition_conflict(err)
    log_event("key.delete", "api_key", result["id"],
              {"mask": result["mask"],
               "usage_facts_left": result["usage_facts_left"]})
    return 200, {"ok": True, "data": result}
