"""Route table and dispatcher (envelope canon from).

Registration only: handlers live in api/handlers/, business
logic in storage/. A route pattern may contain {name} segments matched
against a non-slash run (e.g. /v1/keys/{id}/revoke); matched values go
to the handler as a params dict. Handlers share the signature
(request, context, params=None).

Error canon: every error is {ok: false, error} via
envelope_error — validation 400, 404, 409 transitions, 501 stubs of
the future contours, dispatcher 404 and generic 500 (traceback only in
the log). /health keeps its bare minimal shape.
"""

import re
import sqlite3
import threading
import traceback
from dataclasses import dataclass, field
from typing import Callable, Optional, Protocol, Tuple

from .handlers import (export, health, keys, ops, portal, providers,
                       proxy, settings, stats, usage, users)
from .http import ApiError, envelope_error, log_error


class OpsHooks(Protocol):
    """Lifecycle callbacks server.main installs on AppContext (
    the field itself was typed in — it used to be a dynamic
    attribute, which static checkers flagged). api/handlers/ops.py
    duck-types the holder via getattr: restart is called with no args,
    upgrade completion with the checkout target string — hence the
    permissive ellipsis signature instead of a fixed arity."""

    graceful_restart: Callable[..., None]
    restart_after_upgrade: Callable[..., None]


@dataclass
class AppContext:
    """Everything a handler may need: open DB + resolved settings.

    db_lock guards the single shared SQLite connection under
    ThreadingHTTPServer (decision); every handler wraps its
    DB section in `with context.db_lock:`.

    session_secret signs portal session tokens; empty means
    "not resolved yet" — the portal handler then resolves it from
    MYAPI_SESSION_SECRET (or an ephemeral fallback) on first use and
    caches it here. server.main may also pre-fill it.
    """

    db: sqlite3.Connection
    db_path: str
    host: str
    port: int
    env_name: str
    debug: bool
    db_lock: threading.Lock = field(default_factory=threading.Lock)
    session_secret: str = ""
    # restart/upgrade hooks installed by server.main (OpsHooks shape);
    # None in unit tests — handlers degrade gracefully via getattr
    ops_hooks: Optional[OpsHooks] = None


def _compile(pattern: str):
    """'/v1/keys/{id}/revoke' -> (compiled regex, ['id'])."""
    names = []
    regex_parts = []
    for part in pattern.split("/"):
        if part.startswith("{") and part.endswith("}"):
            names.append(part[1:-1])
            regex_parts.append("([^/]+)")
        else:
            regex_parts.append(re.escape(part))
    return re.compile("^" + "/".join(regex_parts) + "$"), names


def _route(method: str, pattern: str, handler):
    regex, names = _compile(pattern)
    return (method, pattern, regex, names, handler)


def _not_found(request) -> Tuple[int, dict]:
    return 404, envelope_error(ApiError(
        "no such route", code="not_found", http_status=404,
        details={"route": "%s %s" % (request.method, request.path)}))


