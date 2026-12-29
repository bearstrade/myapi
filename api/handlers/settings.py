"""i18n settings API: the server-side Russian-localization
flag.

Two endpoints over the v3 `settings` table:
- GET /v1/i18n -> {enabled: bool} — public to both UIs (admin + user
  portal): the language switcher exists in a topbar only when this is
  true; no session is required to read it.
- PATCH /v1/settings/i18n {enabled: bool} — admin-only management of
  exactly this key; any other /v1/settings/{key} answers 404 (a
  reserved namespace for future settings).
"""

from typing import Tuple

from ..http import ApiError, envelope_ok, log_event, parse_json_body
from storage import settings as settings_store


def handle_i18n(request, context, params=None) -> Tuple[int, dict]:
    """GET /v1/i18n — {ok, data: {enabled}}."""
    with context.db_lock:
        enabled = settings_store.get_flag(context.db,
                                          settings_store.I18N_KEY)
    return 200, envelope_ok({"enabled": enabled})


def handle_settings_patch(request, context, params=None) -> Tuple[int, dict]:
    """PATCH /v1/settings/{key} — only {key} == i18n exists today.

    Any other key answers 404: the /v1/settings/* namespace is a
    reserved whitelist for future settings, not an open
    key/value writer.
    """
    key = (params or {}).get("key", "")
    if key != "i18n":
        raise ApiError("no such setting: %s" % key,
                       code="not_found", http_status=404)
    body = parse_json_body(request.raw_body)
    enabled = body.get("enabled")
    if not isinstance(enabled, bool):
        raise ApiError("field 'enabled' must be a boolean",
                       code="validation_error", http_status=400,
                       details={"fields": {"enabled": "must be a boolean"}})
    with context.db_lock:
        settings_store.set_flag(context.db, settings_store.I18N_KEY,
                                enabled)
        enabled = settings_store.get_flag(context.db,
                                          settings_store.I18N_KEY)
    log_event("update", "settings", settings_store.I18N_KEY,
              {"enabled": enabled})
    return 200, envelope_ok({"enabled": enabled})
