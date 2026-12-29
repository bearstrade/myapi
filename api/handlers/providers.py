"""Providers API handlers (read-only + CRUD +
 test/sync-models/allowed_models/models-available +
 secret field + archive/restore/delete).

Secrets: the value is accepted ONLY as the
write-only field secret_value (never echoed; "" = remove the secret)
and is stored encrypted in the DB via services/secrets.py. Answers
carry secret_env (legacy binding name), secret_set (a usable secret
exists: stored ciphertext or a live env value) and secret_display —
a mask derived from the ciphertext (identifying, not revealing).
All secret reads go through services.secrets.resolve().

Validation: name/base_url non-empty strings; models — a
list of non-empty strings; secret_env — empty or MYAPI_PROVIDER__*
(only our own prefix, a deliberate guard against pointing a provider
at someone else's env variable). Duplicate name -> 409.

Patch surface: base_url, models,
enabled, secret_env, allowed_models (must stay a subset of models,
else 400 with the foreign names), secret_value (write-only). name is
fixed after create (stable identity in stats and configs).

CRUD: POST /{id}/archive + /{id}/restore (enabled=0/1
plus the archived stamp), DELETE /{id} — archived only (409 with the
"archive first" hint otherwise); usage facts survive and the answer
reports usage_facts_left.
"""

import os
import re
import sqlite3
import time
from typing import Any, Dict, Optional, Tuple
from urllib.parse import urlsplit

from ..errors import secret_integrity_error, secrets_key_error
from ..http import (ApiError, log_event, log_warning, parse_json_body,
                    query_get)
from services import avatars as avatars_service
from services import free_sync as free_sync_service
from services import secrets as secrets_service
from services import upstream
from storage import providers as providers_store

_TRUE = ("1", "true", "yes", "on")
_FALSE = ("0", "false", "no", "off")

SECRET_ENV_PREFIX = "MYAPI_PROVIDER__"
_SECRET_ENV_RE = re.compile(r"^%s[A-Za-z0-9_]+$" % SECRET_ENV_PREFIX)

NAME_MAX_LEN = 64
BASE_URL_MAX_LEN = 512
SECRET_ENV_MAX_LEN = 128
SECRET_VALUE_MAX_LEN = 512
MODELS_MAX_COUNT = 256
MODEL_MAX_LEN = 128

