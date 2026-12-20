"""Bearer authorization: secret -> active key or
reason.

The plaintext secret never persists: it is hashed here and matched
against secret_hash (the only stored trace).
"""

from typing import Optional, Tuple

from models import ApiKey
from .keys import secret_hash


def authorize(conn, secret: str) -> Tuple[Optional[ApiKey], str]:
    """Resolve a Bearer secret.

    Returns (key, "") on success; (None, "invalid") for an empty or
    unknown secret; (None, "frozen") for an admin-frozen key (the proxy
    answers 403 key_frozen — a pause the user can recognize);
    (None, "revoked") for revoked/archived keys (403 key_revoked). The
    mapping lives in the proxy handler (p.1).
    """
    if not secret or not secret.strip():
        return None, "invalid"
    row = conn.execute(
        "SELECT * FROM api_keys WHERE secret_hash = ?",
        (secret_hash(secret.strip()),)).fetchone()
    if row is None:
        return None, "invalid"
    key = ApiKey.from_row(row)
    if key.status == "frozen":
        return None, "frozen"
    if key.status != "active":
        return None, "revoked"
    return key, ""
