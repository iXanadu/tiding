from functools import lru_cache

from server.config import settings


@lru_cache(maxsize=8)
def _parse_aliases(raw: str) -> dict[str, str]:
    aliases = {}
    for pair in raw.lower().split(","):
        stored, equals, shown = (part.strip() for part in pair.partition("="))
        if stored and equals and shown:
            aliases[stored] = shown
    return aliases


def display_address(address: str | None) -> str | None:
    if not address or not settings.display_aliases:
        return address
    name, separator, host = address.strip().partition("@")
    shown = _parse_aliases(settings.display_aliases).get(name.lower())
    return shown + separator + host if shown else address
