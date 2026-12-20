"""HTTP helpers: logging, request envelope, JSON codecs.

Response canon of the skeleton (applied literally):
- /health returns its bare payload {"status", "version", "db"};
- 501 stubs and errors return {"error": {"code", ...}} JSON;
- envelope_ok/envelope_error follow the shared envelope shape
  ({ok, data}/{ok, error}) — unit tests (test_http.py) pin the shapes.

Logging is a single format to stderr, timestamps included; request
lines carry no bodies and no Authorization headers.
"""

import json
import logging
import sys
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

_LOG_FORMAT = "%(asctime)s %(levelname)s %(message)s"
_LOGGER = None


class ApiError(Exception):
    """An error with a wire representation: code + HTTP status."""

    def __init__(self, message: str, code: str = "error",
                 http_status: int = 500, details: Optional[dict] = None):
        super().__init__(message)
        self.message = message
        self.code = code
        self.http_status = http_status
        self.details = details

    def to_dict(self) -> dict:
        error = {"code": self.code, "message": self.message}
        if self.details:
            error["details"] = self.details
        return error

    def to_payload(self) -> dict:
        """The bare error envelope used by all skeleton error paths."""
        return {"error": self.to_dict()}


def get_logger() -> logging.Logger:
    """Process-wide logger (stderr only; a file handler is a later task)."""
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER
    logger = logging.getLogger("myapi")
    logger.setLevel(logging.INFO)
    logger.propagate = False
    formatter = logging.Formatter(_LOG_FORMAT, datefmt="%Y-%m-%d %H:%M:%S")
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    _LOGGER = logger
    return logger


def log_info(msg: str) -> None:
    get_logger().info(msg)


def log_warning(msg: str) -> None:
    get_logger().warning(msg)


def log_error(msg: str) -> None:
    get_logger().error(msg)


# ── Request ──────────────────────────────────────────────────────────
@dataclass
class Request:
    """Normalized HTTP request (independent of http.server internals)."""

    method: str
    path: str
    query: dict = field(default_factory=dict)    # parsed query string
    headers: dict = field(default_factory=dict)  # lowercase keys
    raw_body: str = ""
    raw_bytes: bytes = b""
    body: Optional[dict] = None                  # parsed JSON, when needed
    client_ip: str = ""

    def header(self, name: str, default: str = "") -> str:
        return self.headers.get(name.lower(), default) or default


def query_get(query: dict, name: str,
              default: Optional[str] = None) -> Optional[str]:
    """Return one query value or reject repeated parameters."""
    value = query.get(name, default)
    if isinstance(value, list):
        raise ApiError("duplicate query parameter",
                       code="validation_error", http_status=400)
    return value


# ── shared query validation (used by the usage contours;,
#     — one canon, no copy-paste) ──────────────────────────────────────
def validation_error(fields: dict) -> ApiError:
    """400 with the list of offending fields."""
    return ApiError("request has invalid fields", code="validation_error",
                    http_status=400, details={"fields": fields})


def valid_date_param(name: str, raw: Optional[str], fields: dict) -> Optional[str]:
    """ISO date (YYYY-MM-DD) or None; a bad value is noted in `fields`."""
    if raw is None or raw == "":
        return None
    try:
        datetime.strptime(raw, "%Y-%m-%d")
    except ValueError:
        fields[name] = "must be an ISO date (YYYY-MM-DD)"
    return raw


def bound_int_param(name: str, raw: Optional[str], default: int,
                    minimum: int, maximum: int, fields: dict) -> int:
    """Integer within [minimum, maximum] with a default; a bad value is
    noted in `fields` (collect everything, then raise once)."""
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        fields[name] = "must be an integer"
        return default
    if value < minimum or value > maximum:
        fields[name] = "must be between %d and %d" % (minimum, maximum)
    return value


def parse_json_body(raw: str) -> dict:
    """Parse a JSON object body. Empty body -> {}; anything else that is
    not a JSON object raises ApiError(400, "bad_json")."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except (ValueError, TypeError):
        raise ApiError("request body must be valid JSON",
                       code="bad_json", http_status=400)
    if not isinstance(data, dict):
        raise ApiError("request body must be a JSON object",
                       code="bad_json", http_status=400)
    return data


# ── Response ─────────────────────────────────────────────────────────
def envelope_ok(data) -> dict:
    """Success envelope {ok: true, data} (the shared envelope shape)."""
    return {"ok": True, "data": data}


def envelope_error(err: ApiError) -> dict:
    """Error envelope {ok: false, error} (the shared envelope shape)."""
    return {"ok": False, "error": err.to_dict()}


def json_bytes(payload: dict) -> bytes:
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@dataclass
class RawResponse:
    """Raw (non-envelope) response: body bytes + content type."""

    body: bytes
    content_type: str = "text/plain; charset=utf-8"
    filename: str = ""
    headers: dict = field(default_factory=dict)


@dataclass
class StreamingResponse:
    """Streaming response: the server writes chunks as they arrive
    (SSE contour; class pinned here)."""

    body_iter: object
    content_type: str = "text/event-stream; charset=utf-8"
    headers: dict = field(default_factory=dict)


# ── Request logging ──────────────────────────────────────────────────
def log_request(method: str, path: str, status: int, latency_ms: float,
                ok: bool) -> None:
    """One line per API request — no bodies, no Authorization headers."""
    log_info("api %s %s -> %s ok=%s %dms" % (
        method, path, status, "yes" if ok else "no", int(latency_ms)))


def log_event(action: str, entity: str, entity_id: str = "",
              details: Optional[dict] = None) -> None:
    line = "event action=%s entity=%s id=%s %s" % (
        action, entity, entity_id or "-",
        json.dumps(details or {}, ensure_ascii=False))
    log_info(line)
