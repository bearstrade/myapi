"""Provider storage: CRUD over the providers table.

A provider row holds configuration: name, base URL, model list
(JSON text), enabled flag — and (v5) the ENCRYPTED secret
(secret_enc; format owned by services/secrets.py) plus the archive
stamp (archived_at). secret_env keeps the NAME of the legacy env
variable for the one-shot env→DB migration on first use.
Plaintext secrets never reach storage code or logs.

 adds the allowed_models contour: `models` is the full known
list (sync/manual input), `allowed_models` the subset assignable to
keys. New sync arrivals land in `models` ONLY (explicit admin opt-in
to allowed); disappeared upstream models are dropped from both lists.
"""

import json
import uuid
from typing import Iterable, List, Optional

from models import Provider, now_utc


def create_provider(conn, name: str, base_url: str,
                    models: Iterable[str] = (),
                    enabled: bool = True, secret_env: str = "",
                    allowed_models: Optional[Iterable[str]] = None,
                    secret_enc: str = "", free_filter: bool = False
                    ) -> Provider:
    """Insert a provider; duplicate names fail with IntegrityError.

    allowed_models=None (the API default at create time)
    means "everything listed" — allowed = models. secret_enc is the
    ready ciphertext (the API handler encrypts; storage never sees
    plaintext). free_filter switches the
    provider to price-filtered sync with auto-allow.
    """
    models_list = list(models)
    if allowed_models is None:
        allowed_models = models_list
    provider = Provider(
        id=uuid.uuid4().hex[:16],
        name=name,
        base_url=base_url,
        models=models_list,
        enabled=1 if enabled else 0,
        secret_env=secret_env,
        created_at=now_utc(),
        allowed_models=list(allowed_models),
        secret_enc=secret_enc or None,
        free_filter=1 if free_filter else 0,
    )
    conn.execute(
        "INSERT INTO providers (id, name, base_url, models, enabled,"
        " secret_env, created_at, allowed_models, secret_enc,"
        " free_filter) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (provider.id, provider.name, provider.base_url,
         json.dumps(provider.models), provider.enabled,
         provider.secret_env, provider.created_at,
         json.dumps(provider.allowed_models), provider.secret_enc,
         provider.free_filter))
    conn.commit()
    return provider


def get_provider(conn, provider_id: str) -> Optional[Provider]:
    row = conn.execute(
        "SELECT * FROM providers WHERE id = ?", (provider_id,)).fetchone()
    return Provider.from_row(row) if row else None


def find_provider(conn, name: str) -> Optional[Provider]:
    row = conn.execute(
        "SELECT * FROM providers WHERE name = ?", (name,)).fetchone()
    return Provider.from_row(row) if row else None


def list_providers(conn) -> List[Provider]:
    rows = conn.execute(
        "SELECT * FROM providers ORDER BY created_at, id").fetchall()
    return [Provider.from_row(row) for row in rows]


def set_enabled(conn, provider_id: str, enabled: bool) -> Optional[Provider]:
    """Soft on/off switch; SQL stays literal, values parameterized."""
    conn.execute(
        "UPDATE providers SET enabled = ? WHERE id = ?",
        (1 if enabled else 0, provider_id))
    conn.commit()
    return get_provider(conn, provider_id)


def update_provider(conn, provider_id: str, *, name: Optional[str] = None,
                    base_url: Optional[str] = None,
                    models: Optional[Iterable[str]] = None,
                    secret_env: Optional[str] = None,
                    allowed_models: Optional[Iterable[str]] = None,
                    secret_enc: Optional[str] = None,
                    free_filter: Optional[bool] = None,
                    avatar: Optional[str] = None,
                    ) -> Optional[Provider]:
    """Partial update; None fields are left untouched.

    secret_enc semantics: None = untouched; "" = cleared
    (no secret); a ciphertext string = replaced secret. The plaintext
    never passes through storage. free_filter is the
    manual editor switch: None = untouched. avatar
    follows the secret_enc shape: None = untouched, "" = cleared
    (the UI then falls back to the name initial).
    """
    if get_provider(conn, provider_id) is None:
        return None
    if name is not None:
        conn.execute("UPDATE providers SET name = ? WHERE id = ?",
                     (name, provider_id))
    if base_url is not None:
        conn.execute("UPDATE providers SET base_url = ? WHERE id = ?",
                     (base_url, provider_id))
    if models is not None:
        conn.execute("UPDATE providers SET models = ? WHERE id = ?",
                     (json.dumps(list(models)), provider_id))
    if secret_env is not None:
        conn.execute("UPDATE providers SET secret_env = ? WHERE id = ?",
                     (secret_env, provider_id))
    if secret_enc is not None:
        conn.execute("UPDATE providers SET secret_enc = ? WHERE id = ?",
                     (secret_enc or None, provider_id))
    if allowed_models is not None:
        conn.execute("UPDATE providers SET allowed_models = ? WHERE id = ?",
                     (json.dumps(list(allowed_models)), provider_id))
    if free_filter is not None:
        conn.execute("UPDATE providers SET free_filter = ? WHERE id = ?",
                     (1 if free_filter else 0, provider_id))
    if avatar is not None:
        conn.execute("UPDATE providers SET avatar = ? WHERE id = ?",
                     (avatar or None, provider_id))
    conn.commit()
    return get_provider(conn, provider_id)


