"""Upstream HTTP client for OpenAI-compatible providers.

stdlib http.client only: connect timeout 5s, read timeout 600s (the
socket timeout is switched before the response read, p.5;
raised from 300s by in step with the deploy nginx
proxy_read_timeout 600s — long reasoning / slow local model loads must
not die at the 5th minute).

post_chat() keeps the proxy transparent: non-stream answers come back
as raw bytes (forwarded verbatim); stream=true answers come back as a
raw SSE line iterator (forwarded chunk-by-chunk, nothing buffered
whole). parse_chat_stream() turns raw lines into data payloads for
usage extraction and drops keep-alive comment lines.

External providers authorize with a Bearer header: the
secret VALUE is read from the process env by variable NAME on every
request (a value change applies without a restart), and is never
logged, returned or stored anywhere. A named-but-missing variable is
UpstreamSecretMissing (the proxy maps it to 503 provider_secret_missing).
"""

import http.client
import json
import os
import re
import socket
from typing import Iterable, List, Optional, Tuple
from urllib.parse import urlsplit

CONNECT_TIMEOUT_S = 5
READ_TIMEOUT_S = 600  #: nginx proxy_read_timeout 600s canon

# A base prefix ending in a version segment (/v1 … /v9) is already
# versioned: the tail is appended directly. The canon covers
# all single-digit versions — the Z.ai Coding Plan base
# https://api.z.ai/api/coding/paas/v4 must NOT get another /v1 glued
# on (that path 404s upstream). /v10 and friends stay unversioned
# (no known provider uses them; the narrow canon avoids surprises).
_VERSIONED_PREFIX_RE = re.compile(r"/v[1-9]$")


class UpstreamError(Exception):
    """Provider unreachable or protocol-broken (mapped to 502 upstream)."""


class UpstreamSecretMissing(Exception):
    """secret_env is set on the provider but the env holds no value
    (mapped to 503 provider_secret_missing; the VALUE never travels
    with this exception — only the variable name does)."""

    def __init__(self, secret_env: str):
        super().__init__("provider secret %s has no value in env"
                         % secret_env)
        self.secret_env = secret_env


def env_secret(secret_env: str) -> Optional[str]:
    """Value of a provider secret variable read from the process env
    AT CALL TIME (change without restart). Empty name ->
    None (local providers need no secret); missing or empty value ->
    None (caller decides: upstream raises, the API reports not-set)."""
    if not secret_env:
        return None
    return os.environ.get(secret_env) or None


def _split_base(base_url: str) -> Tuple[str, str, int, str]:
    target = base_url if "://" in base_url else "http://" + base_url
    parts = urlsplit(target)
    if parts.scheme not in ("http", "https"):
        raise UpstreamError("unsupported upstream scheme: %r" % parts.scheme)
    host = parts.hostname
    if not host:
        raise UpstreamError("upstream base_url has no host: %r" % base_url)
    port = parts.port or (443 if parts.scheme == "https" else 80)
    return parts.scheme, host, port, parts.path.rstrip("/")


def _endpoint(prefix: str, tail: str) -> str:
    """Build the request path from the base prefix (live canon,
    widened to /vN by).

    The early canon appended /v1/<tail> unconditionally — correct for a
    bare host like http://127.0.0.1:11434. OpenAI-SDK-style base URLs
    (https://openrouter.ai/api/v1) already carry the version segment,
    and doubling it (/v1/v1/models) is a 404 upstream. A prefix ending
    in a single-digit version segment (/v1 … /v9 — e.g. the Z.ai
    Coding Plan base .../coding/paas/v4) is therefore treated as
    versioned: the tail is appended directly.
    """
    if _VERSIONED_PREFIX_RE.search(prefix):
        return prefix + tail
    return prefix + "/v1" + tail


