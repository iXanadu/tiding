import logging

from server.config import settings
from server.db import get_pool

logger = logging.getLogger(__name__)
_validated: tuple[str, dict[str, str]] = ("", {})


def _parse_aliases(raw: str) -> dict[str, str]:
    aliases = {}
    for pair in raw.lower().split(","):
        stored, equals, shown = (part.strip() for part in pair.partition("="))
        if stored and equals and shown:
            aliases[stored] = shown
    return aliases


async def validate_display_aliases() -> None:
    global _validated
    raw = settings.display_aliases
    aliases = _parse_aliases(raw)
    if aliases:
        pool = await get_pool()
        rows = await pool.fetch(
            "SELECT lower(name) AS address, lower(name) AS holder FROM principals "
            "WHERE lower(name) = ANY($1::text[]) "
            "UNION SELECT role, holder FROM address_roles WHERE role = ANY($1::text[])",
            list(set(aliases.values())),
        )
        for stored, shown in list(aliases.items()):
            if any(row["address"] == shown and row["holder"] != stored for row in rows):
                logger.warning("Ignoring display alias %s=%s: address belongs to another principal", stored, shown)
                del aliases[stored]
    _validated = raw, aliases


def display_address(address: str | None) -> str | None:
    if not address or not settings.display_aliases:
        return address
    name, separator, host = address.strip().partition("@")
    raw, aliases = _validated
    if raw != settings.display_aliases:
        return address
    shown = aliases.get(name.lower())
    if not shown:
        base, dash, ordinal = name.lower().rpartition("-")
        if dash and ordinal.isdecimal() and base in aliases:
            shown = aliases[base] + dash + ordinal
    return shown + separator + host if shown else address