# Registration only. Every MVP route is live since —
# no 501 stubs remain. adds the users contour, the
# key freeze/delete cleanup and the read-only /portal/* contour.
# adds the i18n flag contour: public GET /v1/i18n and the whitelisted
# PATCH /v1/settings/{key}.
ROUTES = [
    _route("GET", "/health", health.handle_health),
    _route("POST", "/v1/keys", keys.handle_create),
    _route("GET", "/v1/keys", keys.handle_list),
    _route("GET", "/v1/keys/{id}", keys.handle_get),
    _route("POST", "/v1/keys/{id}/revoke", keys.handle_revoke),
    _route("POST", "/v1/keys/{id}/archive", keys.handle_archive),
    _route("POST", "/v1/keys/{id}/freeze", keys.handle_freeze),
    _route("POST", "/v1/keys/{id}/unfreeze", keys.handle_unfreeze),
    _route("DELETE", "/v1/keys/{id}", keys.handle_delete),
    _route("POST", "/v1/chat/completions", proxy.handle_chat),
    # OpenAI-compatible listing for Open WebUI / SDK /
    # Cursor / Cline (Bearer-gated; exact path, distinct from the
    # admin-only /v1/models/available below)
    _route("GET", "/v1/models", proxy.handle_models),
    _route("GET", "/v1/providers", providers.handle_list),
    _route("POST", "/v1/providers", providers.handle_create),
    # the model picker's live listing (read-only probe by
    # base_url+secret; must sit before the {id} action routes)
    _route("POST", "/v1/providers/models-preview",
           providers.handle_models_preview),
    # avatar upload/remove (files under var/avatars)
    _route("POST", "/v1/providers/{id}/avatar",
           providers.handle_avatar_upload),
    _route("DELETE", "/v1/providers/{id}/avatar",
           providers.handle_avatar_delete),
    _route("PATCH", "/v1/providers/{id}", providers.handle_patch),
    _route("POST", "/v1/providers/{id}/test", providers.handle_test),
    _route("POST", "/v1/providers/{id}/sync-models",
           providers.handle_sync_models),
    _route("POST", "/v1/providers/{id}/archive",
           providers.handle_archive),
    _route("POST", "/v1/providers/{id}/restore",
           providers.handle_restore),
    _route("DELETE", "/v1/providers/{id}", providers.handle_delete),
    _route("GET", "/v1/models/available",
           providers.handle_models_available),
    _route("GET", "/v1/usage", usage.handle_list),
    _route("GET", "/v1/usage/export", export.handle_export),
    _route("GET", "/v1/stats/summary", stats.handle_summary),
    _route("GET", "/v1/i18n", settings.handle_i18n),
    _route("PATCH", "/v1/settings/{key}", settings.handle_settings_patch),
    _route("POST", "/v1/users", users.handle_create),
    _route("GET", "/v1/users", users.handle_list),
    # display-name edit (must sit before the {id} action
    # routes — the regexes are exact anyway, order is documentation)
    _route("PATCH", "/v1/users/{id}", users.handle_patch),
    _route("POST", "/v1/users/{id}/password", users.handle_password),
    _route("POST", "/v1/users/{id}/disable", users.handle_disable),
    _route("POST", "/v1/users/{id}/enable", users.handle_enable),
    _route("POST", "/v1/users/{id}/delete", users.handle_delete),
    _route("POST", "/portal/login", portal.handle_login),
    _route("POST", "/portal/logout", portal.handle_logout),
    _route("GET", "/portal/me", portal.handle_me),
    _route("GET", "/portal/keys", portal.handle_keys),
    _route("GET", "/portal/usage", portal.handle_usage),
    # portal usability wave — summary card, export, playground
    _route("GET", "/portal/summary", portal.handle_summary),
    _route("GET", "/portal/usage/export", export.handle_portal_export),
    _route("POST", "/portal/playground", portal.handle_playground),
    # operations — version, upgrade, graceful restart
    _route("GET", "/v1/ops/version", ops.handle_version),
    _route("POST", "/v1/ops/upgrade", ops.handle_upgrade),
    _route("GET", "/v1/ops/upgrade/status", ops.handle_upgrade_status),
    _route("POST", "/v1/ops/restart", ops.handle_restart),
]


def handle(request, context: Optional[AppContext]) -> Tuple[int, dict]:
    """Dispatch one request; returns (http_status, json payload)."""
    try:
        for method, _pattern, regex, names, handler in ROUTES:
            if method != request.method:
                continue
            match = regex.match(request.path)
            if match is None:
                continue
            params = dict(zip(names, match.groups()))
            return handler(request, context, params)
        return _not_found(request)
    except ApiError as err:
        return err.http_status, envelope_error(err)
    except Exception:
        log_error("request failed: %s %s" % (request.method, request.path))
        log_error(traceback.format_exc())
        return 500, envelope_error(
            ApiError("internal server error", code="internal_error"))
