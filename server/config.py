import logging
import os
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlencode

from pydantic import PositiveInt, model_validator
from pydantic_settings import BaseSettings

logger = logging.getLogger("engram.config")

# NAME-1 P2 compat: the project is renamed Tiding. TIDING_* env vars are the
# new spelling and WIN over ENGRAM_* when both are set; ENGRAM_* keeps working
# as the fallback. Legacy-only usage is logged ONCE at startup (one summary
# line, NAMESPACE-ALIAS-HIT pattern) so shim retirement (P4) is evidence-gated
# on quiet logs, never guessed. `.env` files keep ENGRAM_-prefixed keys until
# retirement — this shim covers process env only, deliberately.
_NEW_PREFIX = "TIDING_"
_OLD_PREFIX = "ENGRAM_"


def _apply_env_prefix_compat() -> None:
    new_named = set()
    for key in list(os.environ):
        if key.startswith(_NEW_PREFIX):
            suffix = key[len(_NEW_PREFIX) :]
            new_named.add(suffix)
            os.environ[_OLD_PREFIX + suffix] = os.environ[key]
    legacy_only = sorted(
        k for k in os.environ
        if k.startswith(_OLD_PREFIX) and k[len(_OLD_PREFIX) :] not in new_named
    )
    if legacy_only:
        logger.info(
            "TIDING-PREFIX-COMPAT: legacy %s* env in use (rename to %s* when "
            "convenient; the fallback is slated for evidence-gated retirement): %s",
            _OLD_PREFIX, _NEW_PREFIX, ", ".join(legacy_only),
        )


_apply_env_prefix_compat()


