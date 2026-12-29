"""Row shapes for myapi storage: ApiKey, Provider, UsageFact,
User.

Dataclasses mirror the SQLite columns one-to-one; from_row() accepts
sqlite3.Row or dict. Providers keep `models` as a parsed list (the DB
column is JSON text). No behavior lives here — CRUD is in storage/.
"""

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import List, Optional


def now_utc() -> str:
    """Canonical timestamp for stored rows: UTC ISO-8601 with Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class ApiKey:
    id: str
    label: str
    secret_hash: str
    status: str
    limit_in: Optional[int]
    limit_out: Optional[int]
    spent_in: int
    spent_out: int
    secret_mask: str
    created_at: str
    revoked_at: Optional[str]
    archived_at: Optional[str]
    # v2 columns: portal owner + admin freeze stamp.
    user_id: Optional[str] = None
    frozen_at: Optional[str] = None
    # v4 column: None = no restriction (every allowed
    # model of every enabled provider); a list restricts the key.
    allowed_models: Optional[List[str]] = None

    @classmethod
    def from_row(cls, row):
        data = dict(row)
        raw = data.get("allowed_models")
        data["allowed_models"] = json.loads(raw) if raw else None
        return cls(**data)


@dataclass
class User:
    """Portal user: managed by the admin, signs in to the
    read-only portal. password_hash is pbkdf2 (storage/users.py) — the
    plaintext password is never stored, logged or returned."""

    id: str
    username: str
    password_hash: str
    display_name: Optional[str]
    status: str  # 'active' | 'disabled'
    created_at: str
    disabled_at: Optional[str]
    # v5 column: last portal activity stamp; written and
    # read by the portal contour — the column is created
    # here so parallel migrations do not collide.
    last_seen_at: Optional[str] = None
    # v8 columns: the session revocation counter (bumped
    # on a password change / disable; portal tokens carry the version
    # they were signed with and die on mismatch) and the audit stamp of
    # the last admin password change. Defaults keep from_row() working
    # with older row selections that lack the columns.
    session_version: int = 1
    password_changed_at: Optional[str] = None

    @classmethod
    def from_row(cls, row):
        data = dict(row)
        # v8 columns: tolerate older row selections
        # without them — an absent/NULL session_version falls back to
        # 1 (the create-time default), a NULL password_changed_at
        # stays None.
        data["session_version"] = int(data.get("session_version") or 1)
        return cls(**data)


@dataclass
class Provider:
    id: str
    name: str
    base_url: str
    models: List[str]
    enabled: int  # 0/1 as stored; SQLite has no native bool
    secret_env: str  # NAME of the env variable; never its value
    created_at: str
    # v4 column: subset of `models` available for key
    # assignment; NULL is not used (json list, possibly empty).
    allowed_models: Optional[List[str]] = None
    # v5 columns: the encrypted provider secret (hex
    # nonce+keystream+tag; services/secrets.py owns the format) and
    # the archive stamp (None = live, not archived). The PLAINTEXT
    # secret never lives in a row, only its ciphertext.
    secret_enc: Optional[str] = None
    archived_at: Optional[str] = None
    # v6 column: 1 = every sync filters the catalog by
    # price (only 0/0 models survive) and auto-allows new arrivals.
    free_filter: int = 0
    # v7 column: public URL path of the avatar file
    # (/avatars/providers/<id>.<ext>) or None — the UI then renders the
    # name-initial fallback. Not a secret; files live under var/avatars.
    avatar: Optional[str] = None

    @classmethod
    def from_row(cls, row):
        data = dict(row)
        data["models"] = json.loads(data["models"] or "[]")
        raw_allowed = data.get("allowed_models")
        data["allowed_models"] = json.loads(raw_allowed) if raw_allowed else []
        return cls(**data)


@dataclass
class UsageFact:
    """One usage record (written by the proxy contour)."""
    key_id: str
    provider_id: str
    model: str
    tokens_in: int = 0
    tokens_out: int = 0
    cache_read: int = 0  # cache hits count toward input
    created_at: Optional[str] = None  # now_utc() when recorded if empty
    id: Optional[int] = None
