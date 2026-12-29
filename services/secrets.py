"""Provider secret vault: encryption, masking, resolution.

 (2026-11-15 edition): provider secrets are stored in the DB
ENCRYPTED. The encryption key is the single env variable
MYAPI_SECRETS_KEY (32 bytes hex) — the only thing this vault reads
from disk/process env besides the one-shot legacy migration below.

Cipher (std lib only, no AES-GCM in stdlib): HMAC-KEYSTREAM —
    secret_enc = hex( nonce(12)
                    + xor(plaintext, keystream(key, nonce)[:len]) )
    tag = hmac_sha256(key, nonce + ciphertext)[:16], appended hex.
A fresh 12-byte random nonce per encryption makes equal plaintexts
encrypt to different ciphertexts. The tag is verified on every read;
a mismatch raises SecretIntegrityError naming the provider — the
server stays alive, the secret-dependent endpoint reports the failure.

Masking: answers and logs carry at most `sk-…ab12` (first 3 + last 4
of the value); short values collapse to the bare `"…"` marker —
the plaintext never travels.

Legacy migration (one-shot): providers created before v5 keep only
secret_env (the NAME of a MYAPI_PROVIDER__* variable). On the first
resolve() the process-env value is read once, encrypted into
secret_enc and the env binding is no longer consulted — with the log
event provider.secret_migrated.
"""

import hashlib
import hmac
import os
import secrets as _secrets
from typing import Optional

from api.http import log_event, log_warning
from models import now_utc

ENV_KEY = "MYAPI_SECRETS_KEY"
KEY_LEN_BYTES = 32
NONCE_LEN = 12
TAG_LEN = 16
MASK_PREFIX = 3
MASK_SUFFIX = 4


class SecretsKeyMissing(Exception):
    """MYAPI_SECRETS_KEY is not set (or malformed) while a stored
    secret exists. Secret-dependent endpoints map this to 503
    secrets_key_missing; everything else keeps working."""


class SecretIntegrityError(Exception):
    """secret_enc does not verify under the current key (corruption
    or a key change). The message names the provider, never the
    value; the server must stay alive."""


def _key_bytes() -> bytes:
    """MYAPI_SECRETS_KEY as raw bytes; raises SecretsKeyMissing.

    Valid shapes: 64 hex chars (canonical) or a 32+ char raw string
    (byte-encoded as-is) — both keep a value pasted by hand working.
    The value is read at CALL time: set the variable, no restart.
    """
    raw = (os.environ.get(ENV_KEY) or "").strip()
    if not raw:
        raise SecretsKeyMissing("%s is not set" % ENV_KEY)
    stripped = raw[2:] if raw[:2].lower() == "0x" else raw
    if len(stripped) == KEY_LEN_BYTES * 2:
        try:
            return bytes.fromhex(stripped)
        except ValueError:
            pass  # 64 chars but not hex: fall through to the length check
    if len(raw) >= KEY_LEN_BYTES:
        return raw.encode("utf-8")  # opaque passphrase-style key
    raise SecretsKeyMissing(
        "%s must be %d bytes hex (%d chars) or at least %d chars"
        % (ENV_KEY, KEY_LEN_BYTES, KEY_LEN_BYTES * 2, KEY_LEN_BYTES))


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    """SHA-256 counter-mode expansion of hmac(key, nonce): block N is
    hmac(key, nonce + N as one byte); xor-ed with the plaintext."""
    out = bytearray()
    counter = 0
    while len(out) < length:
        out += hmac.new(key, nonce + bytes([counter]), hashlib.sha256).digest()
        counter += 1
        if counter > 256:  # 8 KiB of secret is far beyond sane use
            raise ValueError("secret too long to encrypt")
    return bytes(out[:length])


def encrypt(value: str) -> str:
    """Plaintext -> hex(nonce + ct + tag) under MYAPI_SECRETS_KEY."""
    key = _key_bytes()
    nonce = _secrets.token_bytes(NONCE_LEN)
    data = value.encode("utf-8")
    ct = bytes(a ^ b for a, b in zip(data, _keystream(key, nonce, len(data))))
    tag = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:TAG_LEN]
    return (nonce + ct + tag).hex()


def decrypt(enc: str) -> str:
    """hex(nonce + ct + tag) -> plaintext; tag mismatch raises
    SecretIntegrityError (never a crash of the caller)."""
    key = _key_bytes()
    try:
        blob = bytes.fromhex(enc)
    except ValueError:
        raise SecretIntegrityError(
            "stored secret is not valid hex (%d chars)" % len(enc))
    if len(blob) < NONCE_LEN + TAG_LEN:
        raise SecretIntegrityError(
            "stored secret is too short (%d bytes)" % len(blob))
    nonce = blob[:NONCE_LEN]
    tag = blob[NONCE_LEN + len(blob[NONCE_LEN:-TAG_LEN]):]
    ct = blob[NONCE_LEN:-TAG_LEN]
    expect = hmac.new(key, nonce + ct, hashlib.sha256).digest()[:TAG_LEN]
    if not hmac.compare_digest(tag, expect):
        raise SecretIntegrityError(
            "stored secret failed integrity check (corrupted or "
            "encrypted under a different %s)" % ENV_KEY)
    ks = _keystream(key, nonce, len(ct))
    return bytes(a ^ b for a, b in zip(ct, ks)).decode("utf-8", errors="strict")


