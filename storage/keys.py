"""API key storage: CRUD over the api_keys table.

The plaintext secret is NEVER stored: create_key()
returns it exactly once to the caller; the database keeps only the
sha256 hash (secret_hash) and a display mask (first 6 + last 4 chars).
Key lifecycle is soft: revoke/archive/freeze — the only physical
delete is delete_archived_key() for archived keys (admin cleanup,
explicit owner decision).

Transitions: active <-> frozen (admin freeze/unfreeze),
frozen -> revoked without unfreezing; archived stays terminal.
"""

import hashlib
import json
import secrets
import uuid
from typing import List, Optional, Tuple

from models import ApiKey, now_utc

KEY_PREFIX = "myapi-"
STATUSES = ("active", "frozen", "revoked", "archived")


def generate_secret() -> str:
    """New full secret: myapi- + 32 hex chars from a CSPRNG.

    Candidate key format confirmed on the accepted design mock
    (myapi-<32>): the prefix plus 32 hex chars —
    "myapi-" + token_hex(16).
    """
    return KEY_PREFIX + secrets.token_hex(16)


def secret_hash(secret: str) -> str:
    """sha256 hex digest — the only stored trace of the secret."""
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def mask_secret(secret: str) -> str:
    """Display mask: first 6 + last 4 chars, e.g. myapi-…ab12."""
    if not secret:
        return ""
    return secret[:6] + "…" + secret[-4:]


def create_key(conn, label: str = "", limit_in: Optional[int] = None,
               limit_out: Optional[int] = None,
               user_id: Optional[str] = None,
               allowed_models: Optional[List[str]] = None
               ) -> Tuple[ApiKey, str]:
    """Create an active key; returns (key, plaintext_secret).

    The secret is returned ONCE — the caller must show it to the user
    and never log or store it. Limits are token counts, input and
    output separately; None = unlimited. user_id assigns the key to a portal user at issue time; the caller
    (handler) validates that the user exists. allowed_models: None = no restriction (all allowed models); the caller
    validates each name against provider allowed lists.
    """
    for name, value in (("limit_in", limit_in), ("limit_out", limit_out)):
        if value is not None and value < 0:
            raise ValueError("limit %s cannot be negative" % name)
    secret = generate_secret()
    key = ApiKey(
        id=uuid.uuid4().hex[:16],
        label=label,
        secret_hash=secret_hash(secret),
        status="active",
        limit_in=limit_in,
        limit_out=limit_out,
        spent_in=0,
        spent_out=0,
        secret_mask=mask_secret(secret),
        created_at=now_utc(),
        revoked_at=None,
        archived_at=None,
        user_id=user_id or None,
        frozen_at=None,
        allowed_models=list(allowed_models) if allowed_models is not None
        else None,
    )
    conn.execute(
        "INSERT INTO api_keys (id, label, secret_hash, status, limit_in,"
        " limit_out, spent_in, spent_out, secret_mask, created_at,"
        " revoked_at, archived_at, user_id, frozen_at, allowed_models)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (key.id, key.label, key.secret_hash, key.status, key.limit_in,
         key.limit_out, key.spent_in, key.spent_out, key.secret_mask,
         key.created_at, key.revoked_at, key.archived_at, key.user_id,
         key.frozen_at,
         json.dumps(key.allowed_models)
         if key.allowed_models is not None else None))
    conn.commit()
    return key, secret


def get_key(conn, key_id: str) -> Optional[ApiKey]:
    row = conn.execute(
        "SELECT * FROM api_keys WHERE id = ?", (key_id,)).fetchone()
    return ApiKey.from_row(row) if row else None


def list_keys(conn) -> List[ApiKey]:
    rows = conn.execute(
        "SELECT * FROM api_keys ORDER BY created_at, id").fetchall()
    return [ApiKey.from_row(row) for row in rows]


def list_keys_by_user(conn, user_id: str) -> List[ApiKey]:
    """The portal owner's keys, every status."""
    rows = conn.execute(
        "SELECT * FROM api_keys WHERE user_id = ? ORDER BY created_at, id",
        (user_id,)).fetchall()
    return [ApiKey.from_row(row) for row in rows]


def set_status(conn, key_id: str, status: str) -> Optional[ApiKey]:
    """Move a key to active/revoked/archived/frozen (soft lifecycle).

    Low-level entry: revoke/archive/freeze are dispatched to the CAS
    wrappers (transitions are conditional UPDATEs, honest
    answers on races); "active" is unfreeze-only: frozen -> active;
    revoked/archived are never lifted here (use the dedicated CAS
    transitions). Idempotent on same-status.
    """
    if status not in STATUSES:
        raise ValueError("unknown key status %r (expected one of %s)"
                         % (status, ", ".join(STATUSES)))
    if status == "revoked":
        return revoke_key(conn, key_id)
    if status == "archived":
        return archive_key(conn, key_id)
    if status == "frozen":
        return freeze_key(conn, key_id)
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status == "active":
        return key
    cursor = conn.execute(
        "UPDATE api_keys SET status = 'active', frozen_at = NULL"
        " WHERE id = ? AND status = 'frozen'", (key_id,))
    if cursor.rowcount == 0:
        return get_key(conn, key_id)  # not frozen: stays
    conn.commit()
    return get_key(conn, key_id)


class IllegalTransitionError(ValueError):
    """A lifecycle transition the API forbids (handlers map it to 409)."""