def archive_provider(conn, provider_id: str) -> Optional[Provider]:
    """Archive: enabled=0 + the archived_at stamp. The
    row stays (readable config/history); only the delete gate below
    can physically remove it, and only from the archive."""
    conn.execute(
        "UPDATE providers SET enabled = 0, archived_at = ? WHERE id = ?",
        (now_utc(), provider_id))
    conn.commit()
    return get_provider(conn, provider_id)


def restore_provider(conn, provider_id: str) -> Optional[Provider]:
    """Restore from the archive: enabled=1, stamp
    cleared. Restoring a never-archived row is a harmless no-op
    shape-wise (still enabled=1, still no stamp)."""
    conn.execute(
        "UPDATE providers SET enabled = 1, archived_at = NULL"
        " WHERE id = ?", (provider_id,))
    conn.commit()
    return get_provider(conn, provider_id)


class ProviderTransitionError(ValueError):
    """CRUD gate violation: e.g. deleting a provider that is not
    archived (mirrors the keys canon)."""


def delete_archived_provider(conn, provider_id: str) -> Optional[dict]:
    """Physical delete of an ARCHIVED provider only.
    Usage facts are kept untouched (statistics survive);
    the answer reports how many facts were left behind (the key
    delete canon). Not archived -> ProviderTransitionError
    with the "archive first" hint; unknown id -> None."""
    provider = get_provider(conn, provider_id)
    if provider is None:
        return None
    if not provider.archived_at:
        raise ProviderTransitionError(
            "cannot delete a provider that is not archived: archive "
            "first")
    facts_left = conn.execute(
        "SELECT COUNT(*) FROM usage_log WHERE provider_id = ?",
        (provider_id,)).fetchone()[0]
    conn.execute("DELETE FROM providers WHERE id = ?", (provider_id,))
    conn.commit()
    return {"deleted": True, "id": provider.id, "name": provider.name,
            "usage_facts_left": facts_left}


def sync_models(conn, provider_id: str, fetched: Iterable[str],
                auto_allow: bool = False) -> dict:
    """Apply an upstream model list per the canon.

    - new models (not in `models`) are added to `models` and NOT to
      `allowed_models` (explicit admin opt-in; safe default);
    - models gone upstream are dropped from BOTH lists (reported);
    - re-running with the same list is a no-op (idempotent).

    auto_allow=True (free_filter providers only): new
    arrivals land in `allowed_models` as well — the free pool only
    ever widens with catalog re-checks, and the admin never opts into
    a paid surprise (the fetched list is already price-filtered by
    the caller). The opt-in invariant stays intact for every
    regular provider.

    The caller is expected to have parsed/validated the upstream
    payload; this function only re-shapes the stored lists.
    """
    provider = get_provider(conn, provider_id)
    if provider is None:
        return None
    fetched_list = list(dict.fromkeys(fetched))  # dedupe, keep order
    known = list(provider.models)
    allowed = [m for m in provider.allowed_models if m in fetched_list]
    added = [m for m in fetched_list if m not in known]
    if auto_allow:
        allowed = allowed + [m for m in added if m not in allowed]
    known = [m for m in known if m in fetched_list] + added
    disappeared = [m for m in provider.models if m not in fetched_list]
    conn.execute(
        "UPDATE providers SET models = ?, allowed_models = ? WHERE id = ?",
        (json.dumps(known), json.dumps(allowed), provider_id))
    conn.commit()
    result = {"fetched": len(fetched_list), "added": added,
              "disappeared": disappeared,
              "allowed_added_hint": len(added)}
    if auto_allow:
        # observability: the free contour reports what the
        # admin actually cares about — the usable free pool size.
        result["free"] = True
        result["allowed_added"] = added
    return result
