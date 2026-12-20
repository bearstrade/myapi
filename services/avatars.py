"""Provider avatar storage.

Files live under var/avatars/providers/ (inside the docker volume, so
they survive rebuilds); the DB column providers.avatar stores the
public URL path /avatars/providers/<id>.<ext> which server.py serves
as a small static route. Input transport is a JSON data URL (the
simplest stdlib option — no multipart parsing), capped at 200 KB and
whitelisted to png/jpeg/webp/svg. SVGs pass through the sanitizer
(services/svg_sanitize.py) before landing on disk; raster formats are
verified by magic bytes, fail-closed on a declared/served mismatch.

 adds the preset catalog avatars: the repo carries the 12
brand files under static/avatars/presets/<preset-id>.{svg|png} (seeded
from the ai-brand-logos library — dark theme preferred);
server.py serves them read-only off the same /avatars/ route, and a
provider created from a preset (custom never) gets the brand file
copied into var/avatars/providers/ as its initial avatar
(install_preset_avatar). Removing the avatar afterwards returns to
the name initial — the preset file is stamped once at creation.
"""

import base64
import binascii
import os
import re
from pathlib import Path
from typing import Optional, Tuple

import config
from services import svg_sanitize

AVATAR_MAX_BYTES = 200 * 1024  #  hard limit

# declared mime -> stored file extension
MIME_EXT = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}

# public URL path of a stored avatar file (the DB column value)
AVATAR_URL_RE = re.compile(
    r"^/avatars/providers/([0-9a-z_.-]+)\.(png|jpg|webp|svg)$",
    re.IGNORECASE)

EXT_CONTENT_TYPE = {
    "png": "image/png",
    "jpg": "image/jpeg",
    "webp": "image/webp",
    "svg": "image/svg+xml",
}

# public URL of a REPO static preset logo (no id prefix —
# the file name IS the preset id). Strict charset: no dots, so a
# traversal or a sneaky "a.b.svg" never matches; svg/png only.
PRESET_AVATAR_URL_RE = re.compile(
    r"^/avatars/presets/([0-9a-z_-]{1,64})\.(svg|png)$")


class AvatarError(ValueError):
    """Rejected upload (mapped to 400 by the API handler) or an
    unusable stored path. `code` names the reason for the wire."""

    def __init__(self, message: str, code: str = "invalid_avatar"):
        super().__init__(message)
        self.code = code


def avatars_root() -> Path:
    """Root of avatar storage: MYAPI_AVATARS_DIR override (tests,
    custom deployments), default <project>/var/avatars."""
    override = (os.environ.get("MYAPI_AVATARS_DIR") or "").strip()
    return Path(override) if override else config.PROJECT_ROOT / "var" / "avatars"


