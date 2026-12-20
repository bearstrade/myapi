"""Login protection for POST /portal/login, stdlib only.

Two responsibilities, one small module :

1. Trusted-proxy header helpers. Behind the deploy nginx
   the server sees 127.0.0.1 instead of the client IP, and HTTPS
   arrives as plain HTTP with X-Forwarded-Proto: https. Both headers
   are trusted ONLY from a loopback peer (our own local nginx): a
   direct external client can spoof X-Real-IP / X-Forwarded-Proto
   freely, so its headers are ignored — X-Forwarded-For is not read
   at all (it is client-controlled at every hop).

2. A per-IP / per-username failed-login rate limiter: PBKDF2 costs
   ~120k iterations per attempt, so an unthrottled public login
   endpoint is both a brute-force hole and a CPU-DoS vector. Failed
   attempts are tracked in a sliding time window per ("ip", ip) and
   ("user", username); crossing the threshold locks the key for a
   lockout period. State is in-memory with a hard entries cap (an
   attacker rotating random usernames/IPs must not grow the dict
   without bounds — oldest entries are evicted past the cap). A
   process restart forgets the counters, which is acceptable for a
   personal proxy and keeps the module free of DB coupling.

The env knobs (MYAPI_LOGIN_MAX_ATTEMPTS / _WINDOW_S / _LOCKOUT_S /
_MAX_ENTRIES) are read at call time with safe defaults, so tests and
the operator can retune without touching the code.
"""

import math
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

LOOPBACK_IPS = ("127.0.0.1", "::1", "::ffff:127.0.0.1")

DEFAULT_MAX_ATTEMPTS = 5
DEFAULT_WINDOW_S = 300
DEFAULT_LOCKOUT_S = 900
DEFAULT_MAX_ENTRIES = 4096

_ENV_MAX_ATTEMPTS = "MYAPI_LOGIN_MAX_ATTEMPTS"
_ENV_WINDOW_S = "MYAPI_LOGIN_WINDOW_S"
_ENV_LOCKOUT_S = "MYAPI_LOGIN_LOCKOUT_S"
_ENV_MAX_ENTRIES = "MYAPI_LOGIN_MAX_ENTRIES"

_lock = threading.Lock()


@dataclass
class _Entry:
    """State of one rate key ("ip", ip) | ("user", username):
    locked_until — the active lockout deadline (0 = not locked);
    failures — timestamps inside the sliding window;
    last_seen — touch stamp for the entries-cap eviction (LRU)."""

    locked_until: float = 0.0
    failures: List[float] = field(default_factory=list)
    last_seen: float = 0.0


_states: Dict[Tuple[str, str], _Entry] = {}