def post_chat(base_url: str, payload: dict, stream: bool = False,
              connect_timeout: float = CONNECT_TIMEOUT_S,
              read_timeout: float = READ_TIMEOUT_S,
              secret_env: str = "", secret_value: Optional[str] = None):
    """POST {base_url}/chat/completions with an OpenAI-form payload.

    The path is {base_url}/v1/chat/completions for a bare-host base
    URL; a base URL already ending in a version segment /v1…/v9
    (OpenAI-SDK style, the OpenRouter preset, the Z.ai coding /v4)
    gets /chat/completions appended directly (live canon,
    widened by: a doubled /v1 is a 404 upstream).

    The secret comes EITHER as secret_value (pre-resolved
    by services.secrets.resolve(); None means "no resolved secret —
    fall back to the legacy env read") or via the legacy secret_env
    env-read (at request time). A named variable
    with no value raises UpstreamSecretMissing BEFORE any connection is
    opened. Neither a resolved value nor an env value sends no
    Authorization header at all (local Ollama keeps working exactly
    as before).

    Returns (status, headers_dict, body):
    - stream=False -> body is the fully-read raw bytes;
    - stream=True, status 200 -> body is the live response object
      (iterable line by line; the CALLER closes it);
    - any non-200 -> body is fully-read raw bytes (both modes).
    Connection-level failures raise UpstreamError.
    """
    if secret_value is None:
        secret_value = env_secret(secret_env)
    if secret_env and secret_value is None:
        raise UpstreamSecretMissing(secret_env)
    scheme, host, port, prefix = _split_base(base_url)
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=connect_timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=connect_timeout)
    path = _endpoint(prefix, "/chat/completions")
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json",
               "Content-Length": str(len(body))}
    if secret_value is not None:
        headers["Authorization"] = "Bearer %s" % secret_value
    if stream:
        headers["Accept"] = "text/event-stream"
    try:
        conn.request("POST", path, body=body, headers=headers)
        if conn.sock is not None:
            # connect timeout served its purpose; the response read
            # (slow model load + generation) gets the long read timeout
            # in BOTH modes — non-stream too (live-session regression:
            # a 14B model blew past the 5s connect timeout)
            conn.sock.settimeout(read_timeout)
        response = conn.getresponse()
        status = response.status
        resp_headers = {name.lower(): value
                        for name, value in response.getheaders()}
        if stream and status == 200:
            return status, resp_headers, response
        data = response.read()
        conn.close()
        return status, resp_headers, data
    except socket.timeout as exc:
        conn.close()
        raise UpstreamError(
            "upstream timeout (connect %.0fs / read %.0fs): %s"
            % (connect_timeout, read_timeout, exc)) from exc
    except (OSError, ValueError, http.client.HTTPException) as exc:
        conn.close()
        raise UpstreamError("upstream request failed: %s" % exc) from exc


def parse_chat_stream(lines: Iterable[bytes]):
    """Yield data payloads from raw SSE lines.

    Keep-alive comment lines (': ...') and blank lines are dropped;
    non-data fields are dropped; 'data: [DONE]' is yielded and ends
    the iteration. Payload text is forwarded verbatim otherwise.
    """
    for raw in lines:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line or line.startswith(":"):
            continue  # keep-alive comment — swallowed (pinned)
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        yield payload
        if payload == "[DONE]":
            return


MODELS_PAGE_MAX = 256  #  risk cap: no pagination in MVP

# OpenRouter's live catalog is large (400+ entries). The free filter
# must judge EVERY entry (freeness is per-model price), so
# the rich walk gets a separate, wider cap; regular id-only syncs of
# other providers keep the tighter cap.
RICH_PAGE_MAX = 512

# the model PICKER (models-preview) shows the whole live
# catalog so the admin can hand-pick from the tail — the cap matches
# OpenRouter's own page limit (1000); nothing is stored from a preview,
# so the anti-bloat canon for syncs does not apply here.
PREVIEW_PAGE_MAX = 1000


def _is_free(pricing) -> bool:
    """Free-by-price test (canon, fail-closed).

    True only when BOTH prompt and completion parse to float 0.0:
    "0"/"0.0000" strings qualify, "-1" router sentinels do not
    (dynamic delegation is not free). A missing, non-dict, non-numeric
    or partially-absent pricing is NOT free — a malformed catalog
    entry must never leak into a free card (fail-closed).
    """
    if not isinstance(pricing, dict):
        return False
    try:
        prompt = float(pricing.get("prompt"))
        completion = float(pricing.get("completion"))
    except (TypeError, ValueError):
        return False
    return prompt == 0.0 and completion == 0.0