def mask(value: str) -> str:
    """Display mask `abc…wxyz` (first 3 + last 4, tail
    shape). Short values (nothing left over between prefix and
    suffix) reveal NOTHING — the mask degrades to the bare `"…"`
    marker; empty -> empty."""
    if not value:
        return ""
    if len(value) <= MASK_PREFIX + MASK_SUFFIX:
        return "…"
    return value[:MASK_PREFIX] + "…" + value[-MASK_SUFFIX:]


def mask_enc(enc: Optional[str]) -> str:
    """Mask of a CIPHERTEXT (for answers/DB peeks): a stable shape
    derived from the tag bytes — enough to tell secrets apart in a
    list, useless for recovering anything. Empty/no secret -> ""."""
    if not enc:
        return ""
    return "…" + enc[-TAG_LEN * 2:][-MASK_SUFFIX:]


def _key_configured() -> bool:
    """True when MYAPI_SECRETS_KEY is present (not necessarily valid
    hex — validity is checked on use)."""
    return bool((os.environ.get(ENV_KEY) or "").strip())


def resolve(conn, db_lock, provider, provider_id: str = ""):
    """The single entry point for "what secret does this provider
    use". Priority:

    1. providers.secret_enc (DB) — decrypt under MYAPI_SECRETS_KEY;
       a missing key here raises SecretsKeyMissing (the 503 case:
       stored secrets exist but the vault key is gone); corruption
       raises SecretIntegrityError; both propagate to the caller
       (mapped to honest errors, server stays alive);
    2. empty secret_enc + secret_env with a live process-env value:
       when MYAPI_SECRETS_KEY is configured — one-shot legacy
       migration: encrypt into the DB, log event
       provider.secret_migrated, return the value (later calls take
       branch 1; the env binding is no longer consulted);
       when the key is NOT configured — the env value is returned
       as-is (legacy behavior: the env stays a
       working source until the key exists);
    3. nothing stored — None (local providers need no secret).

    The caller owns the db_lock for the READ section it wraps; the
    one-shot legacy-migration WRITE below takes the lock itself:
    ThreadingHTTPServer can hit resolve() from several
    threads at once, and the shared sqlite3.Connection is never
    touched without the lock. WHERE secret_enc IS NULL keeps a double
    migration harmless (the second writer updates no rows); callers
    that pass db_lock=None (tests, single-threaded contexts) keep
    working.
    """
    if provider.secret_enc:
        return decrypt(provider.secret_enc)
    if not provider.secret_env:
        return None
    env_value = os.environ.get(provider.secret_env) or None
    if env_value is None:
        return None  # named but unset: upstream raises its own error
    if not _key_configured():
        return env_value  # legacy env source, migration deferred

    def _migrate_write() -> None:
        conn.execute(
            "UPDATE providers SET secret_enc = ? WHERE id = ? AND"
            " secret_enc IS NULL", (encrypt(env_value), provider.id))
        conn.commit()

    if db_lock is not None:
        with db_lock:
            _migrate_write()
    else:
        _migrate_write()
    log_event("provider.secret_migrated", "provider", provider.id,
              {"name": provider.name, "secret_env": provider.secret_env})
    return env_value


def store_secret(conn, provider_id: str, value: str) -> str:
    """Encrypt and persist a secret posted through the API
    (write-only field); empty value clears the stored secret.
    Returns the new ciphertext ("" when cleared)."""
    enc = encrypt(value) if value else ""
    conn.execute(
        "UPDATE providers SET secret_enc = ? WHERE id = ?",
        (enc or None, provider_id))
    conn.commit()
    return enc


def secret_status(provider) -> dict:
    """Per-provider secret fields for API answers (values NEVER):
    stored (ciphertext exists), from_env (env binding still set),
    mask (ciphertext-derived; identifying, not revealing)."""
    return {
        "stored": bool(provider.secret_enc),
        "from_env": bool(provider.secret_env),
        "mask": mask_enc(provider.secret_enc),
    }


def rotate_warning_if_short() -> None:
    """Startup hint for a key that is set but weaker than the canon
    (32 bytes hex). Warned once, never fatal."""
    raw = (os.environ.get(ENV_KEY) or "").strip()
    if raw and not (len(raw) == KEY_LEN_BYTES * 2
                    and _is_hex(raw)):
        log_warning("%s is set but not %d hex chars; consider rotating"
                    % (ENV_KEY, KEY_LEN_BYTES * 2))


def _is_hex(text: str) -> bool:
    try:
        bytes.fromhex(text)
        return True
    except ValueError:
        return False