def _int_env(name: str, default: int) -> int:
    """Env override read at call time; missing/garbage/non-positive
    values fall back to the safe default (never a crash, never 0)."""
    import os
    raw = (os.environ.get(name) or "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def max_attempts() -> int:
    return _int_env(_ENV_MAX_ATTEMPTS, DEFAULT_MAX_ATTEMPTS)


def window_seconds() -> int:
    return _int_env(_ENV_WINDOW_S, DEFAULT_WINDOW_S)


def lockout_seconds() -> int:
    return _int_env(_ENV_LOCKOUT_S, DEFAULT_LOCKOUT_S)


def max_entries() -> int:
    return _int_env(_ENV_MAX_ENTRIES, DEFAULT_MAX_ENTRIES)


# ── trusted-proxy helpers ────────────────────────────────────────────
def _is_loopback(ip: str) -> bool:
    """True ONLY for our own local peers: 127.0.0.1, ::1 and the
    IPv4-mapped ::ffff:127.0.0.1. An empty string is NOT loopback
    (unit-test requests carry no peer address and must not be treated
    as a trusted proxy hop)."""
    candidate = (ip or "").strip().lower()
    return candidate in LOOPBACK_IPS


def _sanitize_header(value: str) -> str:
    """Header value safe for logs/rate keys: no CR/LF, stripped."""
    return value.replace("\r", " ").replace("\n", " ").strip()


def real_client_ip(request) -> str:
    """The client IP for rate-limit keys — X-Real-IP from loopback ONLY.

    A loopback peer means "our nginx forwarded this": its X-Real-IP is
    the real client address (set by the deploy config, not by the
    client). A non-loopback peer talked to us directly — its declared
    headers mean nothing and are ignored; the socket peer address is
    the truth. No usable address at all collapses to "unknown" (unit
    tests; all such requests share one rate bucket, which is safe —
    stricter, not looser)."""
    peer = getattr(request, "client_ip", "") or ""
    if _is_loopback(peer):
        real = _sanitize_header(request.header("x-real-ip"))
        if real:
            return real
    return peer or "unknown"


def is_https_request(request) -> bool:
    """True only when OUR nginx (loopback peer) says the request came
    over HTTPS via X-Forwarded-Proto. An external peer declaring
    "X-Forwarded-Proto: https" is spoofing — no Secure cookie for it
    (fail-closed)."""
    peer = getattr(request, "client_ip", "") or ""
    if not _is_loopback(peer):
        return False
    proto = request.header("x-forwarded-proto").strip().lower()
    return proto == "https"


# ── rate limiter ─────────────────────────────────────────────────────
def _prune(entry: _Entry, now: float) -> None:
    """Drop failures that aged out of the sliding window (in place)."""
    horizon = now - window_seconds()
    entry.failures = [stamp for stamp in entry.failures
                      if stamp > horizon]


def _retry_after(entry: _Entry, now: float) -> int:
    """Whole seconds until the key may try again (>= 1): a lockout
    counts down to locked_until, a full window counts down to the
    oldest failure leaving the window."""
    if entry.locked_until > now:
        return max(1, math.ceil(entry.locked_until - now))
    if len(entry.failures) >= max_attempts():
        oldest = min(entry.failures)
        return max(1, math.ceil(oldest + window_seconds() - now))
    return 0


def _touch(key: Tuple[str, str], now: float) -> _Entry:
    """Get-or-create the state entry, refreshed for LRU eviction.
    Caller holds the lock."""
    entry = _states.get(key)
    if entry is None:
        entry = _Entry(last_seen=now)
        _states[key] = entry
    entry.last_seen = now
    # LRU refresh: re-insert so dict order = least-recently-used first
    _states.pop(key)
    _states[key] = entry
    _evict_over_cap()
    return entry


def _evict_over_cap() -> None:
    """Hard memory ceiling: past MYAPI_LOGIN_MAX_ENTRIES
    the least-recently-used entries are dropped until back under the
    cap. Eviction can only ever loosen protection for forgotten keys —
    it cannot be used to keep attacking one target (fresh failures
    re-lock immediately)."""
    cap = max_entries()
    while len(_states) > cap:
        oldest = next(iter(_states))
        del _states[oldest]


def check_allowed(ip: str, username: str,
                  now: Optional[float] = None) -> Optional[int]:
    """None when a login attempt may proceed; otherwise the whole
    seconds until it may (retry_after >= 1) — locked (or window-full)
    on the ip key OR the username key, whichever is stricter."""
    moment = time.time() if now is None else now
    with _lock:
        for key in (("ip", ip), ("user", username.lower())):
            entry = _states.get(key)
            if entry is None:
                continue
            _prune(entry, moment)
            retry_after = _retry_after(entry, moment)
            if retry_after:
                entry.last_seen = moment
                return retry_after
        return None


def record_failure(ip: str, username: str,
                   now: Optional[float] = None) -> None:
    """One failed login: counted on both keys; crossing the threshold
    locks both for MYAPI_LOGIN_LOCKOUT_S (the window resets, so after
    the lockout the counting starts clean)."""
    moment = time.time() if now is None else now
    with _lock:
        for key in (("ip", ip), ("user", username.lower())):
            entry = _touch(key, moment)
            _prune(entry, moment)
            entry.failures.append(moment)
            if len(entry.failures) >= max_attempts():
                entry.locked_until = moment + lockout_seconds()
                entry.failures = []


def record_success(ip: str, username: str) -> None:
    """A successful login wipes the counters on both keys — a user who
    remembered their password mid-streak is not locked out."""
    with _lock:
        _states.pop(("ip", ip), None)
        _states.pop(("user", username.lower()), None)


def clear_user(username: str) -> None:
    """Admin lift: password re-issue / enable clears the
    username key so the admin can unlock a locked-out user at once.
    The ip key is left alone — the lockout may implicate an attacker
    sharing the IP, and the admin decision was about the user."""
    with _lock:
        _states.pop(("user", username.lower()), None)


def user_lockout_remaining(username: str,
                           now: Optional[float] = None) -> int:
    """Seconds of remaining username lockout (0 = free) — the admin
    users list renders locked_until / lock_remaining_s from this."""
    moment = time.time() if now is None else now
    with _lock:
        entry = _states.get(("user", username.lower()))
        if entry is None:
            return 0
        _prune(entry, moment)
        return _retry_after(entry, moment)


def reset_state() -> None:
    """Test isolation: wipe every counter (unit tests only)."""
    with _lock:
        _states.clear()
