import re
import secrets
from typing import Any

PRINCIPAL_TOKEN_PREFIX = "engram_"
SESSION_TOKEN_PREFIX = "engram_session."
SIGNAL_KEY_PREFIX = "sig_"
_TOKEN_BYTES = 32

# With 32 bytes, the final unpadded base64url character has two zero pad bits.
_RAW_TOKEN = re.compile(
    rf"(?:{PRINCIPAL_TOKEN_PREFIX}|{re.escape(SESSION_TOKEN_PREFIX)}|{SIGNAL_KEY_PREFIX})"
    r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048](?![A-Za-z0-9_-])"
)

# Output redaction also covers malformed credentials. Match the session
# prefix first because it starts with the principal prefix.
_TOKEN_SHAPED = re.compile(
    rf"(?:{re.escape(SESSION_TOKEN_PREFIX)}|{PRINCIPAL_TOKEN_PREFIX}|{SIGNAL_KEY_PREFIX})"
    r"[A-Za-z0-9_.-]+"
)

def redact_tokens(value: Any) -> Any:
    """Replace token-shaped strings in text or JSON-compatible data."""
    if isinstance(value, str):
        return _TOKEN_SHAPED.sub("<redacted>", value)
    if isinstance(value, list):
        return [redact_tokens(item) for item in value]
    if isinstance(value, dict):
        return {redact_tokens(key): redact_tokens(item) for key, item in value.items()}
    return value


def generate_raw_token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(_TOKEN_BYTES)


def contains_raw_token(text: str) -> bool:
    return _RAW_TOKEN.search(text) is not None