# presets + catalog (17 kinds). The preset
# only PRE-FILLS name/base_url (+ free_filter for openrouter_free);
# explicit body values still win. Product decision: Custom is FIRST
# and the default again — «стандартное подключение по OpenAI API»,
# the catalog follows the order below. The API default stays
# `custom` (back-compatible). base_url values are pinned to the
# table below (live-checked against the provider docs).
#
# every non-custom preset carries `avatar` — the repo
# static logo path (relative, no leading slash) under
# static/avatars/presets/<preset-id>.{svg|png}, seeded from the
# ai-brand-logos library (dark theme preferred). A
# provider created from the preset gets the file copied into
# var/avatars/providers/ as its initial avatar; custom (and only
# custom) stays avatar-less. openrouter_free deliberately shares
# openrouter.svg — same brand, the same-file canon («тот же файл»).
#
# three LOCAL presets (ollama / lmstudio / vllm) — the most
# frequent self-hosted OpenAI-compatible endpoints; they sit right
# after Custom in PRESET_ORDER and need no API key. ollama.svg comes
# from the ai-brand-logos library; lmstudio/vllm marks are Simple
# Icons seeds (white fill, dark-theme canon) also contributed back to
# the library.
PRESET_CUSTOM = "custom"
PRESET_OPENAI = "openai"
PRESET_OPENROUTER = "openrouter"
PRESET_OPENROUTER_FREE = "openrouter_free"
PRESET_ZAI = "zai"
PRESET_ZAI_CODING = "zai_coding"
PRESET_GROQ = "groq"
PRESET_DEEPSEEK = "deepseek"
PRESET_MISTRAL = "mistral"
PRESET_TOGETHER = "together"
PRESET_XAI = "xai"
PRESET_FIREWORKS = "fireworks"
PRESET_CEREBRAS = "cerebras"
PRESET_SAMBANOVA = "sambanova"
PRESET_OLLAMA = "ollama"
PRESET_LMSTUDIO = "lmstudio"
PRESET_VLLM = "vllm"
PRESETS = {
    PRESET_CUSTOM: {"name": "", "base_url": "", "free_filter": False,
                    "avatar": None},
    PRESET_OPENROUTER: {"name": "OpenRouter",
                        "base_url": "https://openrouter.ai/api/v1",
                        "free_filter": False,
                        "avatar": "avatars/presets/openrouter.svg"},
    PRESET_OPENROUTER_FREE: {"name": "OpenRouter-free",
                             "base_url": "https://openrouter.ai/api/v1",
                             "free_filter": True,
                             "avatar": "avatars/presets/openrouter.svg"},
    PRESET_OPENAI: {"name": "OpenAI",
                    "base_url": "https://api.openai.com/v1",
                    "free_filter": False,
                    "avatar": "avatars/presets/openai.svg"},
    PRESET_ZAI: {"name": "Z.ai",
                 "base_url": "https://api.z.ai/api/v1",
                 "free_filter": False,
                 "avatar": "avatars/presets/zai.svg"},
    PRESET_ZAI_CODING: {"name": "Z.ai Coding Plan",
                        "base_url": "https://api.z.ai/api/coding/paas/v4",
                        "free_filter": False,
                        "avatar": "avatars/presets/zai_coding.svg"},
    PRESET_GROQ: {"name": "Groq",
                  "base_url": "https://api.groq.com/openai/v1",
                  "free_filter": False,
                  "avatar": "avatars/presets/groq.svg"},
    PRESET_DEEPSEEK: {"name": "DeepSeek",
                      "base_url": "https://api.deepseek.com/v1",
                      "free_filter": False,
                      "avatar": "avatars/presets/deepseek.svg"},
    PRESET_MISTRAL: {"name": "Mistral",
                     "base_url": "https://api.mistral.ai/v1",
                     "free_filter": False,
                     "avatar": "avatars/presets/mistral.svg"},
    PRESET_TOGETHER: {"name": "Together",
                      "base_url": "https://api.together.ai/v1",
                      "free_filter": False,
                      "avatar": "avatars/presets/together.png"},
    PRESET_XAI: {"name": "xAI",
                 "base_url": "https://api.x.ai/v1",
                 "free_filter": False,
                 "avatar": "avatars/presets/xai.svg"},
    PRESET_FIREWORKS: {"name": "Fireworks",
                       "base_url": "https://api.fireworks.ai/inference/v1",
                       "free_filter": False,
                       "avatar": "avatars/presets/fireworks.svg"},
    PRESET_CEREBRAS: {"name": "Cerebras",
                      "base_url": "https://api.cerebras.ai/v1",
                      "free_filter": False,
                      "avatar": "avatars/presets/cerebras.svg"},
    PRESET_SAMBANOVA: {"name": "SambaNova",
                       "base_url": "https://api.sambanova.ai/v1",
                       "free_filter": False,
                       "avatar": "avatars/presets/sambanova.png"},
    # LOCAL presets — the most common self-hosted endpoints,
    # no API key required (no secret needed to reach them). Order in
    # PRESET_ORDER: right after Custom (owner: «самые частые»). The
    # base_url values are the default local ports (Ollama 11434,
    # LM Studio 1234, vLLM 8000) pinned by tests.
    PRESET_OLLAMA: {"name": "Ollama (local)",
                    "base_url": "http://127.0.0.1:11434",
                    "free_filter": False,
                    "avatar": "avatars/presets/ollama.svg"},
    PRESET_LMSTUDIO: {"name": "LM Studio (local)",
                      "base_url": "http://127.0.0.1:1234",
                      "free_filter": False,
                      "avatar": "avatars/presets/lmstudio.svg"},
    PRESET_VLLM: {"name": "vLLM (local)",
                  "base_url": "http://127.0.0.1:8000",
                  "free_filter": False,
                  "avatar": "avatars/presets/vllm.svg"},
}
# The UI order: Custom first, then the LOCAL
# presets (Ollama / LM Studio / vLLM — the most frequent self-hosted
# endpoints), then the rest of the catalog. The API itself is
# order-free; this tuple exists so the frontend and tests share ONE
# canonical order instead of two hand-kept lists.
PRESET_ORDER = (
    PRESET_CUSTOM, PRESET_OLLAMA, PRESET_LMSTUDIO, PRESET_VLLM,
    PRESET_OPENROUTER, PRESET_OPENROUTER_FREE,
    PRESET_OPENAI, PRESET_ZAI, PRESET_ZAI_CODING, PRESET_GROQ,
    PRESET_DEEPSEEK, PRESET_MISTRAL, PRESET_TOGETHER, PRESET_XAI,
    PRESET_FIREWORKS, PRESET_CEREBRAS, PRESET_SAMBANOVA,
)
OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
OPENAI_BASE_URL = "https://api.openai.com/v1"


def _validation_error(fields: Dict[str, str]) -> ApiError:
    """400 with the list of offending fields (validation canon)."""
    return ApiError("request has invalid fields", code="validation_error",
                    http_status=400, details={"fields": fields})


