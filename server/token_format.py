import re
import secrets

PRINCIPAL_TOKEN_PREFIX = "engram_"
SESSION_TOKEN_PREFIX = "engram_session."
SIGNAL_KEY_PREFIX = "sig_"
_TOKEN_BYTES = 32

# With 32 bytes, the final unpadded base64url character has two zero pad bits.
_RAW_TOKEN = re.compile(
    rf"(?:{PRINCIPAL_TOKEN_PREFIX}|{re.escape(SESSION_TOKEN_PREFIX)}|{SIGNAL_KEY_PREFIX})"
    r"[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048](?![A-Za-z0-9_-])"
)


def generate_raw_token(prefix: str) -> str:
    return prefix + secrets.token_urlsafe(_TOKEN_BYTES)


def contains_raw_token(text: str) -> bool:
    return _RAW_TOKEN.search(text) is not None
