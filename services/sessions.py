"""Portal session tokens: own HMAC signing, stdlib only.

A session token is ``base64url(payload_json) + "." + hmac_hex`` where
the payload is {"uid", "exp", "sv"} — user id, an expiry timestamp
(12h canon) and the session_version the token was signed with
(a missing "sv" from pre-v8 tokens verifies as version 1). No
JWT libraries: the format is intentionally minimal,
verification is constant-time, and an expired/tampered token is just
"no session".

The signing secret comes from MYAPI_SESSION_SECRET (local
secrets live in the env config). When it is not configured, an
ephemeral per-process secret is generated with a warning — sessions
then simply do not survive a restart, which keeps a local dev server
usable without prep work; a production-ish setup sets the variable.

Cookies: HttpOnly + SameSite=Strict + Path=/. Secure is
added only when the caller knows the request arrived over HTTPS (the
loopback + X-Forwarded-Proto: https canon of services/login_guard.py,
): behind the local nginx TLS terminator the cookie
must not travel over plain HTTP.
"""

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from typing import Optional, Tuple

from api.http import log_warning

SESSION_COOKIE = "myapi_session"
SESSION_TTL_SECONDS = 12 * 60 * 60  # 12h
_SECRET_ENV_VAR = "MYAPI_SESSION_SECRET"


def resolve_secret(explicit: str = "") -> str:
    """Signing secret for the context: explicit value wins, then env,
    then an ephemeral fallback (warned once per resolve)."""
    if explicit:
        return explicit
    from_env = (os.environ.get(_SECRET_ENV_VAR) or "").strip()
    if from_env:
        return from_env
    log_warning(
        "%s is not set — using an ephemeral session secret "
        "(portal sessions reset on server restart)" % _SECRET_ENV_VAR)
    return secrets.token_hex(32)


def sign(user_id: str, secret: str, ttl_seconds: int = SESSION_TTL_SECONDS,
         now: Optional[float] = None, session_version: int = 1) -> str:
    """Signed token for `user_id`, valid for `ttl_seconds`.

    session_version rides in the payload as "sv" (the
    portal passes the user row's current counter); the default 1 keeps
    the older two- and three-argument call shapes byte-compatible."""
    payload = json.dumps(
        {"uid": user_id, "exp": int((now if now is not None else time.time())
                                    + ttl_seconds),
         "sv": int(session_version)},
        separators=(",", ":")).encode("utf-8")
    body = base64.urlsafe_b64encode(payload).rstrip(b"=")
    signature = hmac.new(secret.encode("utf-8"), body,
                         hashlib.sha256).hexdigest()
    return (body.decode("ascii") + "." + signature)


def _verified_payload(token: str, secret: str,
                      now: Optional[float]) -> Optional[dict]:
    """Common parse for verify()/verify_session(): HMAC-checked JSON
    payload, or None. Malformed, wrongly signed or expired tokens all
    collapse to None — the caller answers a uniform 401 with no detail
    to probe. The WHOLE parse is guarded: non-ASCII
    garbage used to raise UnicodeEncodeError above the try block
    (body.encode before any protection) and turned portal requests
    into a 500."""
    try:
        if not token or "." not in token:
            return None
        body, _, signature = token.rpartition(".")
        if not body or not signature:
            return None
        expected = hmac.new(secret.encode("utf-8"), body.encode("ascii"),
                            hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected):
            return None
        padded = body + "=" * (-len(body) % 4)
        payload = json.loads(base64.urlsafe_b64decode(padded))
        user_id = payload["uid"]
        expires = int(payload["exp"])
    except (ValueError, TypeError, KeyError, UnicodeError):
        return None
    if not isinstance(user_id, str) or not user_id:
        return None
    current = now if now is not None else time.time()
    if current >= expires:
        return None
    # "sv" of a pre-v8 token is absent -> version 1
    try:
        version = int(payload.get("sv", 1))
    except (TypeError, ValueError):
        return None
    return {"uid": user_id, "exp": expires, "sv": version}


def verify(token: str, secret: str,
           now: Optional[float] = None) -> Optional[str]:
    """user_id for a valid, unexpired token; None otherwise."""
    payload = _verified_payload(token, secret, now)
    return payload["uid"] if payload else None


def verify_session(token: str, secret: str,
                   now: Optional[float] = None
                   ) -> Optional[Tuple[str, int]]:
    """(user_id, session_version) for a valid token; None otherwise
     — the portal gate compares the version against the
    user row and kills stale cookies (password change / disable)."""
    payload = _verified_payload(token, secret, now)
    if payload is None:
        return None
    return payload["uid"], payload["sv"]


def cookie_value(token: str, max_age: int = SESSION_TTL_SECONDS,
                 secure: bool = False) -> str:
    """Set-Cookie header value for a fresh session.

    secure=False returns the plain non-secure string; secure=True adds
    "; Secure" (HTTPS requests behind the TLS
    terminator)."""
    value = ("%s=%s; Path=/; HttpOnly; SameSite=Strict"
             % (SESSION_COOKIE, token))
    if secure:
        value += "; Secure"
    return value + ("; Max-Age=%d" % max_age)


def clear_cookie_value(secure: bool = False) -> str:
    """Set-Cookie header value that expires the session cookie."""
    value = "%s=; Path=/; HttpOnly; SameSite=Strict" % SESSION_COOKIE
    if secure:
        value += "; Secure"
    return value + "; Max-Age=0"


def token_from_cookie_header(cookie_header: str) -> str:
    """Extract the session token from a raw Cookie header ("" if absent)."""
    for part in (cookie_header or "").split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE:
            return value.strip()
    return ""
