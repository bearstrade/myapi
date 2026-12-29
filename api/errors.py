"""One mapping of the two provider-secret vault errors.

services.secrets.resolve() raises exactly two errors a caller must
map to an honest HTTP answer: SecretsKeyMissing (the vault key is
absent while a stored secret is needed) and SecretIntegrityError (the
stored secret does not verify under the current key). The mapping
used to live as two hand-written `except` branches in proxy.py and
portal.py (each also emitting a log_event) and as two private helpers
in providers.py (no log_event) — one mapping, written three ways
(no copy-paste). This module is the single place.

`emit_event` keeps the difference between the contours ON PURPOSE:
the proxy and the playground emit a `upstream.*` event, the admin
provider endpoints (test / sync-models / models-preview) never did —
so they pass emit_event=False. The order of the side effects is the
historical one: log_warning first, then log_event.

A LEAF module on purpose: it imports only api.http, the row type
Provider (models, stdlib-only) and services.secrets. api/http.py
itself must stay free of project imports — pulling services.secrets
INTO api/http.py closes an import cycle (services.secrets imports
api.http) and the first import through services.secrets dies with an
ImportError on the partially initialized module.

The secret VALUE never reaches the messages or the log: only the
exception text travels, exactly as before.
"""

from .http import ApiError, log_event, log_warning
from models import Provider
from services.secrets import ENV_KEY


def secrets_key_error(exc: Exception, provider: Provider,
                      emit_event: bool = True) -> ApiError:
    """503 secrets_key_missing: the vault key is absent/invalid while a
    secret-dependent call was made (the server stays alive)."""
    log_warning("secrets key problem: %s" % exc)
    if emit_event:
        log_event("upstream.secrets_key_missing", "provider",
                  provider.id, {})
    return ApiError("provider secrets key is not configured: %s" % ENV_KEY,
                    code="secrets_key_missing", http_status=503)


def secret_integrity_error(provider: Provider, exc: Exception,
                           emit_event: bool = True) -> ApiError:
    """500 secret_integrity_error: the stored secret does not verify
    under the current vault key."""
    log_warning("provider %s secret failed integrity check: %s"
                % (provider.id, exc))
    if emit_event:
        log_event("upstream.secret_integrity_error", "provider",
                  provider.id, {})
    return ApiError(
        "stored secret for provider %s is corrupted or was encrypted "
        "under a different %s; re-enter the secret to fix"
        % (provider.name, ENV_KEY),
        code="secret_integrity_error", http_status=500)