def _name_error(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return "must be a string"
    trimmed = raw.strip()
    if not trimmed:
        return "must be a non-empty string"
    if len(trimmed) > NAME_MAX_LEN:
        return "must be at most %d characters" % NAME_MAX_LEN
    return None


def _base_url_error(raw: Any) -> Optional[str]:
    """Base URL must be a real http(s) URL: urlsplit
    instead of the loose "://" substring check — file:///etc/passwd,
    ftp://… and a bare "http://" (no host) are all rejected with 400,
    while existing http://…/https://… values pass unchanged."""
    if not isinstance(raw, str):
        return "must be a string"
    trimmed = raw.strip()
    if not trimmed:
        return "must be a non-empty string"
    if len(trimmed) > BASE_URL_MAX_LEN:
        return "must be at most %d characters" % BASE_URL_MAX_LEN
    parts = urlsplit(trimmed)
    if parts.scheme not in ("http", "https"):
        return "must include the scheme (http:// or https://)"
    if not parts.hostname:
        return "must include a host after the scheme"
    return None


def _secret_env_error(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, str):
        return "must be a string"
    trimmed = raw.strip()
    if not trimmed:
        return None  # explicit empty string clears the binding
    if len(trimmed) > SECRET_ENV_MAX_LEN:
        return "must be at most %d characters" % SECRET_ENV_MAX_LEN
    if not _SECRET_ENV_RE.match(trimmed):
        return "must start with %s (only A-Z a-z 0-9 _ after it)" \
               % SECRET_ENV_PREFIX
    return None


def _models_error(raw: Any) -> Optional[str]:
    if raw is None:
        return None
    if not isinstance(raw, list):
        return "must be a list of strings"
    if len(raw) > MODELS_MAX_COUNT:
        return "must hold at most %d items" % MODELS_MAX_COUNT
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            return "every model must be a non-empty string"
        if len(item.strip()) > MODEL_MAX_LEN:
            return "every model must be at most %d characters" \
                   % MODEL_MAX_LEN
    return None


def _clean_models(raw: list) -> list:
    """Trim + dedupe keeping order: the sync path
    (storage/providers.sync_models) always dedupes, so the manual
    create/patch paths now do too — silently, no 400 on duplicates."""
    return list(dict.fromkeys(m.strip() for m in raw))


def _secret_value_error(raw: Any) -> Optional[str]:
    """Secret_value is the write-only secret field."""
    if not isinstance(raw, str):
        return "must be a string"
    if len(raw) > SECRET_VALUE_MAX_LEN:
        return "must be at most %d characters" % SECRET_VALUE_MAX_LEN
    return None


def _reject_secret_value(body: dict, fields: Dict[str, str]) -> None:
    """Legacy secret-shaped fields OTHER than secret_value are never
    accepted (canon): a deliberate attempt is a validation
    error, not a silent ignore."""
    for name in ("secret", "api_key", "key"):
        if name in body:
            fields[name] = ("secret values are never accepted here; "
                            "use the write-only secret_value field")


def _preset_defaults(body: dict) -> dict:
    """Resolve the preset parameter of a create request.

    preset=custom|openrouter|openrouter_free (default custom). The
    preset only PRE-FILLS name/base_url/free_filter — explicit values
    in the body still win (the admin may edit the URL — by design:
    «можно и поменять при желании»). An unknown preset is a 400-grade
    validation error, raised by the caller through the returned dict.
    the resolved preset id travels back as "preset_id" so
    the create path can stamp the catalog avatar (the preset field is
    NOT a wire field — no client avatar override at create).
    """
    raw = body.get("preset")
    if raw is None:
        raw = PRESET_CUSTOM
    if not isinstance(raw, str) or raw.strip().lower() not in PRESETS:
        return {"__error": "must be one of: %s"
                % ", ".join(sorted(PRESETS))}
    preset = PRESETS[raw.strip().lower()]
    resolved = {"preset_id": raw.strip().lower()}
    if "name" not in body and preset["name"]:
        resolved["name"] = preset["name"]
    if "base_url" not in body and preset["base_url"]:
        resolved["base_url"] = preset["base_url"]
    if "free_filter" not in body:
        resolved["free_filter"] = preset["free_filter"]
    return resolved


def _secret_row_fields(provider) -> dict:
    """The secret-related answer fields: never a value —
    secret_set (usable secret exists), secret_display (ciphertext
    mask), secret_stored, archived (v5 stamp)."""
    env_live = bool(provider.secret_env) and \
        (upstream.env_secret(provider.secret_env) is not None)
    return {
        "secret_set": bool(provider.secret_enc) or env_live,
        "secret_stored": bool(provider.secret_enc),
        "secret_display": secrets_service.mask_enc(provider.secret_enc),
        "archived": bool(provider.archived_at),
        "archived_at": provider.archived_at,
    }


def _row(provider) -> dict:
    row = {
        "id": provider.id,
        "name": provider.name,
        "base_url": provider.base_url,
        "models": provider.models,
        "allowed_models": provider.allowed_models,
        "enabled": provider.enabled == 1,
        "secret_env": provider.secret_env,
        "created_at": provider.created_at,
        "free_filter": provider.free_filter == 1,
        "avatar": provider.avatar,
    }
    row.update(_secret_row_fields(provider))
    return row


def handle_list(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/providers — envelope list; ?enabled=true|false filters."""
    raw = (query_get(request.query, "enabled") or "").strip().lower()
    enabled = None
    if raw:
        if raw in _TRUE:
            enabled = True
        elif raw in _FALSE:
            enabled = False
        else:
            raise ApiError("request has invalid fields",
                           code="validation_error", http_status=400,
                           details={"fields": {
                               "enabled": "must be a boolean"}})
    with context.db_lock:
        items = [_row(p) for p in providers_store.list_providers(context.db)]
    if enabled is not None:
        items = [item for item in items if item["enabled"] == enabled]
    return 200, {"ok": True, "data": {"items": items, "total": len(items)}}


def handle_create(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/providers — create; the wire answer never
    contains a secret value (only the env variable name + secret_set).
    the optional `preset` field pre-fills name/base_url
    and (openrouter_free) the free price filter.: a provider
    created from a non-custom preset also gets the brand logo copied
    into its avatar (custom stays on the name initial); the stamp
    happens once — a later avatar delete does NOT resurrect it."""
    body = parse_json_body(request.raw_body)
    fields: Dict[str, str] = {}

    preset = _preset_defaults(body)
    if "__error" in preset:
        raise _validation_error({"preset": preset["__error"]})
    if "name" in preset:
        body.setdefault("name", preset["name"])
    if "base_url" in preset:
        body.setdefault("base_url", preset["base_url"])
    free_filter = preset.get("free_filter", False)
    if "free_filter" in body:
        if not isinstance(body["free_filter"], bool):
            fields["free_filter"] = "must be a boolean"
        else:
            free_filter = body["free_filter"]

    name = None
    name_err = _name_error(body.get("name"))
    if name_err:
        fields["name"] = name_err
    else:
        name = body["name"].strip()

    base_url = None
    url_err = _base_url_error(body.get("base_url"))
    if url_err:
        fields["base_url"] = url_err
    else:
        base_url = body["base_url"].strip()

    secret_env = ""
    secret_err = _secret_env_error(body.get("secret_env"))
    if secret_err:
        fields["secret_env"] = secret_err
    elif body.get("secret_env") is not None:
        secret_env = body["secret_env"].strip()

    models_err = _models_error(body.get("models"))
    if models_err:
        fields["models"] = models_err

    # allowed_models is optional at create; omitted (=None)
    # means "everything listed". Same shape rules as models.
    allowed_models_arg = None
    if body.get("allowed_models") is not None:
        allowed_err = _models_error(body.get("allowed_models"))
        if allowed_err:
            fields["allowed_models"] = allowed_err
        else:
            allowed_models_arg = _clean_models(body["allowed_models"])

    # write-only secret_value ("" = no secret; the value
    # is encrypted BEFORE any row exists and never echoed)
    secret_value = ""
    if body.get("secret_value") is not None:
        value_err = _secret_value_error(body["secret_value"])
        if value_err:
            fields["secret_value"] = value_err
        else:
            secret_value = body["secret_value"]
    if secret_value and not (os.environ.get(secrets_service.ENV_KEY)
                             or "").strip():
        fields["secret_value"] = (
            "cannot store a secret: %s is not configured"
            % secrets_service.ENV_KEY)

    if not isinstance(body.get("enabled", True), bool):
        fields["enabled"] = "must be a boolean"

    _reject_secret_value(body, fields)
    if fields:
        raise _validation_error(fields)

    secret_enc = ""
    if secret_value:
        secret_enc = secrets_service.encrypt(secret_value)

    with context.db_lock:
        if providers_store.find_provider(context.db, name) is not None:
            raise ApiError("provider name already exists: %s" % name,
                           code="already_exists", http_status=409,
                           details={"name": name})
        models_list = _clean_models(body.get("models") or [])
        if allowed_models_arg is not None:
            foreign = [m for m in allowed_models_arg
                       if m not in models_list]
            if foreign:
                raise ApiError(
                    "allowed_models has models not in models: %s"
                    % ", ".join(foreign),
                    code="validation_error", http_status=400,
                    details={"fields": {"allowed_models":
                             "must be a subset of models"},
                             "foreign": foreign})
        try:
            provider = providers_store.create_provider(
                context.db, name, base_url,
                models=models_list,
                enabled=body.get("enabled", True),
                secret_env=secret_env,
                allowed_models=allowed_models_arg,
                secret_enc=secret_enc,
                free_filter=free_filter)
        except sqlite3.IntegrityError:
            # a concurrent insert won the unique-name race
            raise ApiError("provider name already exists: %s" % name,
                           code="already_exists", http_status=409,
                           details={"name": name})
        # a provider born from a catalog preset starts with
        # the brand logo as its avatar (custom stays on the initial).
        # Fail-open: a missing/invalid catalog file logs and skips —
        # a logo never blocks a create. No client override exists at
        # create (avatar upload is a separate endpoint on the row).
        avatar_rel = PRESETS[preset["preset_id"]]["avatar"]
        if avatar_rel:
            avatar_url = avatars_service.install_preset_avatar(
                provider.id, avatar_rel)
            if avatar_url:
                provider = providers_store.update_provider(
                    context.db, provider.id, avatar=avatar_url)
            else:
                log_warning(
                    "preset avatar skipped for %s: static file missing"
                    " or invalid: %s" % (provider.id, avatar_rel))
    log_event("provider.create", "provider", provider.id,
              {"name": provider.name,
               "secret_env": provider.secret_env or "-",
               "secret_stored": bool(provider.secret_enc),
               "free_filter": provider.free_filter == 1,
               "preset": preset["preset_id"],
               "avatar": bool(provider.avatar)})
    return 201, {"ok": True, "data": _row(provider)}


def handle_patch(request, context, params=None) -> Tuple[int, dict]:
    """PATCH /v1/providers/{id} — partial update: base_url,
    models, enabled, secret_env; an explicit empty secret_env clears
    the binding (back to a local, header-less provider)."""
    body = parse_json_body(request.raw_body)
    fields: Dict[str, str] = {}
    updates: Dict[str, Any] = {}

    if "base_url" in body:
        err = _base_url_error(body["base_url"])
        if err:
            fields["base_url"] = err
        else:
            updates["base_url"] = body["base_url"].strip()

    if "models" in body:
        err = _models_error(body["models"])
        if err:
            fields["models"] = err
        else:
            updates["models"] = _clean_models(body["models"])

    # allowed_models — a list of strings; every entry must
    # be in the provider's (new, if patched together) models list.
    if "allowed_models" in body:
        err = _models_error(body["allowed_models"])
        if err:
            fields["allowed_models"] = err
        else:
            updates["allowed_models"] = _clean_models(body["allowed_models"])

    if "enabled" in body:
        if not isinstance(body["enabled"], bool):
            fields["enabled"] = "must be a boolean"
        else:
            updates["enabled"] = body["enabled"]

    # manual free_filter switch (the editor checkbox).
    if "free_filter" in body:
        if not isinstance(body["free_filter"], bool):
            fields["free_filter"] = "must be a boolean"
        else:
            updates["free_filter"] = body["free_filter"]

    if "secret_env" in body:
        err = _secret_env_error(body["secret_env"])
        if err:
            fields["secret_env"] = err
        else:
            updates["secret_env"] = (body["secret_env"] or "").strip()

    # secret_value — write-only; "" removes the stored
    # secret; a new value overwrites it (rotate). Never echoed.
    if "secret_value" in body:
        err = _secret_value_error(body["secret_value"])
        if err:
            fields["secret_value"] = err
        else:
            updates["secret_value"] = body["secret_value"]
    if "secret_value" in updates and updates["secret_value"] \
            and not (os.environ.get(secrets_service.ENV_KEY) or "").strip():
        fields["secret_value"] = (
            "cannot store a secret: %s is not configured"
            % secrets_service.ENV_KEY)

    if "name" in body:
        # name is identity: stable across stats and configs (
        # patch surface omits it on purpose) — a rename is create-new
        fields["name"] = ("name is immutable; create a new provider "
                          "instead")

    _reject_secret_value(body, fields)
    if fields:
        raise _validation_error(fields)
    patched = sorted(updates)  # for the event log, before any pop
    secret_rotate = updates.pop("secret_value", None)
    secret_rotated = secret_rotate is not None

    with context.db_lock:
        provider = providers_store.get_provider(context.db, params["id"])
        if provider is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
        if "allowed_models" in updates:
            # allowed must be a subset of the (new, if patched) models
            # list — foreign names are a 400
            models_list = updates.get("models", provider.models)
            foreign = [m for m in updates["allowed_models"]
                       if m not in models_list]
            if foreign:
                raise ApiError(
                    "allowed_models has models not in models: %s"
                    % ", ".join(foreign),
                    code="validation_error", http_status=400,
                    details={"fields": {"allowed_models":
                             "must be a subset of models"},
                             "foreign": foreign})
        elif "models" in updates:
            # manual edit of the models list (not a sync): keep the
            # allowed invariant by pruning entries the new list no
            # longer knows (same shape as the sync canon)
            updates["allowed_models"] = [m for m in provider.allowed_models
                                         if m in updates["models"]]
        if "enabled" in updates:
            # storage-level switch (set_enabled) — the update_provider
            # helper covers the text fields only
            providers_store.set_enabled(context.db, params["id"],
                                        updates.pop("enabled"))
        updated = providers_store.update_provider(
            context.db, params["id"], **updates)
        if secret_rotated:
            # encrypt AFTER the other updates committed: a failure
            # leaves the previous secret intact (no half-write)
            updated = providers_store.update_provider(
                context.db, params["id"],
                secret_enc=secrets_service.store_secret(
                    context.db, params["id"], secret_rotate))
    log_event("provider.update", "provider", updated.id,
              {"name": updated.name,
               "secret_env": updated.secret_env or "-",
               "patched": patched,
               "secret_rotated": secret_rotated,
               "secret_stored": bool(updated.secret_enc)})
    return 200, {"ok": True, "data": _row(updated)}


TEST_TIMEOUT_S = 5


def _resolve_secret(context, provider) -> Optional[str]:
    """The ONLY sanctioned secret read for outbound calls:
    services.secrets.resolve() — DB ciphertext first, then the
    one-shot legacy env migration. Never os.environ here."""
    return secrets_service.resolve(context.db, context.db_lock, provider)


def handle_test(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/providers/{id}/test — availability probe.

    GET {base_url}/v1/models with a 5s connect+read timeout (Bearer
    only when secret_env has a value). Unreachability is NOT a request
    error: the answer is 200 {reachable: false, error} with a safe
    error string (no secret values, no env contents). No data is
    changed by a test — except the one-shot legacy env→DB secret
    migration that resolve() performs on first use.
    """
    import time

    from services import upstream as upstream_service
    with context.db_lock:
        provider = providers_store.get_provider(context.db,
                                                params["id"])
    if provider is None:
        raise ApiError("provider not found: %s" % params["id"],
                       code="not_found", http_status=404)
    try:
        secret = _resolve_secret(context, provider)
    except secrets_service.SecretsKeyMissing as exc:
        raise secrets_key_error(exc, provider, emit_event=False)
    except secrets_service.SecretIntegrityError as exc:
        raise secret_integrity_error(provider, exc, emit_event=False)
    started = time.monotonic()
    try:
        models = upstream.get_models(
            provider.base_url, timeout=TEST_TIMEOUT_S,
            secret_env=provider.secret_env, secret_value=secret)
        latency_ms = int((time.monotonic() - started) * 1000)
        log_event("provider.test", "provider", provider.id,
                  {"reachable": True, "latency_ms": latency_ms,
                   "models_reported": len(models)})
        return 200, {"ok": True, "data": {
            "reachable": True,
            "latency_ms": latency_ms,
            "models_reported": len(models),
        }}
    except upstream.UpstreamError as exc:
        log_event("provider.test", "provider", provider.id,
                  {"reachable": False})
        return 200, {"ok": True, "data": {
            "reachable": False,
            "error": str(exc),
        }}


def handle_sync_models(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/providers/{id}/sync-models.

    Regular provider: GET {base_url}/v1/models, parse data[].id, apply
    the sync canon (new -> models only, gone -> dropped from both).
    free_filter=1 provider: the rich catalog is fetched, filtered to
    price-0/0 models and applied with auto_allow — new FREE models are
    immediately allowed, models that turned paid drop out of both
    lists and are reported as became_paid. Unreachable upstream ->
    502 upstream_error (a sync that cannot read the source must not
    pretend to succeed; the background loop is the fail-open path).
    """
    from services import upstream as upstream_service
    with context.db_lock:
        provider = providers_store.get_provider(context.db,
                                                params["id"])
    if provider is None:
        raise ApiError("provider not found: %s" % params["id"],
                       code="not_found", http_status=404)
    if provider.free_filter == 1:
        try:
            result = free_sync_service.sync_free_provider(context,
                                                          provider)
        except upstream.UpstreamError as exc:
            log_warning("sync-models failed for %s: %s"
                        % (provider.id, exc))
            raise ApiError("upstream provider failed: %s" % exc,
                           code="upstream_error", http_status=502)
        if result.get("became_paid"):
            log_warning(
                "sync-models %s: %d model(s) stopped being free and were"
                " removed from both lists: %s"
                % (provider.id, len(result["became_paid"]),
                   ", ".join(result["became_paid"])))
        log_event("provider.sync_models", "provider", provider.id,
                  {"fetched": result["fetched"],
                   "fetched_total": result["fetched_total"],
                   "added": len(result["added"]),
                   "disappeared": len(result["disappeared"]),
                   "became_paid": len(result["became_paid"]),
                   "free": True})
        return 200, {"ok": True, "data": result}
    try:
        secret = _resolve_secret(context, provider)
    except secrets_service.SecretsKeyMissing as exc:
        raise secrets_key_error(exc, provider, emit_event=False)
    except secrets_service.SecretIntegrityError as exc:
        raise secret_integrity_error(provider, exc, emit_event=False)
    try:
        fetched = upstream.get_models(
            provider.base_url, timeout=TEST_TIMEOUT_S,
            secret_env=provider.secret_env, secret_value=secret)
    except upstream.UpstreamError as exc:
        log_warning("sync-models failed for %s: %s" % (provider.id, exc))
        raise ApiError("upstream provider failed: %s" % exc,
                       code="upstream_error", http_status=502)
    with context.db_lock:
        result = providers_store.sync_models(context.db, provider.id,
                                             fetched)
    if result.get("disappeared"):
        log_warning(
            "sync-models %s: %d model(s) disappeared upstream and were"
            " removed from both lists: %s"
            % (provider.id, len(result["disappeared"]),
               ", ".join(result["disappeared"])))
    log_event("provider.sync_models", "provider", provider.id,
              {"fetched": result["fetched"], "added": len(result["added"]),
               "disappeared": len(result["disappeared"])})
    return 200, {"ok": True, "data": result}


def handle_archive(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/providers/{id}/archive: enabled=false +
    the archived_at stamp. The row and its usage history stay. 404
    for an unknown id; archiving an already-archived row is an
    idempotent stamp refresh."""
    with context.db_lock:
        if providers_store.get_provider(context.db, params["id"]) is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
        updated = providers_store.archive_provider(context.db,
                                                   params["id"])
    log_event("provider.archive", "provider", updated.id,
              {"name": updated.name})
    return 200, {"ok": True, "data": _row(updated)}


def handle_restore(request, context, params=None) -> Tuple[int, dict]:
    """POST /v1/providers/{id}/restore: enabled=true,
    archive stamp cleared — the provider serves traffic again."""
    with context.db_lock:
        if providers_store.get_provider(context.db, params["id"]) is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
        updated = providers_store.restore_provider(context.db,
                                                   params["id"])
    log_event("provider.restore", "provider", updated.id,
              {"name": updated.name})
    return 200, {"ok": True, "data": _row(updated)}


def handle_delete(request, context, params=None) -> Tuple[int, dict]:
    """DELETE /v1/providers/{id} — physical delete of an ARCHIVED
    provider only (admin cleanup). Not archived -> 409
    with the "archive first" hint; usage facts are kept and reported
    (usage_facts_left, the key-delete canon of). :
    the avatar file (if any) is removed with the row — it belongs to
    nobody else."""
    with context.db_lock:
        provider = providers_store.get_provider(context.db, params["id"])
        if provider is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
        try:
            result = providers_store.delete_archived_provider(
                context.db, params["id"])
        except providers_store.ProviderTransitionError as err:
            raise ApiError(str(err), code="illegal_status",
                           http_status=409)
    if provider.avatar:
        avatars_service.delete_avatar_file(provider.avatar)
    log_event("provider.delete", "provider", result["id"],
              {"name": result["name"],
               "usage_facts_left": result["usage_facts_left"]})
    return 200, {"ok": True, "data": result}


def _avatar_error(exc: avatars_service.AvatarError) -> ApiError:
    """AvatarError -> wire error: 413 for the size limit, 400 for
    everything else (type/shape/sanitizer rejections)."""
    status = 413 if exc.code == "too_large" else 400
    return ApiError(str(exc), code=exc.code, http_status=status)


def handle_avatar_upload(request, context, params=None
                         ) -> Tuple[int, dict]:
    """POST /v1/providers/{id}/avatar — {data_url} body.

    Limit 200 KB, types png/jpeg/webp/svg; SVG is sanitized before
    storage (scripts/event handlers/external refs never reach disk,
     — upload surface). The answer is the refreshed provider
    row; the avatar field carries the public /avatars/... URL path
    (served by server.py from var/avatars).
    """
    body = parse_json_body(request.raw_body)
    raw_avatar = body.get("data_url")
    if not isinstance(raw_avatar, str) or not raw_avatar:
        raise _validation_error(
            {"data_url": "must be a base64 data URL string"})
    with context.db_lock:
        provider = providers_store.get_provider(context.db,
                                                params["id"])
        if provider is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
    try:
        mime, payload = avatars_service.parse_data_url(raw_avatar)
        avatar_url = avatars_service.save_avatar(provider.id, mime,
                                                 payload)
    except avatars_service.AvatarError as exc:
        raise _avatar_error(exc)
    with context.db_lock:
        updated = providers_store.update_provider(
            context.db, provider.id, avatar=avatar_url)
        if updated is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
    log_event("provider.avatar", "provider", updated.id,
              {"mime": mime, "bytes": len(payload)})
    return 200, {"ok": True, "data": _row(updated)}


def handle_avatar_delete(request, context, params=None
                         ) -> Tuple[int, dict]:
    """DELETE /v1/providers/{id}/avatar — remove the
    stored file and null the column; the UI falls back to the name
    initial. Idempotent: deleting an avatar-less provider is a no-op
    200. (by design): the preset logo is stamped ONCE at
    creation — after a delete the row stays avatar-less (the initial
    shows), NOT the preset logo again; to get the brand mark back,
    re-create the provider or upload a file (the edit-modal hint says
    the same)."""
    with context.db_lock:
        provider = providers_store.get_provider(context.db,
                                                params["id"])
        if provider is None:
            raise ApiError("provider not found: %s" % params["id"],
                           code="not_found", http_status=404)
        if provider.avatar:
            avatars_service.delete_avatar_file(provider.avatar)
            provider = providers_store.update_provider(
                context.db, provider.id, avatar="")
            if provider is None:
                raise ApiError("provider not found: %s" % params["id"],
                               code="not_found", http_status=404)
    log_event("provider.avatar_remove", "provider", provider.id,
              {"name": provider.name})
    return 200, {"ok": True, "data": _row(provider)}


PREVIEW_TIMEOUT_S = 8  # picker page fetch: generous for big catalogs


def handle_models_preview(request, context, params=None
                          ) -> Tuple[int, dict]:
    """POST /v1/providers/models-preview —
    the picker's live listing: GET {base_url}/models with the SAME
    path canon as Test/Sync (_endpoint), returning the model ids for
    the checkbox list. The cap is the picker's own PREVIEW_PAGE_MAX
    (1000, — the whole live catalog, sync keeps the 014 cap
    of 256); the answer adds the meta pair total (the UNCAPPED catalog
    size) + truncated, so the UI can show "shown N of M" when the cap
    cut the tail. Nothing is stored — this is a read-only probe.

    The secret comes as the write-only secret_value field (the Add
    dialog has no provider row yet) or, for the Edit dialog, from an
    optional provider_id whose stored/legacy secret is resolved via
    services.secrets (canon of handle_test). The value never travels
    with an exception or the answer.
    """
    body = parse_json_body(request.raw_body)
    fields: Dict[str, str] = {}
    raw_base_url = body.get("base_url")
    url_err = _base_url_error(raw_base_url)
    if url_err:
        fields["base_url"] = url_err
    secret_value = None
    if body.get("secret_value") is not None:
        value_err = _secret_value_error(body["secret_value"])
        if value_err:
            fields["secret_value"] = value_err
        else:
            secret_value = body["secret_value"]
    provider = None
    if body.get("provider_id") is not None:
        if not isinstance(body["provider_id"], str) or not \
                body["provider_id"].strip():
            fields["provider_id"] = "must be a non-empty string"
        else:
            with context.db_lock:
                provider = providers_store.get_provider(
                    context.db, body["provider_id"].strip())
            if provider is None:
                raise ApiError(
                    "provider not found: %s" % body["provider_id"],
                    code="not_found", http_status=404)
    _reject_secret_value(body, fields)
    if fields:
        raise _validation_error(fields)
    if secret_value is None and provider is not None:
        try:
            secret_value = _resolve_secret(context, provider)
        except secrets_service.SecretsKeyMissing as exc:
            raise secrets_key_error(exc, provider, emit_event=False)
        except secrets_service.SecretIntegrityError as exc:
            raise secret_integrity_error(provider, exc, emit_event=False)
    base_url = str(raw_base_url).strip()
    try:
        models, catalog_total = upstream.get_models_preview(
            base_url, timeout=PREVIEW_TIMEOUT_S, secret_value=secret_value)
    except upstream.UpstreamError as exc:
        log_warning("models-preview failed for %s: %s" % (base_url, exc))
        raise ApiError("upstream provider failed: %s" % exc,
                       code="upstream_error", http_status=502)
    log_event("provider.models_preview", "provider",
              provider.id if provider else "-",
              {"base_url": base_url, "models": len(models),
               "catalog_total": catalog_total})
    return 200, {"ok": True, "data": {"models": models,
                                      "total": catalog_total,
                                      "truncated":
                                          len(models) < catalog_total}}


def handle_models_available(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/models/available — the UI summary list.

    Every allowed model of every ENABLED provider as
    [{model, provider_id, provider_name}] in (created_at, id) provider
    order — the source for the Issue-key modal and the Usage filter.
    """
    items = []
    with context.db_lock:
        for provider in providers_store.list_providers(context.db):
            if provider.enabled != 1:
                continue
            for model in provider.allowed_models:
                items.append({"model": model,
                              "provider_id": provider.id,
                              "provider_name": provider.name,
                              "free": provider.free_filter == 1})
    return 200, {"ok": True, "data": {"items": items,
                                      "total": len(items)}}