class Settings(BaseSettings):
    model_config = {"env_prefix": "ENGRAM_", "env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}

    # PostgreSQL
    db_host: str = "localhost"
    db_port: int = 5432
    db_name: str = "engram"
    db_user: str = "engram"
    db_password: str = "engram"
    db_pool_max_size: PositiveInt = 10
    # Where the TEST suite puts engram_test. Tests create, clone and drop
    # databases; on an instance that archives WAL for PITR that churn lands in
    # the backup archive (measured 2026-10-07: test churn filled a backup
    # volume). Point these at a separate, non-archived instance. Unset = the
    # db_* values above. Read only by tests/conftest.py.
    test_db_host: str | None = None
    test_db_port: int | None = None
    test_db_user: str | None = None
    test_db_password: str | None = None

    # ENGRAM_PROJECT_PARTITION=person stores shared project rows under the person's user_id.
    # After rollback, ordinary principal-partition reads cannot see those rows.
    project_partition: Literal["person", "principal"] = "principal"

    # Embeddings
    embed_model: str = "nomic-ai/nomic-embed-text-v1.5"
    # Pinned HF revision (2026-07-21 audit): without it, an online (re)fetch
    # trusts whatever the hub serves for 'main' — with trust_remote_code that
    # means arbitrary code. Empty string = unpinned (deliberate upgrades only).
    embed_model_revision: str = "e9b6763023c676ca8431644204f50c2b100d9aab"
    # Where the embedder runs. CPU by default, measured 2026-09-24: on Apple
    # silicon's MPS every distinct input length compiles and keeps its own
    # graph, so the heap grows ~0.5 GB/hour in prod and never levels off
    # (plus ~1 GB of GPU memory held for the model). On CPU, footprint stayed
    # flat at ~1 GB over 800 random-length encodes at the same per-encode
    # latency (115-290 ms vs 140-250 ms on MPS). "" = let torch pick.
    embed_device: str = "cpu"
    # Token window for one encode. Uncapped, nomic runs at 8192 and a 50k-character
    # write took ~3.75 s on CPU (SLOW-WRITE-DUMP-1). 2048 tokens is about 11k
    # characters: the whole of all but the longest memories, and a 50k write
    # measured 0.56 s. Search finds a memory by about that prefix.
    embed_max_seq_length: int = 2048

    # Server
    # SEC-1 secure-by-default: bind loopback unless the operator deliberately
    # opens up. Non-loopback WITHOUT auth refuses to boot unless
    # allow_insecure_bind=true (trusted-network opt-out, e.g. Tailscale).
    host: str = "127.0.0.1"
    allow_insecure_bind: bool = False
    # Host header allowlist (anti-DNS-rebinding). Comma-separated. Requests
    # whose Host isn't listed get 400 before auth/routing — a hostile web page
    # that rebinds its DNS to 127.0.0.1:8920 makes same-origin requests that
    # CORS can't stop, but a Host it can't forge to a trusted value is blocked.
    # Add your own hostname / Tailscale MagicDNS name when binding non-loopback.
    trusted_hosts: str = "localhost,127.0.0.1,[::1],::1"

    def trusted_hosts_list(self) -> list[str]:
        return [h.strip() for h in self.trusted_hosts.split(",") if h.strip()]

    # Browser origins permitted to READ engram's responses cross-origin.
    # DEFAULT EMPTY — engram's clients are servers and MCP bridges, which are
    # not subject to CORS at all, so nothing legitimate needs this by default.
    #
    # It previously hardcoded `https://claude.ai` for a claude.ai skill planned
    # 2026-04-01 that was never completed (its principal wrote 0 rows in four
    # months). The grant outlived the plan, which is the general hazard: a named
    # external origin is easy to add for a specific integration and nothing ever
    # revisits it when that integration dies. Operator config with an empty
    # default means the grant has to be re-stated deliberately, by someone who
    # currently wants it.
    cors_origins: str = ""

    def cors_origins_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    # NS-1 provider-agnostic namespaces. `primary_namespace` is where inbox +
    # presence rows live. `namespace_aliases` maps legacy names to canonical
    # ones at the API boundary ("old=new,old2=new2") so clients sending an old
    # name keep working through a rename — a relabel, never a repartition.
    # Reversible: flip the alias direction and reverse the data UPDATE.
    # Default empty (NS-2, 2026-07-21): the claude-code=fleet transition alias
    # was retired after fleet verification (0 DB rows, 0 grants, all live
    # client configs canonical). Set this only while a rename is in flight.
    primary_namespace: str = "fleet"
    namespace_aliases: str = ""

    def canonical_namespace(self, ns: str | None) -> str | None:
        if not ns:
            return ns
        for pair in self.namespace_aliases.split(","):
            if "=" in pair:
                old, new = pair.split("=", 1)
                if ns.strip().lower() == old.strip().lower():
                    # Observability is the retirement gate (MEM-403 lesson:
                    # the silent rewrite hid a hardcoding client, and retiring
                    # the alias 403'd it). Grep logs for NAMESPACE-ALIAS-HIT;
                    # retire an alias only after a quiet grace window.
                    import logging
                    logging.getLogger(__name__).info(
                        "NAMESPACE-ALIAS-HIT: %r -> %r (a client still sends "
                        "the legacy name)", ns, new.strip().lower(),
                    )
                    return new.strip().lower()
        return ns

    port: int = 8920
    log_level: str = "info"

    # Optional API token — if set, all requests must include Authorization: Bearer <token>
    api_token: str = ""

    # Require principal-based auth (Phase 2 enforcement; reserved in Phase 1)
    require_auth: bool = False
    session_keys: Literal["off", "on"] = "off"
    session_keys_scope: str = ""
    session_key_mints_per_minute: PositiveInt = 30
    session_keys_per_parent: PositiveInt = 100
    session_keys_per_principal: PositiveInt = 500
    session_key_pending_seconds: PositiveInt = 600
    session_key_retention_days: PositiveInt = 7

    @property
    def session_key_selectors(self) -> set[str]:
        selectors = set()
        for entry in self.session_keys_scope.split(","):
            if entry := entry.strip():
                parent, separator, session = entry.partition("#")
                selectors.add(parent.lower() + separator + session)
        return selectors

    def session_keys_enabled_for(self, principal: dict | None, session_key: str | None = None) -> bool:
        if self.session_keys == "off":
            return False
        selectors = self.session_key_selectors
        if not selectors:
            return True
        principal = principal or {}
        name = principal.get("name")
        if principal.get("key_kind") == "session":
            key = principal.get("parent_key_name")
            session_key = principal.get("bound_session_key")
        else:
            key = principal.get("key_name")
        if not name or not key:
            return False
        parent = f"{name}/{key}"
        return name in selectors or parent in selectors or (
            session_key is not None
            and (f"{name}#{session_key}" in selectors or f"{parent}#{session_key}" in selectors)
        )

    standby_mode: bool = False
    standby_stamp_path: Path | None = None
    standby_restore_marker: Path | None = None
    standby_stale_warn_seconds: int = 2 * 60 * 60
    standby_stale_hard_seconds: int = 7 * 24 * 60 * 60
    standby_torch_threads: int = 1

    # Log warnings for unauthenticated requests (dry-run before flipping require_auth)
    warn_unauthed: bool = False

    # Expiration cleanup
    # PUBLIC-SURFACE-2: header the internet-facing edge sets on proxied
    # requests. When present, admin principals are refused (403). Presence
    # only ever removes privilege, so forging it is self-denial, and the
    # setting is inert until the edge actually sets the header.
    public_proxy_header: str = "x-engram-public"

    # OBS-REQLOG-1: request trail. On by default — the gap it closes is that
    # nothing could answer "which credential called what, and when". Never
    # records bodies or query-string values; retention bounded because the
    # rows name principals.
    request_log_enabled: bool = True
    request_log_retention_days: int = 30

    cleanup_enabled: bool = True
    cleanup_interval_hours: int = 6
    cleanup_batch_size: int = 500

    # Inbox stale auto-resolve — drains read-but-unresolved mail so the open
    # pile doesn't grow without bound (resolve is manual/optional; dormant
    # recipients never return to resolve their own mail). Only touches ALREADY
    # read + stale mail; reversible (resolve, not delete).
    inbox_autoresolve_enabled: bool = True
    inbox_autoresolve_interval_hours: int = 6
    inbox_autoresolve_after_hours: int = 72

    inbox_janitor_enabled: bool = True
    inbox_janitor_interval_seconds: PositiveInt = 3600

    # SEAT-ACT-CHECK-1: unattended, read-only detection of a different
    # principal acting on a seat via watch/presence. 0 disables the loop.
    # Empty notify means no send. A mailbox must include "@".
    seat_act_check_interval_seconds: int = 900
    seat_act_check_notify: str = ""

    @model_validator(mode="after")
    def refuse_unqualified_seat_act_notify(self):
        raw = (self.seat_act_check_notify or "").strip()
        if raw and "@" not in raw:
            logger.warning(
                "ENGRAM_SEAT_ACT_CHECK_NOTIFY refused (needs a mailbox with @): %r",
                raw,
            )
            raw = ""
        self.seat_act_check_notify = raw
        return self

    # LANE-1 (docs/design/immortal-addresses.md): reserve lane strings —
    # `<project>-<provider>` — so the seat allocator never mints an occupant
    # seat equal to a lane (the immortal mailbox). DEFAULT OFF: the ratified
    # migration order is drain → new bridges → reserve, so this flips only
    # after gate (e) holds (deployed bridges reinterpret the injected
    # identity as a lane). An old bridge claiming a reserved string gets an
    # allocated occupant seat plus an explicit `lane_reserved` notice —
    # degraded-loud, never silently unseated (reviewer condition, v3).
    lane_reservation_enabled: bool = False
    # Band D 10d: refuse the huddle-fanout LETTER class at the door (OWNER
    # principal + huddle/* thread + non-owner recipient + not lifecycle).
    # Flip ON only after 10c (the relay's letter-stop) is live — the guard
    # catches regressions, it never races the relay. OFF = byte-identical.
    huddle_fanout_refusal_enabled: bool = False
    # The refusal keys on the owner BY NAME (audit hold: is_admin also
    # matches the janitor and any future admin — wrong class). Empty
    # disables the refusal entirely regardless of the flag: a public-repo
    # default must not encode an operator's principal name; prod sets
    # ENGRAM_OWNER_PRINCIPAL_NAME in .env.
    owner_principal_name: str = ""
    # OWNER-RELAY-1: principals that carry the OWNER's own words from a
    # surface outside AB (the emergency Telegram bot). Comma-separated names.
    # Such a principal may only read the owner's inbox, send as the owner
    # (stamped relayed_from=<owner>, authority kept), ack/resolve, and read
    # the roster — every other route is refused at the middleware. So a
    # leaked bot token exposes the owner's mail, never the store. Empty =
    # no relay principals (and nothing changes). Requires owner_principal_name.
    owner_relay_principals: str = ""
    service_sender_principals: str = ""
    inbox_authz_mode: Literal["off", "report", "enforce"] = "off"

    display_aliases: str = ""
    team: str = ""
    assistant_principals: str = ""

    @property
    def team_addresses(self) -> list[str]:
        addresses = (part.strip().lower() for part in self.team.split(","))
        return list(dict.fromkeys(address for address in addresses if address)) or self.assistant_names

    @property
    def assistant_names(self) -> list[str]:
        names = (part.strip().lower() for part in self.assistant_principals.split(","))
        return list(dict.fromkeys(name for name in names if name))

    @property
    def service_sender_names(self) -> set[str]:
        return {name.strip().lower() for name in self.service_sender_principals.split(",")
                if name.strip()}

    # ADMIN-ADDR-1: refuse mail addressed to the BARE shared role `admin` and
    # require a machine axis — `admin@<host>` for one box, `admin@fleet` for a
    # deliberate fleet-wide announcement.
    #
    # DEFAULT OFF, AND THE ORDER MATTERS. Deployed bridges route a
    # cross-project reply to `from_project`, which for an admin session IS the
    # bare string — so flipping this before every bridge is swept would refuse
    # ordinary replies to admin sessions fleet-wide. Migration order:
    #   (a) deploy the server (read-side `admin@fleet` expansion is live
    #       immediately and is safe on its own — it only ADDS deliverability),
    #   (b) sweep every box's bridge so replies resolve host-qualified,
    #   (c) confirm no live session is still on a pre-sweep bridge,
    #   (d) THEN flip this on.
    # OFF is byte-identical to previous behaviour at the send door.
    require_qualified_admin: bool = False

    # Search tuning
    vector_threshold: float = 0.35
    trigram_weight: float = 0.15
    trigram_threshold: float = 0.1

    @property
    def dsn(self) -> str:
        if self.standby_mode and self.db_host.startswith("/"):
            params = {"host": self.db_host, "port": self.db_port, "user": self.db_user}
            if self.db_password:
                params["password"] = self.db_password
            return f"postgresql:///{quote(self.db_name, safe='')}?{urlencode(params)}"
        if self.db_password:
            return f"postgresql://{self.db_user}:{self.db_password}@{self.db_host}:{self.db_port}/{self.db_name}"
        return f"postgresql://{self.db_user}@{self.db_host}:{self.db_port}/{self.db_name}"


settings = Settings()


def canonical_namespace(ns: str | None) -> str | None:
    """Module-level NS-1 canonicalizer bound to the real settings instance —
    import this by name where `settings` may be test-patched."""
    return settings.canonical_namespace(ns)
