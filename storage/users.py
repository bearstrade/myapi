"""Portal user storage: CRUD over the users table.

Passwords are pbkdf2_hmac(sha256) with a per-user random salt — the
plaintext is never stored, logged or returned; the
stored form is self-describing ("pbkdf2_sha256$<iters>$<salt>$<hash>")
so the iteration count can grow without a rehash migration.

User deletion is the ONLY physical row delete in myapi so far: a user
is metadata, unlike keys/statistics (soft lifecycle for
those). delete_user() archives the user's live keys first (admin
cleanup path) and answers honestly about what it did.
"""

import hashlib
import hmac
import re
import secrets
import uuid
from typing import List, Optional

from models import User, now_utc

PBKDF2_ITERATIONS = 120_000  # >= 100k
USERNAME_MAX_LEN = 32
USERNAME_MIN_LEN = 3
DISPLAY_NAME_MAX_LEN = 64
USERNAME_RE = re.compile(r"^[A-Za-z0-9_-]{3,32}$")

USER_STATUSES = ("active", "disabled")


class DuplicateUsernameError(ValueError):
    """username already taken — handlers map it to 409."""


class UserHasLiveKeysError(ValueError):
    """delete_user() refuses while live keys remain unhandled (409)."""


# ── passwords ────────────────────────────────────────────────────────
def hash_password(password: str) -> str:
    """pbkdf2_hmac(sha256, salt, >=100k iters) in a self-describing form."""
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                                 salt, PBKDF2_ITERATIONS)
    return "pbkdf2_sha256$%d$%s$%s" % (
        PBKDF2_ITERATIONS, salt.hex(), digest.hex())


def verify_password(stored: str, password: str) -> bool:
    """Constant-time check of `password` against the stored pbkdf2 form.

    A malformed stored hash verifies to False (never raises) — a corrupt
    row must not turn into a 500 on the login path.
    """
    try:
        algorithm, iterations, salt_hex, hash_hex = stored.split("$", 3)
        if algorithm != "pbkdf2_sha256":
            return False
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"),
            bytes.fromhex(salt_hex), int(iterations))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(digest.hex(), hash_hex)


# ── validation helpers (wire rules live in the handler; these are the
#    storage-side shape checks shared by create and password change) ──
def username_error(username) -> Optional[str]:
    if not isinstance(username, str):
        return "must be a string"
    if not USERNAME_RE.fullmatch(username):
        return ("must match [A-Za-z0-9_-]{%d,%d}"
                % (USERNAME_MIN_LEN, USERNAME_MAX_LEN))
    return None


def password_error(password) -> Optional[str]:
    if not isinstance(password, str):
        return "must be a string"
    if len(password) < 8:
        return "must be at least 8 characters"
    if len(password) > 256:
        return "must be at most 256 characters"
    return None


def display_name_error(display_name) -> Optional[str]:
    if display_name is None:
        return None
    if not isinstance(display_name, str):
        return "must be a string"
    if len(display_name.strip()) > DISPLAY_NAME_MAX_LEN:
        return "must be at most %d characters" % DISPLAY_NAME_MAX_LEN
    return None


# ── CRUD ─────────────────────────────────────────────────────────────
def create_user(conn, username: str, display_name: Optional[str],
                password: str) -> User:
    """Create an active user; duplicate username -> DuplicateUsernameError.

    The plaintext password goes into the hash function and nowhere else.
    """
    if get_user_by_username(conn, username) is not None:
        raise DuplicateUsernameError(
            "username %r is already taken" % username)
    user = User(
        id=uuid.uuid4().hex[:16],
        username=username,
        password_hash=hash_password(password),
        display_name=(display_name or "").strip() or None,
        status="active",
        created_at=now_utc(),
        disabled_at=None,
        session_version=1,
        password_changed_at=now_utc(),
    )
    conn.execute(
        "INSERT INTO users (id, username, password_hash, display_name,"
        " status, created_at, disabled_at, session_version,"
        " password_changed_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (user.id, user.username, user.password_hash, user.display_name,
         user.status, user.created_at, user.disabled_at,
         user.session_version, user.password_changed_at))
    conn.commit()
    return user


def get_user(conn, user_id: str) -> Optional[User]:
    row = conn.execute("SELECT * FROM users WHERE id = ?",
                       (user_id,)).fetchone()
    return User.from_row(row) if row else None


def get_user_by_username(conn, username: str) -> Optional[User]:
    row = conn.execute("SELECT * FROM users WHERE username = ?",
                       (username,)).fetchone()
    return User.from_row(row) if row else None