def revoke_key(conn, key_id: str) -> Optional[ApiKey]:
    """API revoke (CAS): active OR frozen
    -> revoked via a conditional UPDATE (a frozen key is revoked without
    unfreezing); revoked -> idempotent no-op; archived ->
    IllegalTransitionError (409); unknown id -> None (404).

    rowcount = 0 means a concurrent transition won the race — the key
    is re-read and the answer is recomputed honestly.
    """
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status == "archived":
        raise IllegalTransitionError(
            "cannot revoke an archived key (archived is terminal)")
    if key.status == "revoked":
        return key
    now = now_utc()
    cursor = conn.execute(
        "UPDATE api_keys SET status = 'revoked',"
        " revoked_at = COALESCE(revoked_at, ?), frozen_at = NULL"
        " WHERE id = ? AND status IN ('active', 'frozen')",
        (now, key_id))
    if cursor.rowcount == 0:
        key = get_key(conn, key_id)
        if key is not None and key.status == "archived":
            raise IllegalTransitionError(
                "cannot revoke an archived key (archived is terminal)")
        return key  # a racer revoked it first: idempotent answer
    conn.commit()
    return get_key(conn, key_id)


def archive_key(conn, key_id: str) -> Optional[ApiKey]:
    """API archive (CAS): revoked -> archived via a
    conditional UPDATE; archived -> idempotent no-change (pinned);
    active -> IllegalTransitionError with the "revoke first" hint (409);
    unknown id -> None (404). Races are re-read and answered honestly.
    """
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status == "active":
        raise IllegalTransitionError(
            "cannot archive an active key: revoke first, then archive")
    if key.status == "archived":
        return key
    now = now_utc()
    cursor = conn.execute(
        "UPDATE api_keys SET status = 'archived',"
        " archived_at = COALESCE(archived_at, ?)"
        " WHERE id = ? AND status = 'revoked'", (now, key_id))
    if cursor.rowcount == 0:
        key = get_key(conn, key_id)
        if key is not None and key.status == "active":
            raise IllegalTransitionError(
                "cannot archive an active key: revoke first, then archive")
        return key
    conn.commit()
    return get_key(conn, key_id)


def freeze_key(conn, key_id: str) -> Optional[ApiKey]:
    """Admin freeze: active -> frozen via a conditional
    UPDATE with a frozen_at stamp; frozen -> idempotent no-op (the
    original stamp is kept); revoked/archived -> IllegalTransitionError
    (409); unknown id -> None (404).

    Frozen is a pause, not a delete: statistics and remaining limits
    stay; the proxy answers 403 key_frozen while frozen (storage/auth).
    """
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status in ("revoked", "archived"):
        raise IllegalTransitionError(
            "cannot freeze a %s key" % key.status)
    if key.status == "frozen":
        return key
    now = now_utc()
    cursor = conn.execute(
        "UPDATE api_keys SET status = 'frozen',"
        " frozen_at = ?"
        " WHERE id = ? AND status = 'active'", (now, key_id))
    if cursor.rowcount == 0:
        key = get_key(conn, key_id)
        if key is not None and key.status in ("revoked", "archived"):
            raise IllegalTransitionError(
                "cannot freeze a %s key" % key.status)
        return key  # a racer froze it first: idempotent answer
    conn.commit()
    return get_key(conn, key_id)


def unfreeze_key(conn, key_id: str) -> Optional[ApiKey]:
    """Admin unfreeze: frozen -> active (the pause stamp is
    cleared — frozen_at means 'currently frozen since'); active ->
    idempotent no-op; revoked/archived -> IllegalTransitionError (409);
    unknown id -> None (404)."""
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status in ("revoked", "archived"):
        raise IllegalTransitionError(
            "cannot unfreeze a %s key" % key.status)
    if key.status == "active":
        return key
    cursor = conn.execute(
        "UPDATE api_keys SET status = 'active', frozen_at = NULL"
        " WHERE id = ? AND status = 'frozen'", (key_id,))
    if cursor.rowcount == 0:
        key = get_key(conn, key_id)
        if key is not None and key.status in ("revoked", "archived"):
            raise IllegalTransitionError(
                "cannot unfreeze a %s key" % key.status)
        return key
    conn.commit()
    return get_key(conn, key_id)


def delete_archived_key(conn, key_id: str) -> Optional[dict]:
    """Physical delete of an ARCHIVED key (the cleanup path).

    Anything not archived -> IllegalTransitionError with the "archive
    first" hint (409); unknown id -> None (404). Usage facts are NOT
    deleted (statistics survive; pin): they keep
    the key_id and become orphans — usage joins that LEFT JOIN api_keys
    render them with an empty label. The answer reports how many facts
    were left behind so the admin sees the footprint.
    """
    key = get_key(conn, key_id)
    if key is None:
        return None
    if key.status != "archived":
        raise IllegalTransitionError(
            "cannot delete a key with status '%s': archive first"
            % key.status)
    facts_left = conn.execute(
        "SELECT COUNT(*) FROM usage_log WHERE key_id = ?",
        (key_id,)).fetchone()[0]
    conn.execute("DELETE FROM api_keys WHERE id = ?", (key_id,))
    conn.commit()
    return {"deleted": True, "id": key.id, "label": key.label,
            "mask": key.secret_mask, "usage_facts_left": facts_left}