def _fetch_models_payload(base_url: str, timeout: float,
                          secret_env: str,
                          secret_value: Optional[str]) -> list:
    """GET {base_url}/models (path canon: _endpoint) and return the
    raw data[] entries.

    Shared by get_models (ids only) and get_models_rich (ids with
    pricing). Authorization, transport and shape errors follow the
    get_models canon: UpstreamError on any failure, and the VALUE of
    the secret never travels with the exception.
    """
    if secret_value is None:
        secret_value = env_secret(secret_env)
    scheme, host, port, prefix = _split_base(base_url)
    if scheme == "https":
        conn = http.client.HTTPSConnection(host, port, timeout=timeout)
    else:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
    headers = {"Accept": "application/json"}
    if secret_value is not None:
        headers["Authorization"] = "Bearer %s" % secret_value
    try:
        conn.request("GET", _endpoint(prefix, "/models"), headers=headers)
        response = conn.getresponse()
        status = response.status
        data = response.read()
        conn.close()
    except (socket.timeout, OSError, ValueError,
            http.client.HTTPException) as exc:
        conn.close()
        raise UpstreamError("models request failed: %s" % exc) from exc
    if status != 200:
        raise UpstreamError("upstream answered HTTP %s for models"
                            % status)
    try:
        payload = json.loads(data.decode("utf-8", errors="replace"))
    except ValueError as exc:
        raise UpstreamError("upstream /v1/models body is not JSON") from exc
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise UpstreamError(
            "upstream /v1/models body has no data[] list (OpenAI form)")
    return entries


def _model_ids(entries: list, cap: int) -> List[str]:
    """Valid model ids from raw data[] entries, first `cap` entries
    only (shared by get_models / get_models_preview; canon:
    dicts with a non-empty string id, stripped, order kept)."""
    models = []
    for entry in entries[:cap]:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            name = entry["id"].strip()
            if name:
                models.append(name)
    return models


def get_models(base_url: str, timeout: float = 5.0,
               secret_env: str = "",
               secret_value: Optional[str] = None) -> List[str]:
    """GET {base_url}/models and parse the OpenAI form.

    The path is {base_url}/v1/models for a bare-host base URL; a base
    URL ending in /v1 gets /models appended directly (live
    canon — see _endpoint).

    Used by the provider Test and Sync models actions. Authorization
    is added only when a secret is available: secret_value
    pre-resolved by the caller or, when None, the legacy
    secret_env env-read (local Ollama needs none). The list is capped
    at MODELS_PAGE_MAX entries (upstream pagination is out of MVP
    scope). Any transport failure or non-200/non-JSON
    answer raises UpstreamError; the VALUE of the secret never
    travels with the exception.
    """
    entries = _fetch_models_payload(base_url, timeout, secret_env,
                                    secret_value)
    return _model_ids(entries, MODELS_PAGE_MAX)


def get_models_preview(base_url: str, timeout: float = 10.0,
                       secret_env: str = "",
                       secret_value: Optional[str] = None
                       ) -> Tuple[List[str], int]:
    """GET {base_url}/models for the picker — same source
    and error canon as get_models, but the cap is PREVIEW_PAGE_MAX
    (OpenRouter's own page limit) and the answer carries the UNCAPPED
    catalog size next to the (possibly capped) id list: (models,
    catalog_total). The UI renders "shown N of M" from the pair when
    catalog_total exceeds the cap. Nothing is stored — a read-only
    probe, so the sync canon (256, anti-bloat) stays untouched.
    """
    entries = _fetch_models_payload(base_url, timeout, secret_env,
                                    secret_value)
    models = _model_ids(entries, len(entries))
    return models[:PREVIEW_PAGE_MAX], len(models)


def get_models_rich(base_url: str, timeout: float = 10.0,
                    secret_env: str = "",
                    secret_value: Optional[str] = None) -> List[dict]:
    """GET {base_url}/models keeping pricing.

    Same source and error canon as get_models (path canon: see
    _endpoint), but every entry comes
    back as {id, pricing} with pricing passed through verbatim (string
    prices as the catalog holds them; parsing happens in _is_free).
    Used by the free-filter sync of OpenRouter-style providers; the
    walk covers up to RICH_PAGE_MAX entries so the price test sees
    the whole catalog.
    """
    entries = _fetch_models_payload(base_url, timeout, secret_env,
                                    secret_value)
    models = []
    for entry in entries[:RICH_PAGE_MAX]:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            name = entry["id"].strip()
            if name:
                pricing = entry.get("pricing")
                models.append({
                    "id": name,
                    "pricing": pricing if isinstance(pricing, dict) else {},
                })
    return models
