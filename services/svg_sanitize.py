"""SVG sanitizer for provider avatars.

An uploaded SVG is untrusted input rendered by the admin browser, so
before anything is stored it is re-parsed and re-serialized with every
injection vector stripped: <script>/foreignObject/iframe/object/embed/
link/style/animation tags, on* event-handler attributes, external
href/xlink:href targets (javascript:, http(s):, data:, //) and style
attributes carrying url()/expression()/javascript: payloads. Internal
fragment refs (#id, used by <use>/gradients) survive.

Fail-closed: anything that does not parse as XML, is not rooted in
<svg> or serializes to nothing is rejected wholesale — the caller
turns that into a 400, never a stored half-cleaned file. stdlib
xml.etree only (the project pulls no lxml); external entities do not
resolve into the tree (the DOCTYPE dies at serialization) and stray
entities abort with ParseError, which is exactly the fail-closed
shape we want. The mechanic follows a well-known sanitizer
approach; the code is our own.
"""

import re
import xml.etree.ElementTree as ET
from typing import Optional

# Tags an avatar never needs: scripting, embedding foreign content,
# style blocks (expression()/url(javascript:) hide there) and
# event-driven SMIL animation. Matched by lowercase local name.
FORBIDDEN_TAGS = frozenset({
    "script", "foreignobject", "iframe", "frame", "object", "embed",
    "link", "style", "meta", "title", "a",
    "animate", "set", "animatemotion", "animatetransform",
})

# on* event handlers (onload, onclick, …)
_ON_ATTR = re.compile(r"^on[a-z0-9_-]+$", re.IGNORECASE)

# style payloads that execute or exfiltrate when the SVG renders
_STYLE_DANGER = re.compile(
    r"(expression\s*\(|javascript\s*:|url\s*\(\s*['\"]?\s*(https?:|//|data:))",
    re.IGNORECASE)

# href/xlink:href: only internal fragments (#id) and empty are safe
_HREF_EXTERNAL = re.compile(
    r"^\s*(https?:|//|data:|javascript:|vbscript:|mailto:|ftp:)",
    re.IGNORECASE)


def _local_name(tag: str) -> str:
    """'{http://…}circle' -> 'circle' (namespace-agnostic)."""
    return tag.rsplit("}", 1)[-1].lower()


def _attribute_safe(name: str, value: str) -> bool:
    """Keep this (already unescaped) attribute or drop it."""
    if _ON_ATTR.match(name):
        return False
    local = _local_name(name)
    if local in ("href", "xlink:href"):
        stripped = (value or "").strip()
        if not stripped or stripped.startswith("#"):
            return True  # internal gradient/use reference
        return not _HREF_EXTERNAL.match(stripped)
    if local == "style":
        return not _STYLE_DANGER.search(value or "")
    return True


def sanitize_svg(content: bytes) -> Optional[bytes]:
    """Return the cleaned SVG bytes, or None when the input is not a
    parsable <svg>-rooted document (the caller rejects it with 400)."""
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    if _local_name(root.tag) != "svg":
        return None

    def clean(element: ET.Element) -> bool:
        """Recursively strip; False = remove the element entirely."""
        if _local_name(element.tag) in FORBIDDEN_TAGS:
            return False
        for name in list(element.attrib):
            if not _attribute_safe(name, element.attrib[name]):
                del element.attrib[name]
        for child in list(element):
            if not clean(child):
                element.remove(child)
        return True

    if not clean(root):
        return None
    try:
        out = ET.tostring(root, encoding="utf-8")
    except ValueError:
        return None  # unserializable tree (deep/odd namespaces) — reject
    return out if out.strip() else None
