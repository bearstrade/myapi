"""Proxy endpoint POST /v1/chat/completions.

Flow canon: Bearer gate (401 key_invalid / 403 key_revoked) -> body
validation (400) -> model -> provider resolve (404 with the available
list) -> limit pre-gate (429, UX only — atomicity is enforced at spend
time) -> upstream call (502 upstream_error on connection failure) ->
transparent transit (raw JSON bytes, or SSE chunk-by-chunk) -> usage
fact ALWAYS recorded: zeros when the provider gave no usage (never
approximated, p.6), spend skipped + logged when the key was
revoked mid-flight.

The plaintext key never reaches logs; upstream error bodies are logged,
the client gets envelopes without internals (p.5).
"""

import http.client
import json
import socket
from datetime import datetime, timezone
from typing import Any, Dict, Tuple

from ..errors import secret_integrity_error, secrets_key_error
from ..http import (ApiError, RawResponse, StreamingResponse, json_bytes,
                    log_event, log_warning, parse_json_body)
from models import UsageFact
from services import secrets as secrets_service
from services import upstream
from storage import auth, providers as providers_store, usage as usage_store


def _bearer_secret(request) -> str:
    """Extract the secret from `Authorization: Bearer <secret>` (401s)."""
    raw = request.header("authorization")
    if not raw:
        raise ApiError("missing Bearer key", code="key_invalid",
                       http_status=401)
    parts = raw.split(None, 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        raise ApiError("malformed Authorization header", code="key_invalid",
                       http_status=401)
    return parts[1].strip()


def _authorize_key(request, context):
    """Shared Bearer gate of the OpenAI-compatible contour
    (/v1/models answers exactly like /v1/chat/completions):
    401 key_invalid / 403 key_frozen / 403 key_revoked."""
    secret = _bearer_secret(request)
    with context.db_lock:
        key, reason = auth.authorize(context.db, secret)
    if key is None:
        if reason == "frozen":
            # admin pause: distinct from revoked so the user
            # sees the key is temporarily suspended, not dead
            raise ApiError("key is frozen by admin", code="key_frozen",
                           http_status=403)
        if reason == "revoked":
            raise ApiError("key is revoked or archived", code="key_revoked",
                           http_status=403)
        raise ApiError("invalid or unknown key", code="key_invalid",
                       http_status=401)
    return key


def _validate_body(body: Any) -> Tuple[str, bool]:
    """{model, messages, stream?} — extra fields pass upstream as-is."""
    fields: Dict[str, str] = {}
    model = body.get("model")
    if not isinstance(model, str) or not model.strip():
        fields["model"] = "must be a non-empty string"
    messages = body.get("messages")
    if not isinstance(messages, list) or not messages:
        fields["messages"] = "must be a non-empty list"
    stream = body.get("stream", False)
    if not isinstance(stream, bool):
        fields["stream"] = "must be a boolean"
    if fields:
        raise ApiError("request has invalid fields", code="validation_error",
                       http_status=400, details={"fields": fields})
    return model.strip(), stream


def _resolve_provider(context, model: str, key):
    """model -> provider allowed to serve it FOR THIS KEY.

    A model resolves only when it is in the provider's `models` AND in
    its `allowed_models` (allowed = assignable to keys). When the key
    carries an explicit allowed_models list, the model must be there
    too. Returns (provider, not_allowed): not_allowed=True means the
    model exists on an enabled provider but is not permitted (not in
    the provider's allowed list, or not in this key's list) — the
    honest answer is 403 model_not_allowed, not 404.
    A model unknown to every enabled provider stays a plain 404.
    """
    with context.db_lock:
        for provider in providers_store.list_providers(context.db):
            if provider.enabled != 1 or model not in provider.models:
                continue
            if model not in provider.allowed_models:
                return None, True  # exists, provider does not allow it
            if key.allowed_models is not None \
                    and model not in key.allowed_models:
                return None, True  # exists, this key does not allow it
            return provider, False
    if key.allowed_models is not None and model in key.allowed_models:
        # the key explicitly carries this model, but no
        # enabled provider serves it anymore (e.g. it turned paid and
        # the free sync dropped it from the provider's lists). The
        # honest answer is 403 model_not_allowed — the key's list is
        # stale, the model name is not unknown to this key.
        return None, True
    return None, False


def _model_not_allowed(model: str, context) -> ApiError:
    with context.db_lock:
        available = sorted({m for p in providers_store.list_providers(context.db)
                            if p.enabled == 1 for m in p.allowed_models})
    return ApiError("model not allowed for this key: %s" % model,
                    code="model_not_allowed", http_status=403,
                    details={"model": model, "available": available})


def _model_not_found(model: str, context) -> ApiError:
    with context.db_lock:
        available = sorted({m for p in providers_store.list_providers(context.db)
                            if p.enabled == 1 for m in p.models})
    return ApiError("model not found: %s" % model, code="model_not_found",
                    http_status=404, details={"model": model,
                                              "available": available})


def _pre_gate(key) -> None:
    """UX-only pre-gate (p.4): 429 when a remaining is <= 0.

    429 (not 402): 402 implies money semantics; the limits are token
    quotas and OpenAI-style clients already treat 429 as quota/rate.
    Not atomic by design — the spend UPDATE decides at fact time.
    """
    exhausted = []
    if key.limit_in is not None and key.limit_in - key.spent_in <= 0:
        exhausted.append("in")
    if key.limit_out is not None and key.limit_out - key.spent_out <= 0:
        exhausted.append("out")
    if not exhausted:
        return
    remaining_in = (None if key.limit_in is None
                    else max(0, key.limit_in - key.spent_in))
    remaining_out = (None if key.limit_out is None
                     else max(0, key.limit_out - key.spent_out))
    raise ApiError("token limit exhausted: %s" % "+".join(exhausted),
                   code="limit_exhausted", http_status=429,
                   details={"remaining_in": remaining_in,
                            "remaining_out": remaining_out})


def _tokens_from_usage(usage: Any) -> Tuple[int, int, int]:
    """(tokens_in, tokens_out, cache_read); cache_read is INSIDE
    tokens_in (invariant) — clamped, never added on top."""
    if not isinstance(usage, dict):
        return 0, 0, 0
    tokens_in = max(0, int(usage.get("prompt_tokens") or 0))
    tokens_out = max(0, int(usage.get("completion_tokens") or 0))
    details = usage.get("prompt_tokens_details")
    cache = 0
    if isinstance(details, dict):
        cache = max(0, int(details.get("cached_tokens") or 0))
    cache = max(0, min(cache, tokens_in))
    return tokens_in, tokens_out, cache


def _tokens_from_body(body: bytes) -> Tuple[int, int, int]:
    try:
        obj = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        log_warning("upstream 200 body is not JSON — usage counted as zeros")
        return 0, 0, 0
    usage = obj.get("usage") if isinstance(obj, dict) else None
    return _tokens_from_usage(usage)


def _record(context, key, provider_id: str, model: str,
            tokens_in: int, tokens_out: int, cache_read: int) -> None:
    """One atomic fact + spend; honest event when spend is skipped."""
    with context.db_lock:
        summary = usage_store.record_usage(
            context.db,
            UsageFact(key_id=key.id, provider_id=provider_id, model=model,
                      tokens_in=tokens_in, tokens_out=tokens_out,
                      cache_read=cache_read))
    log_event("usage.record", "api_key", key.id,
              {"mask": key.secret_mask, "model": model, "in": tokens_in,
               "out": tokens_out, "cache": cache_read,
               "spent_applied": summary["spent_applied"]})
    if not summary["spent_applied"]:
        log_event("usage.spent_skipped", "api_key", key.id,
                  {"mask": key.secret_mask,
                   "reason": "key no longer active at spend time"})


def _log_upstream_body(result) -> str:
    if isinstance(result, bytes):
        return result[:500].decode("utf-8", errors="replace")
    return repr(result)[:200]


def _sse_transit(context, key, provider, model: str, response):
    """SSE chunk-by-chunk (p.6); the fact lands in `finally`
    — on normal end, upstream drop, or client disconnect alike, with
    whatever usage actually arrived (zeros if none — never guessed)."""
    usage = None
    try:
        for payload in upstream.parse_chat_stream(response):
            if payload == "[DONE]":
                yield b"data: [DONE]\n\n"
                break
            try:
                obj = json.loads(payload)
            except ValueError:
                obj = None
            if isinstance(obj, dict) and obj.get("usage"):
                usage = obj["usage"]
            if not payload:
                continue  # empty `data:` keep-alive — no event, skip
            yield ("data: %s\n\n" % payload).encode("utf-8")
    except (socket.timeout, OSError, http.client.HTTPException) as exc:
        log_warning("upstream stream interrupted mid-flight: %s" % exc)
    finally:
        response.close()
        tokens_in, tokens_out, cache_read = _tokens_from_usage(usage)
        _record(context, key, provider.id, model,
                tokens_in, tokens_out, cache_read)


def handle_chat(request, context, params=None) -> Tuple[int, Any]:
    """POST /v1/chat/completions — the proxy contour."""
    key = _authorize_key(request, context)

    body = parse_json_body(request.raw_body)
    model, stream = _validate_body(body)

    provider, not_allowed = _resolve_provider(context, model, key)
    if not_allowed:
        # the model exists but is not permitted for this key:
        # honest 403, distinct from the 404 unknown-model case
        raise _model_not_allowed(model, context)
    if provider is None:
        raise _model_not_found(model, context)

    _pre_gate(key)

    payload = dict(body)
    if stream and "stream_options" not in payload:
        # accounting needs the final usage chunk (OpenAI stream_options)
        payload["stream_options"] = {"include_usage": True}

    try:
        status, upstream_headers, result = upstream.post_chat(
            provider.base_url, payload, stream=stream,
            secret_env=provider.secret_env,
            secret_value=secrets_service.resolve(
                context.db, context.db_lock, provider))
    except secrets_service.SecretsKeyMissing as exc:
        # the vault key is absent while a secret is needed
        raise secrets_key_error(exc, provider)
    except secrets_service.SecretIntegrityError as exc:
        raise secret_integrity_error(provider, exc)
    except upstream.UpstreamSecretMissing as exc:
        # honest 503: the env variable has no value; the
        # log carries the NAME only, never the value
        log_warning("provider %s secret %s has no value in env — 503"
                    % (provider.id, exc.secret_env))
        log_event("upstream.secret_missing", "provider", provider.id,
                  {"secret_env": exc.secret_env})
        raise ApiError("provider secret is not set in the environment",
                       code="provider_secret_missing", http_status=503)
    except upstream.UpstreamError as exc:
        log_warning("upstream %s failed for model %s: %s"
                    % (provider.base_url, model, exc))
        log_event("upstream.error", "provider", provider.id,
                  {"model": model})
        raise ApiError("upstream provider failed", code="upstream_error",
                       http_status=502)

    if status != 200:
        # provider-level rejection: transparent transit, no usage fact
        log_warning("upstream http %s for model %s: %s"
                    % (status, model, _log_upstream_body(result)))
        return status, RawResponse(
            body=result,
            content_type=upstream_headers.get(
                "content-type", "application/json; charset=utf-8"))

    if stream:
        iterator = _sse_transit(context, key, provider, model, result)
        return 200, StreamingResponse(
            body_iter=iterator, headers={"X-Accel-Buffering": "no"})

    tokens_in, tokens_out, cache_read = _tokens_from_body(result)
    _record(context, key, provider.id, model,
            tokens_in, tokens_out, cache_read)
    return 200, RawResponse(
        body=result,
        content_type=upstream_headers.get(
            "content-type", "application/json; charset=utf-8"))


def _provider_created_epoch(provider) -> int:
    """provider.created_at (ISO-8601 Z) -> int unix seconds; a malformed
    stamp answers 0 (never a 500 on a cosmetic metadata field)."""
    try:
        stamp = datetime.strptime(
            provider.created_at, "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=timezone.utc)
        return int(stamp.timestamp())
    except (ValueError, TypeError, OverflowError, OSError):
        return 0


def handle_models(request, context, params=None) -> Tuple[int, Any]:
    """GET /v1/models — OpenAI-compatible model listing.

    Open WebUI / OpenAI SDK / Cursor / Cline probe this right after the
    Bearer key is configured; without it they 404 and show no models.
    Same Bearer gate as /v1/chat/completions (shared _authorize_key).
    The answer is the CANONICAL OpenAI form — no {ok, data} envelope,
    exactly like the chat transit:

        {"object": "list", "data": [{"id", "object": "model",
                                     "created", "owned_by": "myapi"}]}

    Model set: enabled providers only, the intersection of the
    provider's models and allowed_models (the resolve canon),
    narrowed by the key's allowed_models when it carries one; deduped
    and sorted. Provider NAMES and secrets never travel (
    providers are invisible to users and unknown clients alike) —
    owned_by is the constant "myapi", created is the provider's
    creation stamp (max across providers serving the model, 0 when
    unparseable)."""
    key = _authorize_key(request, context)
    with context.db_lock:
        created_by_model: Dict[str, int] = {}
        for provider in providers_store.list_providers(context.db):
            if provider.enabled != 1:
                continue
            created = _provider_created_epoch(provider)
            allowed = provider.allowed_models or []
            for model in provider.models:
                if model not in allowed:
                    continue
                if key.allowed_models is not None \
                        and model not in key.allowed_models:
                    continue
                # a model served by several providers: the newest stamp
                # wins (deterministic; dedupe below is by model id)
                previous = created_by_model.get(model)
                if previous is None or created > previous:
                    created_by_model[model] = created
    items = [{"id": model, "object": "model",
              "created": created_by_model[model], "owned_by": "myapi"}
             for model in sorted(created_by_model)]
    payload = {"object": "list", "data": items}
    return 200, RawResponse(
        body=json_bytes(payload),
        content_type="application/json; charset=utf-8")