def list_users_with_key_stats(conn) -> List[dict]:
    """All users + per-user key aggregates (keys_count,
    spent_in/out via a LEFT JOIN — users without keys answer zeros).

    password_changed_at is joined in ONLY when the v8
    column exists — a database not yet migrated keeps the old row
    shape (graceful, like last_seen in the list handler)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(users)")}
    extra = ", u.password_changed_at" if "password_changed_at" in columns \
        else ""
    rows = conn.execute(
        "SELECT u.id, u.username, u.display_name, u.status, u.created_at,"
        " u.disabled_at" + extra + ","
        " COUNT(k.id) AS keys_count,"
        " COALESCE(SUM(k.spent_in), 0) AS spent_in,"
        " COALESCE(SUM(k.spent_out), 0) AS spent_out"
        " FROM users u LEFT JOIN api_keys k ON k.user_id = u.id"
        " GROUP BY u.id ORDER BY u.created_at, u.id").fetchall()
    return [dict(row) for row in rows]


def set_password(conn, user_id: str, new_password: str) -> Optional[User]:
    """Admin password change: the stored hash is replaced;
    unknown id -> None (404).

    the same atomic UPDATE bumps session_version and
    stamps password_changed_at — every portal session token signed
    with the old version stops verifying at once (the 12h cookie TTL
    no longer outlives a password change)."""
    if get_user(conn, user_id) is None:
        return None
    conn.execute(
        "UPDATE users SET password_hash = ?, password_changed_at = ?,"
        " session_version = session_version + 1 WHERE id = ?",
        (hash_password(new_password), now_utc(), user_id))
    conn.commit()
    return get_user(conn, user_id)


def update_display_name(conn, user_id: str,
                        display_name: Optional[str]) -> Optional[User]:
    """Set (or clear with None/"") the display name;
    unknown id -> None (404). Validation lives in display_name_error
    (the handler maps it to 400); an empty string after strip is a
    clear, stored as NULL."""
    if get_user(conn, user_id) is None:
        return None
    value = (display_name or "").strip() or None
    conn.execute("UPDATE users SET display_name = ? WHERE id = ?",
                 (value, user_id))
    conn.commit()
    return get_user(conn, user_id)


def set_status(conn, user_id: str, status: str) -> Optional[User]:
    """disable/enable: portal access gate only — the user's
    keys keep their own lifecycle statuses. Idempotent on same-status:
    a call for a user already in `status` is a no-op (the disabled_at
    stamp and session_version are NOT rewritten — same-second test
    brittleness and surprise sv bumps are exactly what this guard
    avoids).

    every transition to "disabled" also bumps
    session_version — outstanding portal tokens stop verifying even if
    the user is re-enabled later (re-enable does NOT resurrect the old
    cookies)."""
    if status not in USER_STATUSES:
        raise ValueError("unknown user status %r (expected one of %s)"
                         % (status, ", ".join(USER_STATUSES)))
    user = get_user(conn, user_id)
    if user is None:
        return None
    if user.status == status:
        return user
    stamp = now_utc() if status == "disabled" else None
    if status == "disabled":
        conn.execute(
            "UPDATE users SET status = ?, disabled_at = ?,"
            " session_version = session_version + 1 WHERE id = ?",
            (status, stamp, user_id))
    else:
        conn.execute(
            "UPDATE users SET status = ?, disabled_at = ? WHERE id = ?",
            (status, stamp, user_id))
    conn.commit()
    return get_user(conn, user_id)


def live_key_counts(conn, user_id: str) -> dict:
    """Key counts by liveness for the delete gate: archived vs the rest."""
    row = conn.execute(
        "SELECT COUNT(*) AS total,"
        " COALESCE(SUM(status = 'archived'), 0) AS archived,"
        " COALESCE(SUM(status != 'archived'), 0) AS live"
        " FROM api_keys WHERE user_id = ?", (user_id,)).fetchone()
    return dict(row)


def delete_user(conn, user_id: str, archive_keys: bool) -> Optional[dict]:
    """Physically delete the user row ('delete').

    Gate (TZ wording 'only for disabled OR with keys moved to archive'):
    deletion is allowed for a DISABLED user as is, or for any user with
    archive_keys=True — which moves every non-archived key of theirs to
    archived in the same transaction (a frozen key is archived too; this
    is the admin cleanup path, not the key lifecycle API). An ACTIVE
    user with live keys and no flag -> UserHasLiveKeysError (409).

    The users row is metadata: usage facts are NOT touched; keys whose
    rows survive lose their owner link (ON DELETE SET NULL) — released
    keys keep their lifecycle status. Unknown id -> None (404).
    """
    user = get_user(conn, user_id)
    if user is None:
        return None
    counts = live_key_counts(conn, user_id)
    keys_archived = 0
    if counts["live"] > 0:
        if not archive_keys and user.status != "disabled":
            raise UserHasLiveKeysError(
                "user has %d live key(s): disable the user or pass "
                "archive_keys=true to archive them first" % counts["live"])
        if archive_keys:
            cursor = conn.execute(
                "UPDATE api_keys SET status = 'archived',"
                " archived_at = COALESCE(archived_at, ?)"
                " WHERE user_id = ? AND status != 'archived'",
                (now_utc(), user_id))
            keys_archived = cursor.rowcount
    conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
    conn.commit()
    return {"deleted": True, "id": user.id, "username": user.username,
            "keys_archived": keys_archived,
            "keys_released": counts["total"] - keys_archived}