def parse_data_url(value: str) -> Tuple[str, bytes]:
    """Split a data:image/...;base64,<payload> URL into (mime, bytes).

    Anything malformed raises AvatarError (fail-closed).
    """
    if not isinstance(value, str):
        raise AvatarError("avatar must be a data URL string")
    match = re.match(
        r"^data:([a-z0-9.+-]+(?:/[a-z0-9.+-]+)?);base64,(.*)$",
        value.strip(), re.IGNORECASE | re.DOTALL)
    if match is None:
        raise AvatarError("avatar must be a base64 data URL"
                          " (data:<mime>;base64,<payload>)")
    mime = match.group(1).strip().lower()
    if mime not in MIME_EXT:
        raise AvatarError(
            "unsupported avatar type %r: allowed are png, jpeg, webp,"
            " svg" % mime, code="unsupported_type")
    try:
        payload = base64.b64decode(match.group(2), validate=True)
    except (binascii.Error, ValueError):
        raise AvatarError("avatar payload is not valid base64")
    if not payload:
        raise AvatarError("avatar payload is empty")
    if len(payload) > AVATAR_MAX_BYTES:
        raise AvatarError(
            "avatar exceeds the %d KB limit (%d bytes)"
            % (AVATAR_MAX_BYTES // 1024, len(payload)),
            code="too_large")
    return mime, payload


def validate_payload(mime: str, payload: bytes) -> bytes:
    """Type-check the decoded bytes and return what gets stored.

    Rasters must match their magic bytes (a renamed .exe or a
    mislabeled image is rejected, not stored); SVGs go through the
    sanitizer — a non-parsable or script-carrying document that
    cannot be cleaned is rejected (fail-closed).
    """
    if mime == "image/svg+xml":
        cleaned = svg_sanitize.sanitize_svg(payload)
        if cleaned is None:
            raise AvatarError(
                "svg avatar is not a parsable <svg> document",
                code="invalid_svg")
        if len(cleaned) > AVATAR_MAX_BYTES:
            raise AvatarError(
                "svg avatar exceeds the %d KB limit after sanitization"
                % (AVATAR_MAX_BYTES // 1024), code="too_large")
        return cleaned
    if mime == "image/png":
        if not payload.startswith(b"\x89PNG\r\n\x1a\n"):
            raise AvatarError("payload is not a real PNG file",
                              code="type_mismatch")
    elif mime == "image/jpeg":
        if not payload.startswith(b"\xff\xd8\xff"):
            raise AvatarError("payload is not a real JPEG file",
                              code="type_mismatch")
    elif mime == "image/webp":
        if not (payload.startswith(b"RIFF")
                and payload[8:12] == b"WEBP"):
            raise AvatarError("payload is not a real WebP file",
                              code="type_mismatch")
    return payload


def save_avatar(provider_id: str, mime: str, payload: bytes) -> str:
    """Validate, write the file and return the public URL path.

    A previous avatar of the same provider with a different extension
    is removed, so at most one file per provider exists.
    """
    stored = validate_payload(mime, payload)
    ext = MIME_EXT[mime]
    if not re.fullmatch(r"[0-9a-z_-]{1,64}", provider_id, re.IGNORECASE):
        raise AvatarError("provider id is not avatar-safe")
    providers_dir = avatars_root() / "providers"
    providers_dir.mkdir(parents=True, exist_ok=True)
    for other in providers_dir.glob("%s.*" % provider_id):
        try:
            other.unlink()
        except OSError:
            pass  # best effort: a stale file never breaks the upload
    target = providers_dir / ("%s.%s" % (provider_id, ext))
    target.write_bytes(stored)
    return "/avatars/providers/%s.%s" % (provider_id, ext)


def resolve_avatar_path(url_path: str) -> Optional[Path]:
    """Map a public /avatars/... URL onto the file to serve.

    None for anything off the canonical shape (the server answers
    404); the strict regex + containment check keeps traversal and
    symlinked surprises out of the static route.
    """
    match = AVATAR_URL_RE.match(url_path or "")
    if match is None:
        return None
    root = avatars_root().resolve()
    candidate = (root / "providers" / ("%s.%s" % (match.group(1),
                                                  match.group(2)))).resolve()
    if candidate.parent != (root / "providers").resolve():
        return None
    return candidate


def preset_static_root() -> Path:
    """Repo dir holding the catalog logo files."""
    return config.PROJECT_ROOT / "static" / "avatars" / "presets"


def resolve_preset_path(url_path: str) -> Optional[Path]:
    """Map /avatars/presets/<id>.<ext> onto the repo static file.

    Same containment discipline as resolve_avatar_path: canonical
    shape only (no dots in the id, svg/png only) + the resolved parent
    must be exactly the presets dir — traversal and symlinks die
    before the disk is touched. None for anything else (server 404s).
    """
    match = PRESET_AVATAR_URL_RE.match(url_path or "")
    if match is None:
        return None
    root = preset_static_root().resolve()
    candidate = (root / ("%s.%s" % (match.group(1),
                                    match.group(2)))).resolve()
    if candidate.parent != root:
        return None
    return candidate


def install_preset_avatar(provider_id: str, rel_path: str) -> Optional[str]:
    """Stamp a preset logo as the provider's initial avatar.

    Reads the repo static file (rel_path in PRESETS, e.g.
    "avatars/presets/groq.svg"), routes the bytes through the regular
    save_avatar storage (svg re-sanitized, png magic-checked — both
    already clean, belt and suspenders) and returns the
    public /avatars/providers/<id>.<ext> URL.

    Fail-open: a missing/unreadable/unsanitizable catalog file returns
    None — a logo must never block provider creation. The caller logs
    the skip.
    """
    mime = {"svg": "image/svg+xml", "png": "image/png"}.get(
        rel_path.rsplit(".", 1)[-1].lower() if "." in rel_path else "")
    if mime is None:
        return None
    source = config.PROJECT_ROOT / "static" / rel_path
    try:
        payload = source.read_bytes()
        return save_avatar(provider_id, mime, payload)
    except (OSError, AvatarError):
        return None


def delete_avatar_file(url_path: str) -> None:
    """Best-effort unlink of a stored avatar file (invalid/missing
    paths are ignored — the DB column is the source of truth)."""
    target = resolve_avatar_path(url_path)
    if target is None:
        return
    try:
        target.unlink()
    except OSError:
        pass
