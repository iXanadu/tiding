import re
from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AwareDatetime, BaseModel, Field, StrictBool, StringConstraints,
    field_validator, model_serializer, model_validator,
)

from server.watch_protocol import Revision, Subscription, WatchFetch, WatchFilters
from server.config import settings
from server.services.display_names import display_address

# KEY-NAME-NORMALIZE-1: names and aliases are compared after strip and lower
# only, so they are limited to ASCII; a Unicode lookalike of a protected
# name would otherwise pass that comparison.
_PRINCIPAL_NAME_RE = re.compile(r"[a-z0-9._-]+")
_ALIAS_RE = re.compile(r"[a-z0-9._@+:-]+")

# Input-size caps (anti-DoS: an oversized value forces a costly embedding on
# every write; unbounded limits force full scans). Generous for real use.
MAX_VALUE = 256_000       # ~256 KB of memory/message text
MAX_KEY = 512
MAX_TAGS = 4_000
MAX_SUBJECT = 1_000
MAX_ADDR = 256            # one address / identity / project name
MAX_LIST = 64             # listen_set / channels / overlays element count
MAX_SEARCH_LIMIT = 200
MAX_INBOX_LIMIT = 500
MAX_KEYS_LIMIT = 2000     # MEM-2 enumeration cap; `total` makes truncation legible
MAX_EXPIRY_DAYS = 36_500  # ~100 years


def _canon_ns(v):
    """NS-1: canonicalize legacy namespace names at the API boundary so a
    rename is a relabel, never a breaking change (old clients keep working)."""
    if isinstance(v, str):
        return settings.canonical_namespace(v)
    if isinstance(v, list):
        return [settings.canonical_namespace(x) if isinstance(x, str) else x for x in v]
    return v


class _NamespacedRequest(BaseModel):
    """Mixin: any request model with namespace/namespaces fields gets alias
    canonicalization automatically."""

    @field_validator("namespace", "namespaces", mode="before", check_fields=False)
    @classmethod
    def _canonicalize_namespace(cls, v):
        return _canon_ns(v)


class _ProjectAliasedRequest(_NamespacedRequest):
    """PROJECT-RENAME-1: a memory request naming a renamed project is served
    from the project's current bucket, so a folder whose cfg still carries
    the old name keeps reading and writing its own history. Memory CRUD only
    — admin bulk operations name a project deliberately and are not
    redirected."""

    @field_validator("project", mode="before", check_fields=False)
    @classmethod
    def _canonicalize_project(cls, v):
        if isinstance(v, str) and v.strip():
            from server.services.project_alias import canonical_logged
            return canonical_logged(v)
        return v

    @model_validator(mode="after")
    def _shared_scope_means_global(self):
        # REMOTE-AGENT-1(f): every shared row lives under user_id "global";
        # the bridge always sends it, but a bare REST caller got "default" and
        # searched an empty partition (measured 2026-10-21: 0 of 1612). An
        # explicit user_id is left alone.
        if (getattr(self, "scope", None) == "shared"
                and "user_id" in type(self).model_fields
                and "user_id" not in self.model_fields_set):
            self.user_id = "global"
        return self


# --- Request models (match original Pyscript tool interface) ---

class MemorySetRequest(_ProjectAliasedRequest):
    # SEC-7 (locked "warn", 2026-07-27, unanimous): unknown fields are
    # ACCEPTED and REPORTED, not rejected and not silently dropped. A
    # misspelled option (`if_matched` for `if_match`) used to vanish in
    # pydantic's default extra=ignore — the write proceeded unguarded and
    # only the absence of `if_match_applied: true` hinted why. Rejecting
    # (extra=forbid) would name the typo instantly but break any shipped
    # client sending a stray field — engram is public, and a fielded app
    # binary cannot be hotfixed. So: extra="allow" captures them, and the
    # handler surfaces `warning: "unknown fields ignored: …"` in the
    # response. Non-breaking; the typo is visible at the first read.
    model_config = {"extra": "allow"}

    namespace: str
    key: str = Field(max_length=MAX_KEY)
    value: str = Field(max_length=MAX_VALUE)
    scope: str = "user"
    user_id: str = Field(default="default", max_length=MAX_ADDR)
    project: str | None = Field(default=None, max_length=MAX_ADDR)
    tags: str = Field(default="", max_length=MAX_TAGS)
    tags_search: str = Field(default="", max_length=MAX_TAGS)
    expiration_days: int = Field(default=0, ge=0, le=MAX_EXPIRY_DAYS)  # 0 = never expires
    force_new: bool = False
    listen_set: list[str] | None = Field(default=None, max_length=MAX_LIST)
    reader_identity: str | None = Field(default=None, max_length=MAX_ADDR)
    # MEM-4 optimistic concurrency. Set to the `version` you read and the
    # write proceeds only if the stored value is unchanged — the guard for a
    # read-modify-write, e.g. several agents each rewriting their own section
    # of one shared handoff. `""` asserts the row does not exist yet. Omit for
    # unconditional write (the default, unchanged behavior).
    if_match: str | None = Field(default=None, max_length=64)

    @field_validator("tags", mode="before")
    @classmethod
    def coerce_tags(cls, v):
        if isinstance(v, list):
            return ", ".join(str(t) for t in v)
        return v


class MemoryGetRequest(_ProjectAliasedRequest):
    namespace: str
    key: str
    scope: str = "user"
    user_id: str = "default"
    project: str | None = None


class MemorySearchRequest(_ProjectAliasedRequest):
    namespace: str | None = None
    namespaces: list[str] | None = None
    query: str = Field(max_length=MAX_VALUE)
    scope: str = "user"
    user_id: str = Field(default="default", max_length=MAX_ADDR)
    project: str | None = Field(default=None, max_length=MAX_ADDR)
    limit: int = Field(default=5, ge=1, le=MAX_SEARCH_LIMIT)
    listen_set: list[str] | None = Field(default=None, max_length=MAX_LIST)
    reader_identity: str | None = Field(default=None, max_length=MAX_ADDR)
    # Cap each result's `value` at this many lines. Search is for FINDING;
    # reading in full is what memory_get is for. A startup sweep of four
    # searches routinely returned the same 1,200-word handoff three times over,
    # spending a large share of a context window re-reading identical text.
    # Opt-in (None = unchanged, full values) because this is a public API.
    # Truncation is always ANNOUNCED in the value — a partial read must never
    # look like a complete one.
    snippet_lines: int | None = Field(default=None, ge=1, le=500)
    # MEM-3: superseded rows are hidden by default — a corrected note that
    # still ranks is still giving instructions. True returns them, marked
    # (item.status == "superseded"), for audit/history reads.
    include_superseded: bool = False

    @field_validator("listen_set", "reader_identity", mode="before")
    @classmethod
    def discard_standby_mail_fields(cls, v):
        return None if settings.standby_mode else v

    @field_validator("query", mode="before")
    @classmethod
    def query_not_empty(cls, v):
        if isinstance(v, str) and not v.strip():
            raise ValueError("query must not be empty")
        return v

    def explicit_namespaces(self) -> list[str] | None:
        """Return the namespaces the client explicitly asked for, or None
        if both fields were omitted (server should resolve from the principal)."""
        if self.namespaces:
            return self.namespaces
        if self.namespace:
            return [self.namespace]
        return None


class MemoryForgetRequest(_ProjectAliasedRequest):
    namespace: str
    key: str
    scope: str = "user"
    user_id: str = "default"
    project: str | None = None


# --- Response models ---

class SenderBinding(BaseModel):
    from_principal: str | None = None
    from_project: str | None = None
    from_parent_key_id: str | None = None
    from_child_key_id: str | None = None
    from_seat: str | None = None
    from_nonce: str | None = None

    @model_serializer(mode="wrap")
    def serialize_sender_binding(self, handler):
        data = handler(self)
        for field in SenderBinding.model_fields:
            if data.get(field) is None and field not in self.legacy_sender_fields:
                data.pop(field, None)
        return data

    def display_sender(self, data: dict) -> dict:
        for field in ("from_", "from_principal", "relayed_from", "from_seat",
                      "from_project", "from_lane", "to"):
            if field in data:
                data[field] = display_address(data[field])
        return data

    @property
    def legacy_sender_fields(self) -> tuple[str, ...]:
        return ()


class MemoryItem(SenderBinding):
    from_: str | None = None

    @model_serializer(mode="wrap")
    def serialize_sender_binding(self, handler):
        data = super().serialize_sender_binding(handler)
        if self.scope == "inbox":
            self.display_sender(data)
            for field in ("user_id", "project"):
                if field in data:
                    data[field] = display_address(data[field])
        if data.get("from_") is None:
            data.pop("from_", None)
        return data

    namespace: str
    key: str
    value: str
    scope: str
    user_id: str = "default"
    project: str | None = None
    tags: str
    tags_search: str
    score: float | None = None
    created_at: datetime | None = None
    # MEM-4: content hash of `value`. Pass it back as `if_match` on a later
    # write to make that write conditional — the read-modify-write guard for
    # callers that edit part of a shared document.
    version: str | None = None
    # MEM-3 lifecycle. None = live (every pre-lifecycle row). "superseded"
    # appears only on include_superseded reads — default search excludes them.
    status: str | None = None
    owner_message: bool | None = None  # server verdict for inbox rows


class InboxBanner(BaseModel):
    # The TRUE number of unread messages, not the length of `preview`. These
    # were the same field until 2026-07-27, which capped the reported count at
    # the preview window and told a session with 130 unread that it had 6.
    unread_count: int
    preview: list[str]  # ≤5 one-line previews, newest first
    # How many of `unread_count` the preview actually lists, so a renderer can
    # say "6 of 130" rather than presenting a page size as a total.
    shown: int | None = None


class MemorySetResponse(BaseModel):
    user_id: str | None = None
    status: str
    key: str
    # The CANONICAL namespace the write landed in (request namespaces are
    # alias-canonicalized at the boundary) — lets clients display the truth
    # instead of echoing their possibly-legacy configured name.
    namespace: str | None = None
    # MEM-1: False means this write OVERWROTE an existing value. Memory
    # identity carries no session dimension (deliberately — the work outlives
    # the session), so two sessions writing one key destroy each other's
    # value. Until this field existed both got an identical "stored" response
    # and the loser could not tell. Clients should surface an overwrite that
    # the caller may not have intended.
    created: bool | None = None
    # MEM-4: content hash of what is now stored. Pass it as `if_match` on a
    # follow-up write to make that write conditional.
    version: str | None = None
    # MEM-4 SAFETY SIGNAL. True means the conditional guard actually ran for
    # this request; False means the write was unconditional.
    #
    # This exists because the failure it prevents is silent and severe: a
    # client sending `if_match` to a server that PREDATES MEM-4 has the field
    # dropped by pydantic and the write proceeds UNGUARDED, while the client
    # believes it was protected — the exact shape of the `confirm: false` flag
    # that did not exist and cost 1733 inbox rows on 2026-07-23. A server
    # cannot be fixed retroactively, so the signal has to be something a NEW
    # server emits and an old one cannot: absence of `true` here means the
    # guard did NOT run. Never read a missing field as success.
    if_match_applied: bool | None = None
    # MEM-3 honesty: non-empty when this project-scope write has same-key
    # siblings under OTHER writers — the caller just forked (or re-forked) a
    # duplicate key and should know the other rows exist.
    partition_warnings: list[str] = []
    # SEC-7: set when the request carried fields this server does not know —
    # almost always a misspelled option (`if_matched`). The write succeeded
    # WITHOUT those fields; this line is what turns "why do my merges never
    # happen" into a one-glance answer.
    warning: str | None = None
    inbox_banner: InboxBanner | None = None


class MemoryGetResponse(BaseModel):
    status: str
    memory: MemoryItem | None = None
    # MEM-3 honesty: on a not_found where the SAME key exists under other
    # writers in this project, name them — a partition miss must not be
    # indistinguishable from the key not existing (measured stalling a
    # cleanup for a full session, 2026-08-10).
    partition_warnings: list[str] = []


class MemorySearchResponse(BaseModel):
    status: str
    results: list[MemoryItem]
    inbox_banner: InboxBanner | None = None
    # SEC-9: on a ZERO-HIT search, name the partition actually searched, so an
    # empty answer is diagnosable instead of ambiguous. Additive and advisory;
    # the `*_warnings` suffix is the channel every client already renders.
    partition_warnings: list[str] = []


class MemoryKeysRequest(_ProjectAliasedRequest):
    """MEM-2: deterministic key enumeration — the verb between get and search."""
    namespace: str | None = None
    namespaces: list[str] | None = None
    prefix: str = Field(default="", max_length=MAX_KEY)
    scope: str = "user"
    user_id: str = Field(default="default", max_length=MAX_ADDR)
    project: str | None = Field(default=None, max_length=MAX_ADDR)
    limit: int = Field(default=500, ge=1, le=MAX_KEYS_LIMIT)

    def explicit_namespaces(self) -> list[str] | None:
        """Namespaces the client explicitly asked for, or None to let the
        server resolve from the principal — same contract as search."""
        if self.namespaces:
            return self.namespaces
        if self.namespace:
            return [self.namespace]
        return None


class KeyEntry(BaseModel):
    namespace: str
    key: str
    scope: str
    user_id: str | None = None
    project: str | None = None
    tags: str = ""
    created_at: datetime | None = None
    last_used_at: datetime | None = None
    # An index entry, not the content: enumeration answers "what exists",
    # memory_get answers "what does it say". The length is served so a reader
    # can tell a one-line stub from a real note without fetching either.
    value_chars: int = 0
    # Lifecycle, unfiltered: superseded rows are listed and MARKED, because a
    # census that hides corrected rows cannot prove a write ever happened.
    status: str | None = None
    # OWN-2: WHO MAY WRITE, which `user_id` above does not say. `user_id` is
    # the partition; OWN-1 ownership is by PRINCIPAL, recorded server-side in
    # `owner` (and `custodian` when an estate was transferred, which takes
    # precedence). Without these a listing reads "claude-code" on a row only
    # `owner` may write, and the reader learns otherwise from a 409 at the
    # moment of the edit — after deciding what to do.
    #
    # NULL `owner` is NOT "author unknown": it is a row predating the column,
    # and the write gate deliberately lets ANY writer through it. A renderer
    # must say that rather than leave a blank, or the ambiguity simply moves.
    owner: str | None = None
    custodian: str | None = None


class MemoryKeysResponse(BaseModel):
    status: str
    keys: list[KeyEntry]
    # Full match count. When len(keys) < total the listing is truncated at
    # the requested limit — served so truncation is legible, never silent.
    total: int = 0


class MemoryForgetResponse(BaseModel):
    status: str
    key: str
    # MEM-3 honesty — same contract as MemoryGetResponse.partition_warnings.
    partition_warnings: list[str] = []


class MemorySupersedeRequest(_ProjectAliasedRequest):
    """Mark another writer's row as superseded (MEM-3; shared scope: MEM-7).

    scope is 'project' (default) or 'shared': user/machine scopes are personal
    and no peer gets a lifecycle verb over them. The row is kept verbatim —
    this changes what default search RETURNS, never what history recorded.
    """
    namespace: str
    key: str
    scope: str = Field(default="project", pattern="^(project|shared)$")
    project: str | None = Field(default=None, max_length=MAX_ADDR)
    # Required outside person-mode project memory. Omission there resolves the caller's own rows.
    target_user_id: str | None = Field(default=None, max_length=MAX_ADDR)
    # Required: becomes the audit trail a future reader sees.
    reason: str = Field(min_length=3, max_length=2000)
    # The key that replaces it, when one exists — renders as a redirect.
    replacement_key: str | None = Field(default=None, max_length=MAX_KEY)


class MemorySupersedeResponse(BaseModel):
    status: str
    key: str
    target_user_id: str
    # Canonical namespace the row was found in (may differ from the request's).
    namespace: str | None = None
    guidance: str | None = None


class MemoryFlagDeletionRequest(_ProjectAliasedRequest):
    """MEM-8: request physical destruction of a row (any namespace writer).

    The flag hides the row from default reads immediately and enqueues it for
    an admin/librarian to execute or reject. Unlike supersede this targets
    TRUE destruction — the class of content that must cease to exist (e.g. a
    credential stored by mistake), where retirement still leaves it readable.
    """
    namespace: str
    key: str
    # Only public data scopes are eligible for generic deletion requests.
    scope: str = Field(default="project", pattern="^(project|shared|user|machine)$")
    user_id: str = Field(default="default", max_length=MAX_ADDR)
    project: str | None = Field(default=None, max_length=MAX_ADDR)
    # Required: the reviewer who executes the destruction acts on it.
    reason: str = Field(min_length=3, max_length=2000)


class MemoryFlagDeletionResponse(BaseModel):
    status: str
    key: str
    namespace: str | None = None
    guidance: str | None = None


# --- Admin models ---

class MemoryListItem(BaseModel):
    namespace: str
    key: str
    value: str | None = None
    scope: str
    user_id: str
    project: str | None = None
    tags: str
    created_at: datetime
    last_used_at: datetime
    expires_at: datetime | None = None
    metadata: dict | None = None
    owner: str | None = None
    owner_message: bool | None = None  # server verdict for inbox rows


class MemoryUpdateRequest(_NamespacedRequest):
    namespace: str
    key: str
    scope: str
    user_id: str
    new_namespace: str | None = None
    new_scope: str | None = None
    new_user_id: str | None = None
    new_key: str | None = None
    new_tags: str | None = None


class MemoryUpdateResponse(BaseModel):
    status: str


class EstateTransferRequest(BaseModel):
    """MEM-8: reassign a departed principal's destruction rights (admin-only).

    Sets `custodian` on the rows the departed principal controls; `owner` is
    never touched — attribution is immutable. extra='forbid' for the same
    reason BulkDeleteRequest carries it: a misspelled safety field on a
    destructive-adjacent admin verb must refuse, not silently proceed.
    """
    model_config = {"extra": "forbid"}
    from_principal: str = Field(min_length=1, max_length=128)
    to_principal: str = Field(min_length=1, max_length=128)
    namespace: str | None = Field(default=None, max_length=128)
    project: str | None = Field(default=None, max_length=128)
    dry_run: bool = False


class EstateTransferResponse(BaseModel):
    status: str
    from_principal: str
    to_principal: str
    rows: int
    dry_run: bool = False
    guidance: str | None = None


class DeletionQueueItem(BaseModel):
    namespace: str
    key: str
    scope: str
    user_id: str
    project: str | None = None
    owner: str | None = None
    custodian: str | None = None
    flagged_at: str | None = None
    flagged_by: str | None = None
    reason: str | None = None


class DeletionQueueResponse(BaseModel):
    status: str
    items: list[DeletionQueueItem]


class DeletionRejectRequest(BaseModel):
    model_config = {"extra": "forbid"}
    namespace: str
    key: str
    scope: str = "project"
    user_id: str = "default"
    project: str | None = None
    reason: str = Field(min_length=3, max_length=2000)


class DeletionRejectResponse(BaseModel):
    status: str
    key: str


class MemoryListResponse(BaseModel):
    status: str
    total: int
    offset: int
    limit: int
    items: list[MemoryListItem]


class NamespaceStats(BaseModel):
    namespace: str
    scope: str | None = None
    count: int
    oldest: datetime | None = None
    newest: datetime | None = None
    expired_count: int = 0


class MemoryStatsResponse(BaseModel):
    status: str
    stats: list[NamespaceStats]


class BulkDeleteRequest(_NamespacedRequest):
    # SEC-6 — extra="forbid" is the single most important line in this model.
    #
    # On 2026-07-23 a caller sent {"key_prefix": "inbox/", "confirm": false}
    # believing `confirm:false` meant "dry run". No such field existed. Pydantic
    # silently ignored it, the delete ran for real, and 1733 rows — every inbox
    # message on the fleet — were destroyed with no backup to restore from.
    #
    # An endpoint that ACCEPTS an unknown safety flag is worse than one with no
    # safety flag at all: it returns success and actively confirms the caller's
    # false belief. A 422 would have cost nothing and prevented all of it.
    model_config = {"extra": "forbid"}

    namespace: str
    key_prefix: str
    scope: str | None = None
    user_id: str | None = None
    older_than_days: int | None = None
    # Real dry-run. Defaults to TRUE: the safe mode is what you get when you
    # don't think about it, and destroying data requires saying so explicitly.
    # This inverts the old default, and that is deliberate — see the router.
    dry_run: bool = True
    # Required when the predicate is broad enough to match a whole class of
    # keys. Names what you intend to destroy, so a wide blast radius has to be
    # stated rather than stumbled into.
    i_understand_this_deletes: str | None = None

    @field_validator("key_prefix", mode="before")
    @classmethod
    def key_prefix_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("key_prefix must not be empty")
        return v


class BulkDeleteResponse(BaseModel):
    status: str
    deleted_count: int
    # What a dry run reports. `matched_count` is what WOULD be deleted; on a
    # real delete it equals deleted_count. Distinguishing the two is the point:
    # the incident happened because a match count was read as a preview.
    matched_count: int | None = None
    dry_run: bool = False
    sample_keys: list[str] = []
    guidance: str | None = None


class CleanupResponse(BaseModel):
    status: str
    deleted_count: int


class ClimbResponse(BaseModel):
    """Step 13: one climb pass — what rose one level, and why everything
    else held still. The skip counts are the honesty half: a pass that
    reports only movement reads as 'covered everything' when it didn't."""
    status: str
    climbed: list[dict] = []
    skipped: dict = {}


class SweepResponse(BaseModel):
    """Step 14: one epoch-sweep pass — deep chatter resolved, and why
    everything else held. Same honesty contract as ClimbResponse."""
    status: str
    swept: list[dict] = []
    skipped: dict = {}


# --- Principal models ---

def _normalize_principal_name(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("name must not be empty")
    name = value.strip().lower()
    if not _PRINCIPAL_NAME_RE.fullmatch(name):
        raise ValueError("name must use only a-z, 0-9, dot, underscore or hyphen")
    return name


_SMOKE_MARKER_FIELDS = frozenset({"provision_smoke", "smoke_created_by", "smoke_expires_at"})
_SMOKE_NAME_RE = re.compile(r"release-smoke-[0-9a-f]{32}")


def _reject_smoke_marker_fields(value, extra=()):
    if isinstance(value, dict):
        blocked = _SMOKE_MARKER_FIELDS | set(extra)
        for field in blocked:
            if field in value:
                raise ValueError(f"{field} cannot be set on this request.")
    return value


def _strict_bool(value):
    if value is True or value is False:
        return value
    raise ValueError("must be a boolean")


class PrincipalCreate(BaseModel):
    name: str
    type: str
    is_admin: bool = False
    password: str | None = None
    token: str | None = None
    read_namespaces: list[str] | None = None
    write_namespaces: list[str] | None = None

    _normalize_name = field_validator("name", mode="before")(_normalize_principal_name)

    @model_validator(mode="before")
    @classmethod
    def reject_smoke_markers(cls, value):
        return _reject_smoke_marker_fields(value)

    @field_validator("type", mode="before")
    @classmethod
    def validate_type(cls, v):
        if v not in ("human", "agent"):
            raise ValueError("type must be 'human' or 'agent'")
        return v


class SmokePrincipalCreate(BaseModel):
    model_config = {"extra": "forbid", "strict": True}

    name: str
    type: Literal["agent"]
    read_namespaces: list[str] = Field(default_factory=list)
    write_namespaces: list[str] = Field(default_factory=list)
    is_admin: Literal[False] = False
    is_key_admin: Literal[False] = False
    assign_roles: Literal[False] = False

    @field_validator("is_admin", "is_key_admin", "assign_roles", mode="before")
    @classmethod
    def flags_are_false(cls, value):
        if value is not False:
            raise ValueError("must be false")
        return value

    @field_validator("name", mode="before")
    @classmethod
    def raw_smoke_name(cls, value):
        if not isinstance(value, str) or not _SMOKE_NAME_RE.fullmatch(value):
            raise ValueError("name must match release-smoke-[32 lowercase hex digits]")
        return value

    @model_validator(mode="after")
    def primary_namespace_only(self):
        primary = settings.primary_namespace
        if not isinstance(primary, str) or not primary or primary == "*":
            raise ValueError("primary namespace is not a concrete namespace")
        for field in ("read_namespaces", "write_namespaces"):
            value = getattr(self, field)
            if value not in ([], [primary]):
                raise ValueError("namespaces must be empty or the primary namespace only")
        return self


class PrincipalUpdate(BaseModel):
    assign_roles: bool | None = None
    is_admin: bool | None = None
    is_key_admin: bool | None = None
    password: str | None = None
    read_namespaces: list[str] | None = None
    write_namespaces: list[str] | None = None
    active: bool | None = None
    provision_smoke: bool | None = None

    @model_validator(mode="before")
    @classmethod
    def reject_immutable_fields(cls, value):
        if isinstance(value, dict):
            if "token" in value:
                raise ValueError("Use the token rotation endpoint.")
            if "name" in value:
                raise ValueError("Principal names cannot be changed.")
            for field in ("smoke_created_by", "smoke_expires_at"):
                if field in value:
                    raise ValueError(f"{field} cannot be set on this request.")
            if "provision_smoke" in value and value["provision_smoke"] is None:
                raise ValueError("provision_smoke must be a boolean")
        return value

    @field_validator("provision_smoke", mode="before")
    @classmethod
    def strict_provision_smoke(cls, value):
        if value is None:
            return value
        return _strict_bool(value)


class PrincipalPersonUpdate(BaseModel):
    person: str | None


class PrincipalResponse(BaseModel):
    assign_roles: bool = False
    person: str | None = None
    id: str
    name: str
    type: str
    is_admin: bool
    is_key_admin: bool
    provision_smoke: bool = False
    has_token: bool
    has_password: bool
    read_namespaces: list[str]
    write_namespaces: list[str]
    active: bool
    created_at: datetime
    # AUDIT-2: when this principal was last mutated (token rotation, namespace
    # change, deactivation). Nullable only for rows predating the column.
    updated_at: datetime | None = None
    smoke_expires_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    smoke_created_by: str | None = Field(default=None, exclude_if=lambda value: value is None)


class WhoamiResponse(PrincipalResponse):
    # REMOTE-AGENT-1(b): a caller with no seat (a bridge-less REST agent) is
    # addressed by its principal name. Say so, with what it should listen on,
    # instead of leaving it to convention. A bridge session's seat may differ.
    inbox_address: str | None
    display_name: str | None = Field(default=None, exclude_if=lambda value: value is None)
    listen_set: list[str]
    key_name: str | None = None
    key_kind: Literal["machine", "session"] = "machine"
    parent_key_name: str | None = None
    bound_project: str | None = None
    bound_seat: str | None = None
    bound_session_key: str | None = None


WHOAMI_FIELDS = (
    "assign_roles", "person", "id", "name", "type", "is_admin", "is_key_admin",
    "provision_smoke", "has_token", "has_password", "read_namespaces",
    "write_namespaces", "active", "created_at", "updated_at",
    "key_name", "key_kind", "parent_key_name", "bound_project", "bound_seat",
    "bound_session_key",
)


class PrincipalListResponse(BaseModel):
    status: str
    principals: list[PrincipalResponse]


class PrincipalCreateResponse(BaseModel):
    status: str
    principal: PrincipalResponse
    raw_token: str | None = None


class AliasCreate(BaseModel):
    alias: str
    source: str

    @field_validator("alias", mode="before")
    @classmethod
    def alias_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("alias must not be empty")
        if not _ALIAS_RE.fullmatch(v.strip().lower()):
            raise ValueError("alias must use only a-z, 0-9 and . _ @ + : -")
        return v.strip()

    @field_validator("source", mode="before")
    @classmethod
    def source_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("source must not be empty")
        return v.strip()


class AliasResponse(BaseModel):
    id: str
    principal_id: str
    alias: str
    source: str


class TokenResponse(BaseModel):
    status: str
    principal_name: str
    raw_token: str


PRINCIPAL_KEY_NAME_PATTERN = r"^[a-z0-9][a-z0-9._-]{0,62}$"


class PrincipalKeyCreate(BaseModel):
    name: Annotated[str, Field(pattern=PRINCIPAL_KEY_NAME_PATTERN)]


class PrincipalKeyResponse(BaseModel):
    name: str
    created_at: datetime
    last_used_at: datetime | None
    active: bool


class PrincipalKeyListResponse(BaseModel):
    status: str
    keys: list[PrincipalKeyResponse]


class PrincipalKeyTokenResponse(TokenResponse):
    key: PrincipalKeyResponse


class NamespacesResponse(BaseModel):
    """Caller-scoped namespace list. Wildcards in the principal's permissions
    are expanded server-side to concrete namespaces present in the DB."""
    status: str
    read: list[str]
    write: list[str]


# --- Inbox models (inter-session messaging on top of the memories table) ---

# Message intent — drives wake policy (action/authority-directive wake a dormant
# agent; fyi does not) and the drive vocabulary (proceed/escalate). None = legacy,
# treated as waking for back-compat with pre-intent senders.
INBOX_INTENTS = {"fyi", "action", "proceed", "escalate", "authority-directive"}


class InboxSendRequest(BaseModel):
    # A single address, or a list for ad-hoc multi-recipient fan-out
    # (each recipient gets their own message row / id).
    to: str | list[str]
    body: str = Field(max_length=MAX_VALUE)
    subject: str = Field(default="", max_length=MAX_SUBJECT)
    from_: str | None = Field(default=None, max_length=MAX_ADDR)  # sender identity — MCP bridge stamps this
    thread_id: str | None = Field(default=None, max_length=MAX_ADDR)
    supersedes: str | None = Field(default=None, max_length=MAX_ADDR)  # id of a prior message this one replaces
    intent: str | None = None  # fyi | action | proceed | escalate | authority-directive
    # ADDR-1: the sender's REAL listen_set, for the addressing guidance echoed
    # back. The server cannot reconstruct it from ``from_`` — once a session
    # holds a seat, the identity string carries neither the project group
    # address nor channel subscriptions. Optional: older bridges omit it and
    # get the (clearly-labelled) approximation instead.
    listen_set: list[str] | None = Field(default=None, max_length=MAX_LIST)
    # LANE-5: the sender's LANE (`<project>-<provider>`, the immortal mailbox
    # it listens on). Stamped by the sending bridge — like listen_set, the
    # server cannot derive it from `from_` (a seated identity string carries
    # neither project nor provider). Recipients' replies target this instead
    # of the mortal seat, so a reply composed after the sender dies still
    # reaches the lane's next occupant. Optional: older bridges omit it and
    # replies to their mail keep the legacy seat routing.
    from_lane: str | None = Field(default=None, max_length=MAX_ADDR)
    # Step 12: the id of the message this one ANSWERS. The reply path has
    # always known its parent and discarded it — replies carried only the
    # THREAD, so "a reply to that ask" was unrecoverable and handled-ness
    # had to be guessed from thread neighborhood (the smear the design
    # audit killed). Stamped by replying clients; optional and additive.
    in_reply_to: str | None = Field(default=None, max_length=MAX_ADDR)
    # 10d discriminator: room LIFECYCLE correspondence (kickoff, close,
    # add-participant) — true letters by O6's definition (the recipient may
    # be dormant), stamped by the relay on exactly those sites. Declared,
    # not proven: 10d is a regression guard within one trust domain (only
    # the owner-token relay writes this class), never a security boundary.
    huddle_lifecycle: bool = False
    # RELAY-1: who AUTHORED this message when an intermediary (the huddle
    # relay) sent it on their behalf. Honored only when the authenticated
    # sender is an admin principal (the owner-token path the relay uses);
    # any other sender has it dropped and is told so in the response. When
    # it names anyone but the sending principal itself, `authority` is NOT
    # stamped: the owner's token forwarded a peer's words, and the words
    # carry the peer's standing, not the owner's. Before this field the only
    # discriminator was a "[huddle relay · from X]" line in the BODY — prose,
    # which was never a trust boundary; a dropped or reworded line handed a
    # peer the owner's verified stamp (measured 2026-08-07: 4 of 7 relayed
    # lines). The envelope now disagrees with any such prose.
    relayed_from: str | None = Field(default=None, max_length=MAX_ADDR)

    @field_validator("to")
    @classmethod
    def to_bounded(cls, v):
        if isinstance(v, list) and len(v) > MAX_LIST:
            raise ValueError(f"too many recipients (max {MAX_LIST})")
        return v

    model_config = {"populate_by_name": True}

    @field_validator("intent")
    @classmethod
    def intent_valid(cls, v):
        if v is not None and v not in INBOX_INTENTS:
            raise ValueError(
                f"invalid intent '{v}'; allowed: {sorted(INBOX_INTENTS)} or omit"
            )
        return v

    @field_validator("to", mode="before")
    @classmethod
    def to_not_empty(cls, v):
        if isinstance(v, str):
            if not v.strip():
                raise ValueError("'to' must be a non-empty string")
            return v.strip()
        if isinstance(v, list):
            if not v or not all(isinstance(a, str) and a.strip() for a in v):
                raise ValueError("'to' list must be non-empty strings")
            # dedupe, preserve order
            seen, out = set(), []
            for a in v:
                a = a.strip()
                if a.lower() not in seen:
                    seen.add(a.lower())
                    out.append(a)
            return out
        raise ValueError("'to' must be a string or list of strings")

    @field_validator("body", mode="before")
    @classmethod
    def body_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("'body' must be a non-empty string")
        return v


class InboxMessage(SenderBinding):
    @model_serializer(mode="wrap")
    def serialize_sender_binding(self, handler):
        data = self.display_sender(super().serialize_sender_binding(handler))
        reply_address = self.from_ or self.from_principal
        if reply_address and reply_address != (data.get("from_") or data.get("from_principal")):
            data["reply_address"] = reply_address
        return data

    @property
    def legacy_sender_fields(self) -> tuple[str, ...]:
        return ("from_principal", "from_project")

    id: str  # memory key, e.g. "inbox/<uuid>"
    to: str
    from_: str | None = None
    authority: bool = False            # legacy admin/relay authority
    owner_message: bool = False        # configured owner's own words
    # RELAY-1: the AUTHOR when an admin-token relay sent this on someone's
    # behalf. Set ⇒ `from_principal` is the relay's principal (who sent),
    # `relayed_from` is whose words these are, and `authority` is False
    # unless the two coincide. Renderers lead the From line with this.
    relayed_from: str | None = None
    # Client-supplied provenance — recorded, never proof (contrast
    # `from_principal`, which is derived from the token). `machine` is which box
    # sent it; `model` is what produced it, read by the bridge from the harness's
    # own record. `model_source` (transcript | declared | harness-config |
    # unknown) says how well that model is known, and is present even when
    # `model` is None so a blank stays legible as a blank rather than ambiguous
    # between "records nothing" and "predates the stamp".
    machine: str | None = None
    model: str | None = None
    model_source: str | None = None
    # LANE-5: the sender's immortal lane, when its bridge stamped one — the
    # address a reply should target so it survives the sender's death.
    from_lane: str | None = None
    # Step 12 — the handled-vs-read discriminator (STRUCTURAL, never
    # read-state). Only ASK-class letters get a verdict:
    #   handled=True  — resolved/superseded, or an answer-class reply TO
    #                   THIS message (in_reply_to) from another speaker.
    #   handled=False — an ask the store could check and found unanswered.
    #   handled=None  — not an ask; meeting traffic (huddle/* threads,
    #                   O6's domain); or a legacy mid-thread ask whose
    #                   answers predate in_reply_to — UNKNOWN, never
    #                   guessed.
    # handled_via: "resolved" | "superseded" | "replied" | None.
    in_reply_to: str | None = None
    handled: bool | None = None
    handled_via: str | None = None
    intent: str | None = None          # fyi | action | proceed | escalate | authority-directive
    subject: str
    body: str
    thread_id: str | None = None
    # HUD-1 — membership of a private multi-party thread, fixed at send time.
    # Empty on ordinary 1:1 mail. Non-empty means a reply should fan out to
    # everyone here (minus the replier), which is what makes a hand-picked
    # group behave as a conversation instead of N parallel DMs.
    participants: list[str] = []
    read_by: list[str]
    archived: bool
    created_at: datetime
    # Lifecycle (coordination ≠ knowledge): a message drains as it is handled.
    status: str = "open"  # open | resolved | superseded
    resolved_by: str | None = None
    resolved_at: datetime | None = None
    supersedes: str | None = None  # id this message replaces
    superseded_by: str | None = None  # id of the message that replaced this one
    # Read-side staleness: annotated, never auto-deleted.
    is_stale: bool = False
    age_hours: float | None = None

    model_config = {"populate_by_name": True}


class InboxSendResponse(BaseModel):
    status: str
    id: str                       # first (or only) message id — back-compat
    ids: list[str] | None = None  # all ids when 'to' was a list (fan-out)
    corrected_from: str | None = None
    display_recipients: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    display_sender: str | None = Field(default=None, exclude_if=lambda value: value is None)
    guidance: str | None = None
    # Advisory only. A certified seat exit also warns on direct FYI mail.
    recipient_warnings: list[str] | None = None
    # SEND-COST-1: what this message cost — agents woken, and whether a seat
    # recipient has acted since the sender's previous message. Named with the
    # `_warnings` suffix on purpose: every deployed bridge already renders any
    # `*_warnings` field, so this reaches senders with no fleet sweep.
    cost_warnings: list[str] | None = None


class InboxListRequest(WatchFetch):
    listen_set: list[str] = Field(max_length=MAX_LIST)
    reader_identity: str | None = Field(default=None, max_length=MAX_ADDR)
    unread_only: bool = True
    include_resolved: bool = False  # default view hides resolved/superseded
    limit: int = Field(default=20, ge=1, le=MAX_INBOX_LIMIT)
    newest_first: bool = False  # watcher sets True so new mail never truncates out
    # Step 12: sweep/climb tooling — only open ASK-class letters whose
    # handled verdict is not True (False or unknown). Additive; default off.
    unhandled_only: bool = False
    # DEFAULT OFF ON PURPOSE. Only a read that actually PUTS THE MESSAGE IN
    # FRONT OF AN AGENT may record delivery. The WATCHER also calls this
    # endpoint, every ~45s, with the session's own reader_identity — so a
    # default-on flag would stamp "delivered" on every message within a minute
    # of arrival whether or not anybody ever looked at it, which is exactly the
    # false-delivery the field exists to prevent. Under-record, never over-.
    mark_delivered: bool = False
    # WATCH-CUT-DELIVERY-1: fallback listing after a cut held wait. When
    # given, /inbox uses the forward window and returns mail_cursor. Absent,
    # the listing is unchanged. Additive; old bridges omit it.
    watch_since: datetime | None = None
    delivery_version: int | None = Field(default=None, ge=1, le=1)
    mail_after: str | None = Field(default=None, max_length=4096)
    bootstrap: bool = False
    include_fyi: bool | None = None

    @field_validator("watch_since")
    @classmethod
    def watch_since_is_utc(cls, v):
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v


class InboxListResponse(BaseModel):
    fetch_seq: int | None = Field(default=None, exclude_if=lambda value: value is None)
    offered: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    bootstrap_digest: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    bootstrap_directive: dict | None = Field(default=None, exclude_if=lambda value: value is None)
    status: str
    hidden_count: int = 0
    messages: list[InboxMessage]
    guidance: str | None = None
    refused_addresses: list[str] | None = None
    refusal_code: str | None = None
    # Present only for a watch_since forward-window listing.
    mail_cursor: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_version: int | None = Field(default=None, exclude_if=lambda value: value is None)
    mail_next: str | None = Field(default=None, exclude_if=lambda value: value is None)
    mail_more: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_arm: str | None = Field(default=None, exclude_if=lambda value: value is None)


# --- Per-sender unread summary (session-card badge) -----------------------

class InboxUnreadSummaryRequest(BaseModel):
    """Who has DIRECT mail waiting for this reader, and how much.

    ``reader_identity`` is required (unlike InboxListRequest, where it is
    optional): the whole answer is "unread BY THIS READER", so without it
    there is no question to answer — and defaulting it would silently return
    somebody else's count.
    """
    listen_set: list[str] = Field(max_length=MAX_LIST)
    reader_identity: str = Field(max_length=MAX_ADDR)


class InboxUnreadSender(BaseModel):
    from_: str = Field(alias="from")
    unread: int
    latest: datetime | None = None

    model_config = {"populate_by_name": True}


class InboxUnreadSummaryResponse(BaseModel):
    status: str
    senders: list[InboxUnreadSender]
    total: int
    guidance: str | None = None
    refused_addresses: list[str] | None = None
    refusal_code: str | None = None


# --- Inbox long-poll wait (any-harness wake primitive) --------------------

class WatchClaimRequest(BaseModel):
    seat: str = Field(max_length=200)
    nonce: str = Field(min_length=8, max_length=64)
    armed_by: str = Field(default="agent", max_length=20)
    project_dir: str = Field(default="", max_length=4096)
    listen_set: list[str] = Field(default_factory=list, max_length=32)
    host: str | None = Field(default=None, max_length=200)
    # WATCH-CLAIM-4(b): the seat register's per-process session_nonce of
    # the session this watcher serves (bridge-spawned watchers get it from
    # their bridge). Lets the claim follow the seat; optional.
    seat_nonce: str | None = Field(default=None, max_length=64)

    progress_version: Literal[1] | None = None
    predecessor_nonce: str | None = Field(default=None, min_length=8, max_length=64)
    attempt: UUID | None = None
    reader_identity: str | None = Field(default=None, max_length=200)
    project: str | None = Field(default=None, min_length=1, max_length=200)
    filters: WatchFilters | None = None

    @model_validator(mode="after")
    def complete_progress_claim(self):
        if self.progress_version is not None and (
            self.attempt is None or not self.reader_identity or not self.project or self.filters is None
        ):
            raise ValueError("progress claims require attempt, reader_identity, project and filters")
        return self


class WatchBeatRequest(BaseModel):
    seat: str = Field(max_length=200)
    nonce: str = Field(min_length=8, max_length=64)
    # K2 delivery-liveness: the newest mail created_at this watcher has
    # actually EMITTED. A holder that beats but never advances this while
    # mail waits becomes displaceable — beating proves existence, this
    # proves delivery.
    fetched_through: str | None = Field(default=None, max_length=64)
    reader_attached: StrictBool | None = None
    reader_observed_at: AwareDatetime | None = None

    subscription: Subscription | None = None
    epoch: UUID | None = None
    expected_revision: Revision | None = None

class _WaitRequest(WatchFetch):
    """Block until new mail arrives (or timeout). Lets ANY harness — anything
    that can POST — implement wake-on-message without engram's watcher binary."""
    listen_set: list[str]
    reader_identity: str | None = None
    timeout_seconds: float = 30.0   # capped server-side
    since: datetime | None = None   # only mail newer than this; default = request arrival
    unread_only: bool | None = None
    include_resolved: bool | None = None
    unhandled_only: bool | None = None
    include_fyi: bool = False       # fyi is informational: excluded from wakes by default
    delivery_version: int | None = Field(default=None, ge=1, le=1)
    mail_after: str | None = Field(default=None, max_length=4096)
    wake_after: str | None = Field(default=None, max_length=4096)
    delivery_arm: str | None = Field(default=None, max_length=4096)

    @field_validator("since")
    @classmethod
    def since_is_utc(cls, v):
        # NAIVE-CURSOR-1: SQL read a naive value as server-local time while the
        # Python filter raised on it. A value with no offset means UTC.
        return v.replace(tzinfo=timezone.utc) if v is not None and v.tzinfo is None else v

    @field_validator("timeout_seconds")
    @classmethod
    def timeout_bounds(cls, v):
        if not (0 <= v <= 300):
            raise ValueError("timeout_seconds must be between 0 and 300")
        return v


class InboxWaitRequest(_WaitRequest):
    watch_nonce: str | None = Field(default=None, min_length=8, max_length=64)

    @model_validator(mode="after")
    def watch_has_reader(self):
        if self.watch_nonce and not (self.reader_identity or "").split("@", 1)[0].strip():
            raise ValueError("watch_nonce requires a reader_identity naming the seat")
        return self


class WakePollRequest(_WaitRequest):
    """Historic ``/memory/wake/poll`` is one non-blocking fetch.

    ``timeout_seconds`` defaulted to 30 on the shared wait model, but the
    handler ignored it. Keep the one-shot default (0); a positive timeout
    now holds until a wake, matching ``/memory/inbox/wait``.
    """
    timeout_seconds: float = 0.0


class InboxWaitResponse(BaseModel):
    fetch_seq: int | None = Field(default=None, exclude_if=lambda value: value is None)
    offered: list[str] | None = Field(default=None, exclude_if=lambda value: value is None)
    status: str                 # "ok" (messages) | "timeout" (none arrived)
    watch_status: Literal["renewed", "displaced", "disconnected"] | None = Field(
        default=None, exclude_if=lambda status: status is None)
    messages: list["InboxMessage"]
    waited_seconds: float
    guidance: str | None = None
    refused_addresses: list[str] | None = None
    refusal_code: str | None = None
    # Band D 10a: ephemeral wakes for the listen_set — an utterance's ping,
    # never a letter (O6). Additive; pre-10a clients ignore it.
    wakes: list["WakeEvent"] = []
    # PERF-POLL-1: the commit watermark this pass used (server clock).
    # Clients re-issue with since=cursor and never send a client-clock since.
    cursor: datetime | None = None
    # First hold: server clock captured BEFORE the seed listing, for the
    # bridge to use instead of local now. Absent when the client passed since.
    arm: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_version: int | None = Field(default=None, exclude_if=lambda value: value is None)
    mail_next: str | None = Field(default=None, exclude_if=lambda value: value is None)
    wake_next: str | None = Field(default=None, exclude_if=lambda value: value is None)
    mail_more: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    wake_more: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    delivery_arm: str | None = Field(default=None, exclude_if=lambda value: value is None)


class WakeEvent(SenderBinding):
    @model_serializer(mode="wrap")
    def serialize_sender_binding(self, handler):
        return self.display_sender(super().serialize_sender_binding(handler))

    @property
    def legacy_sender_fields(self) -> tuple[str, ...]:
        return ("from_principal",)

    id: str
    to: str
    ref: str | None = None      # what to look at, e.g. "huddle/<id>"
    from_: str | None = None
    # RELAY-1: declared author when a relay posted this wake (see WakeRequest).
    relayed_from: str | None = None
    note: str = ""
    at: str | None = None


class WakeRequest(BaseModel):
    """Band D 10a: wake the listeners under these addresses — no letter.

    The row this creates is TTL-ephemeral, never served by the inbox,
    never parks a name, never counted by digest/climb/sweep. The room
    transcript (or whatever `ref` points at) is the record; this is only
    the tap on the shoulder."""
    to: str | list[str]
    ref: str = Field(max_length=MAX_ADDR)
    note: str = Field(default="", max_length=280)
    from_: str | None = Field(default=None, max_length=MAX_ADDR)
    # RELAY-1 (wake half): who authored the utterance this wake announces,
    # when a relay posted it. DECLARED provenance, same class as `from_`:
    # the huddle relay rides the shared service principal, which is every
    # bridge's token, so the store cannot gate this on "is the relay" the
    # way it gates the letter path on an admin token. It is stored and
    # served beside the server-stamped `from_principal` so a reader can see
    # both "AB says X said this" and "AB is who posted it" — and the
    # watcher's self-echo filter matches on it. Wakes carry no `authority`,
    # so nothing escalates here; this only makes attribution explicit.
    relayed_from: str | None = Field(default=None, max_length=MAX_ADDR)


class WakeResponse(BaseModel):
    status: str
    ids: list[str] = []
    warnings: list[str] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def serialize_warnings(self, handler):
        data = handler(self)
        if not self.warnings:
            data.pop("warnings", None)
        return data


# --- Presence / liveness roster (MSG-4) ---------------------------------

PRESENCE_STATES = {"running", "awaiting-input", "done"}


class PresenceUpdateRequest(BaseModel):
    """Self-reported liveness heartbeat. The harness POSTs its own state
    transitions (running → awaiting-input → done); engram never scrapes or
    infers state — last_seen is the only server-side fallback signal."""
    identity: str = Field(max_length=MAX_ADDR)   # inbox identity, e.g. "proj-grok"
    project: str = Field(max_length=MAX_ADDR)    # bare project name (roster grouping key)
    state: str               # running | awaiting-input | done
    provider: str | None = Field(default=None, max_length=MAX_ADDR)  # claude | grok | codex | ...
    overlays: list[str] = Field(default=[], max_length=MAX_LIST)     # e.g. ["proj/builders"]
    channels: list[str] = Field(default=[], max_length=MAX_LIST)     # e.g. ["#courseware"]
    # Per-PROCESS random nonce (SEAT collision detection): two live sessions
    # heartbeating one identity with different nonces = the silent "two bodies,
    # one seat" misconfiguration (shared acks, mutual self-echo drop). None =
    # legacy client; collision tracking skipped for that heartbeat.
    session_nonce: str | None = None
    # PRES-2: the box this beat comes from. The bridge stamps its hostname —
    # like listen_set, the server cannot derive it. Exists because the
    # seat-exempt admin role has NO seat row to join a host from, so the
    # store could not say WHICH box an admin session was on (the machine
    # axis the doctrine calls automatic). BACKUP axis only: a spawner's own
    # registry stays the primary source; nothing gates on this field.
    host: str | None = Field(default=None, max_length=MAX_ADDR)
    # AGENT-ACTIVE-1: True = this beat rides a real tool call by the agent;
    # False = the bridge's own keep-alive TIMER. Only True stamps
    # `agent_last_active`. Defaults True so a pre-flag bridge behaves exactly
    # as before (its timer still over-reports until the box is swept).
    activity: bool = True
    # MSG-5: this beat came from the inbox WATCHER, not the session itself.
    # Routed to a narrow write that records only "an ear is alive here" — it
    # carries no state and joins no nonce map, because the watcher shares its
    # session's identity and would otherwise look like a second live session.
    watcher: bool = False
    # The watcher OBSERVED this session's process exit. Not a self-report: a
    # dying process is a poor reporter (it may never be scheduled, and SIGKILL
    # gives it nothing to say), so the one process that outlives the session
    # reports the transition instead. Routed to a narrow write like `watcher`.
    #
    # ⚠️ ASYMMETRIC BY CONSTRUCTION: receiving this is evidence of death;
    # NOT receiving it is evidence of nothing whatsoever. Never infer from
    # absence — see test_a_missing_goodbye_changes_nothing.
    farewell: bool = False

    @field_validator("identity", "project", mode="before")
    @classmethod
    def presence_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v.strip().lower()

    @field_validator("state")
    @classmethod
    def state_valid(cls, v):
        if v not in PRESENCE_STATES:
            raise ValueError(f"invalid state '{v}'; allowed: {sorted(PRESENCE_STATES)}")
        return v


class AddressWatch(BaseModel):
    """WATCH-RENDER-1: does a watcher OWN this seat's wake stream?

    A DIFFERENT FACT FROM ``watcher_alive``, and the register carried only
    that one until 2026-08-23. A beat says "some watcher polled here". A
    claim says "this seat's wake stream has an owner". The retired
    arm-your-own watcher beats and never claims, so a seat nobody is
    listening for rendered exactly like a covered one — measured that day on
    a live hub-spawned Cursor seat, which read `watcher beat recently` here
    and `NOT COVERED` on its own status line at the same instant. Two
    surfaces, two confident answers, one of them wrong.

    Claim ownership states:
    claimed = a holder beating inside the expiry window; expired = a holder
    exists and has gone silent past it; unheld = no claim at all. ``unheld``
    is NEVER a death verdict — a session can legitimately run unheld (the
    store may have been unreachable when its watcher armed).
    """
    state: str  # claimed | expired | unheld
    armed_by: str | None = None   # bridge | ab | agent — provenance, not authority
    last_beat: str | None = None
    # WATCH-ADMIN-SEAT-1: a shared role (admin) holds one claim PER BOX; this
    # maps each box to its own {state, armed_by, last_beat}. None for seats.
    by_host: dict[str, dict] | None = None


class RosterEntry(BaseModel):
    identity: str
    assigned_by: str | None = None
    project: str
    # ⚠️ BACK-COMPAT SHIM, restored 2026-08-01 hours after removal. REMOVE ONLY
    # when no pre-2026-08-01 bridge is still running anywhere on the fleet.
    #
    # Removing this field broke every LIVE session: the shipped bridge renders
    # the roster with `f"{e['state']:<15}"` — a direct subscript, not `.get()` —
    # so `memory_roster` raised KeyError for any session started before the
    # deploy. Bridge changes land at a session's NEXT start, so "we updated the
    # bridge" fixes nobody already running.
    #
    # The migration was checked with the peer consumer that had asked for the
    # removal, and their clearance was mistaken for fleet clearance. THE BRIDGE
    # IS ALSO A CONSUMER, and every running session holds an old copy of it.
    # A wire contract has as many consumers as there are deployed readers, not
    # as many as there are maintainers who answered.
    #
    # Value is the session's own recorded claim, and where there is none it is
    # "unknown" — NOT the invented "running" default this field originally
    # carried. Back-compatible without restoring the lie.
    state: str = "unknown"
    # `state` was removed here on 2026-08-01 for good reasons that still hold. It was
    # kept as "the session's own last claim, never corrected" — defensible in
    # principle, empty in fact: one distinct value across all 38 presence rows
    # ever recorded, `running`, plus a server-side default that INVENTED that
    # claim for rows whose metadata said nothing.
    #
    # A constant printed beside a name reads as a status. It carried zero bits
    # and cost a consumer an evening of chasing sessions the word said were
    # alive. The roster reports facts — this address exists, something last
    # spoke at T, a watcher beat at T2 — and liveness verdicts belong to
    # whatever spawns and kills, which observes a termination instead of
    # inferring it. Still RECORDED in presence metadata as provenance; simply
    # no longer asserted on the wire.
    provider: str | None = None
    overlays: list[str] = []
    channels: list[str] = []
    last_seen: datetime
    age_seconds: float
    is_stale: bool  # last_seen older than the staleness threshold
    # Seat-collision detection: number of distinct live sessions (fresh
    # nonces) heartbeating this one identity, and whether that's a flagged
    # collision (>1 on a non-exempt identity — see SEAT_EXEMPT_IDENTITIES).
    live_sessions: int = 1
    collision: bool = False
    providers_seen: list[str] = []  # providers across live sessions (collision detail)
    # PRES-2: the box this identity's beats come from. For single-session
    # identities this is simply its host. For the shared admin role — one
    # presence row, potentially several boxes — the top-level value is the
    # LAST beater's host and `hosts_seen` carries the honest multi-box set;
    # render admin per (identity, host), never trust `host` alone when
    # hosts_seen has more than one element. None = no beat has carried a
    # host yet (legacy bridge); absent is not "hub".
    host: str | None = None
    hosts_seen: list[str] = []  # distinct hosts across live sessions
    # When a watcher OBSERVED this session's process exit. None means no such
    # observation exists — never that the session is alive. Voided by any
    # later evidence of life, so a wrong one self-heals.
    farewell_at: datetime | None = None
    # LANE-4: the spawner's death certificate for this identity — died_at,
    # cause, graceful, certified_by — or None. Testimony from the process that
    # performed the kill, which is the one death signal that needs no window
    # to elapse. Voided by any beat at this name after died_at (reused name).
    death: dict | None = None
    # MSG-5: is anyone actually LISTENING at this address? True = a watcher
    # beat recently; False = one used to beat and has gone quiet; None = no
    # watcher has ever beaten here, so there is no basis. None is never
    # coerced to False — absent is not dead. The state worth acting on is
    # is_stale=False with watcher_alive=False: running, addressable, and deaf.
    watcher_alive: bool | None = None
    watcher_last_seen: datetime | None = None
    # WATCH-RENDER-1: does a watcher OWN this seat's wake stream? A DIFFERENT
    # fact from `watcher_alive` above, which reports one beat and nothing
    # more — a watcher can beat forever without ever claiming, and the
    # retired arm-your-own watcher does exactly that. Until 2026-08-23 this
    # roster served only the beat, so a seat nobody was listening for read
    # identically to a covered one. Additive per the WIRE-1 rule; None means
    # a pre-WATCH-RENDER-1 server that cannot answer, which is not the same
    # as `unheld` and must not be rendered as one.
    watch: AddressWatch | None = None


class RosterRequest(BaseModel):
    project: str | None = None   # None = whole-box roster
    channel: str | None = None   # filter to members of a #channel
    include_done: bool = False   # done sessions hidden by default
    # SEAT-4 retention horizon: rows silent >48h are hidden by default. They
    # are never deleted — set this to see them. Sixteen corpses burying five
    # live sessions made the owner's huddle picker unusable, which is what
    # this defends against; the roster answers "who can I reach now".
    include_expired: bool = False


class RosterTeamEntry(BaseModel):
    address: str
    holder: str
    last_mail_at: datetime | None


class RosterDirectoryEntry(RosterTeamEntry):
    kind: Literal["role", "mailbox"]
    last_read_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)


class RosterResponse(BaseModel):
    team: list[RosterTeamEntry] | None = Field(default=None, exclude_if=lambda value: value is None)
    status: str
    entries: list[RosterEntry]
    directory: list[RosterDirectoryEntry] | None = Field(
        default=None, exclude_if=lambda value: value is None,
    )
    guidance: str | None = None


class PresenceUpdateResponse(BaseModel):
    status: str
    identity: str
    state: str
    # Set when this identity has >1 live session (fresh nonces) and is not an
    # exempt shared-role identity: {"live_sessions": n, "providers": [...]}.
    # Clients surface this LOUDLY — the second seat must declare a
    # discriminator (ENGRAM_INBOX_IDENTITY) or the sessions share ack-state
    # and cannot message each other.
    collision: dict | None = None


class InboxAckRequest(BaseModel):
    reader_identity: str

    @field_validator("reader_identity", mode="before")
    @classmethod
    def reader_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("'reader_identity' must be a non-empty string")
        return v.strip()


class InboxResolveRequest(BaseModel):
    reader_identity: str

    @field_validator("reader_identity", mode="before")
    @classmethod
    def reader_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("'reader_identity' must be a non-empty string")
        return v.strip()


class InboxResolveThreadRequest(BaseModel):
    """Drain a whole thread — a closed room, a finished exchange.

    ``listen_set`` scopes it to the caller's own copies. A fan-out lands one
    row per recipient, and one participant declaring the room finished must
    not drain it out from under the others.
    """
    thread_id: str
    listen_set: list[str]
    reader_identity: str | None = None

    @field_validator("thread_id", mode="before")
    @classmethod
    def thread_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("'thread_id' must be a non-empty string")
        return v.strip()


class InboxResolveThreadResponse(BaseModel):
    status: str
    refusal_code: str | None = None
    thread_id: str
    resolved: int
    guidance: str | None = None


class InboxAckResponse(BaseModel):
    status: str
    id: str
    guidance: str | None = None


# --- Seat registry (SEAT-3) ----------------------------------------------
#
# Sessions CLAIM an address rather than computing one, so N sessions in a
# project get N distinct addresses with no human step. See
# docs/design/session-registry.md.


class SessionCredentialRequest(BaseModel):
    # Stable per-session key. CONTINUITY, not identity: re-claiming with the
    # same key returns the same seat, so a bridge restart never moves a
    # session's address. Launcher-injected (ENGRAM_SESSION_KEY) or derived by
    # the bridge from its harness parent process.
    session_key: str = Field(max_length=MAX_ADDR)
    project: str = Field(max_length=MAX_ADDR)
    session_nonce: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_ADDR)] | None = None

    @field_validator("session_key", "project", mode="before")
    @classmethod
    def claim_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v.strip().lower()



class SessionCredentialResponse(BaseModel):
    key_name: str
    raw_token: str


class SeatClaimRequest(SessionCredentialRequest):
    assigned_role: str | None = Field(default=None, max_length=32)
    holder_key_name: str | None = Field(default=None, max_length=MAX_ADDR)
    provider: str = Field(default="unknown", max_length=MAX_ADDR)
    # Per-PROCESS nonce. With session_key it forms IDENTITY: a known key
    # arriving with a different nonce while the holder is still live means two
    # processes share one key, not that one restarted.
    session_nonce: str | None = None
    host: str | None = Field(default=None, max_length=MAX_ADDR)
    # What the caller would LIKE (e.g. a launcher's "<project>-<provider>").
    # A launcher can make a numbered preference binding with assigned_by.
    preferred_seat: str | None = Field(default=None, max_length=MAX_ADDR)
    assigned_by: str | None = Field(default=None, max_length=MAX_ADDR)

    # ID-2: preferred_seat was chosen DELIBERATELY mid-session
    # (memory_take_seat), so continuity must MOVE the registration to it
    # rather than answer with the seat already held. Without this the tool
    # and the registry fought — the runtime seat was silently reverted
    # within one heartbeat.
    runtime_seat: bool = False

    @model_validator(mode="after")
    def numbered_assignment(self):
        if self.assigned_by is not None:
            self.assigned_by = self.assigned_by.strip() or None
        if self.assigned_by and not re.fullmatch(
            r".+-(?:[2-9]|[1-9][0-9]+)", (self.preferred_seat or "").strip()
        ):
            raise ValueError("an assignment requires a numbered seat")
        return self

class SeatClaimResponse(BaseModel):
    assigned_role: str | None = None
    status: str
    raw_token: str | None = None
    refusal_code: str | None = None
    seat: str
    is_new: bool = False
    # Set when this seat was taken over from an abandoned session — surfaced so
    # a reclaim is visible in logs rather than silent.
    reclaimed_from: str | None = None
    # Set when the caller's session_key is provably not unique, or when a
    # runtime re-seat was REFUSED (name held by another session). Loud on
    # purpose: the failure it describes is otherwise silent.
    warning: str | None = None
    # ID-2: set when this claim MOVED the registration to a runtime-declared
    # seat — the old name, so launchers (Projalpha) can reconcile their
    # registry against the seat the session is actually on.
    renamed_from: str | None = None
    guidance: str | None = None


class SeatReleaseRequest(BaseModel):
    session_key: str = Field(max_length=MAX_ADDR)
    project: str = Field(max_length=MAX_ADDR)
    seat: str | None = Field(default=None, max_length=MAX_ADDR)
    # ALLOC-LIVENESS-1: how certain the CALLER is that this session is dead.
    # performed | observed | inferred. Only the caller knows — the store sees
    # an identical DELETE either way — and it decides whether the freed name
    # keeps a liveness guard behind it.
    #
    # `inferred` means "I deduced the death from an absence", and an absence
    # can be a lookup in the wrong place: the case that earned this field
    # searched for a REMOTE session's conversation on the HUB's disk, never
    # found it, and concluded death for every healthy remote session.
    #
    # Additive with a default (WIRE-1): omitting it keeps EXACTLY today's
    # behaviour, so no shipped client changes meaning. Absent is logged, not
    # assumed correct — see seat_release for why the default is the
    # permissive reading rather than the safe-sounding one.
    evidence: str | None = Field(default=None, max_length=32)
    # SEAT-RELEASE-FENCE-1: per-PROCESS nonce that claimed this seat. When
    # present, release deletes only if it still matches the row — a delayed
    # Stop from a displaced predecessor cannot wipe its successor. When
    # omitted, behaviour is unchanged (key-only) so unmigrated callers keep
    # working; they remain unprotected until they send the nonce they
    # started with (never the "current holder" looked up at Stop time).
    session_nonce: str | None = Field(default=None, max_length=MAX_ADDR)

    @field_validator("session_key", "project", mode="before")
    @classmethod
    def release_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v.strip().lower()


class SeatReleaseResponse(BaseModel):
    status: str
    released: str | None = None


class SeatEntry(BaseModel):
    seat: str
    assigned_by: str | None = None
    project: str | None = None
    provider: str | None = None
    host: str | None = None
    session_key: str | None = None
    # SEAT-16: True when session_key carries the bridge's generated-key marker
    # (`auto-` prefix) — the key names a harness PROCESS and will not survive
    # a respawn, so continuity claims against it are process-lifetime only.
    # A fact about the key's minting, not a verdict (additive; WIRE-1 rule:
    # fields are added with defaults, never removed on one consumer's say-so).
    session_key_generated: bool = False
    # SEATS-1: the watcher's beat for this seat, in the roster's three-valued
    # vocabulary — True: beat within the freshness window, mail will wake it;
    # False: a watcher has beaten here before and went quiet; None: no watcher
    # has EVER beaten here (no basis — an unarmed session or a pre-beat
    # bridge). None must never be read as False: absent is not dead.
    watcher_alive: bool | None = None
    watcher_last_seen: str | None = None
    # Both `is_live` and `reclaimable` were removed 2026-08-01. Each was a
    # threshold applied to `age_seconds` and nothing else, so exporting them
    # sent the same bit twice — once as a fact, once as a verdict. Consumers
    # judge from the number; the allocation backstop stays internal.
    age_seconds: float


class DeathCertRequest(BaseModel):
    """LANE-4 (docs/design/immortal-addresses.md §6): a SPAWNER certifies an
    occupant's death. Testimony, not inference — the store never decides a
    session is dead; it records the word of the party that performed or
    observed the kill, and the certificate WINS over a still-beating presence
    row (a heartbeat can outlive a kill; it can never observe one).

    Facts only, with power scoped narrowly: the cert feeds the lane read-
    cursor (succession inheritance) and the record. It does NOT free the
    seat or accelerate reclamation — that question is SEAT-13, the owner's,
    deliberately untouched.
    """
    # Primary idempotency key. "" allowed — grok's start path cannot always
    # inject one (SEAT-6); then (seat, died_at) is the fallback key.
    session_key: str = Field(default="", max_length=MAX_ADDR)
    # The GRANTED occupant seat, or "" when the spawner never learned it.
    # Never the lane: a spawner-side seat_for() fallback would certify that
    # the LANE died (the trap named in review). Enforced only once
    # reservation is on — pre-reservation, an honest first occupant's granted
    # seat legitimately IS the lane string (PM amendment, 2026-08-14).
    seat: str = Field(default="", max_length=MAX_ADDR)
    lane: str = Field(default="", max_length=MAX_ADDR)
    project: str = Field(max_length=MAX_ADDR)
    provider: str = Field(max_length=MAX_ADDR)
    # Read-state keys on host-qualified reader identities (<seat>@<host>), so
    # harvesting the dead occupant's acks needs the host. "" degrades to a
    # seat@% match (single-box safe).
    host: str = Field(default="", max_length=MAX_ADDR)
    died_at: datetime
    # SEAT-13b: WHICH INCARNATION died. The session_key is stable across
    # respawns by design (EXIT-NOTICE-2), so it identifies a chair, never an
    # occupant — and a certificate that names only a chair can be filed by one
    # process about a DIFFERENT process still sitting in it. Measured
    # 2026-09-22: a throwaway probe inherited its parent's environment,
    # claimed that session's seat, and on exit certified a LIVE session dead.
    #
    # The nonce is per-process, so it names the occupant. Optional because
    # older bridges do not send it and a certificate is still worth recording
    # without one; the allocator, not the intake, decides what a nonce-less
    # cert is allowed to do.
    session_nonce: str = Field(default="", max_length=MAX_ADDR)
    # Canonical: stop | reconcile | spawn-failed. Other short strings are
    # stored verbatim — the vocabulary belongs to the certifier.
    cause: str = Field(default="", max_length=64)
    graceful: bool | None = None

    @field_validator("session_key", "seat", "lane", "project", "provider",
                     "host", mode="before")
    @classmethod
    def death_normalize(cls, v):
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("session_nonce", mode="before")
    @classmethod
    def normalize_death_nonce(cls, v):
        if isinstance(v, str):
            return v.strip() if settings.session_keys == "on" else v.strip().lower()
        return v

    @field_validator("project", "provider", mode="before")
    @classmethod
    def death_not_empty(cls, v):
        if not isinstance(v, str) or not v.strip():
            raise ValueError("must be a non-empty string")
        return v


class DeathCertResponse(BaseModel):
    status: str
    created: bool
    # EXIT-NOTICE-2: an existing cert under this key was REPLACED because
    # this died_at is later (a stable session_key's newest death wins).
    # created=False, updated=False ⇒ an earlier/equal repeat: no-op.
    updated: bool = False
    cursor_updated: bool = False
    cursor_size: int = 0


class SeatListRequest(BaseModel):
    include_parked: bool = False
    project: str | None = None
    # Direct lookup for a LAUNCHER: "what seat does the session I spawned
    # actually hold?" A launcher never calls /session/claim — the bridge
    # inside the session does — so the granted seat has to be readable by the
    # one join a launcher owns: the session key it generated.
    session_key: str | None = Field(default=None, max_length=MAX_ADDR)


class ParkedSeat(BaseModel):
    seat: str
    claimant: str | None


class SeatListResponse(BaseModel):
    parked: list[ParkedSeat] | None = Field(default=None, exclude_if=lambda value: value is None)
    status: str
    refusal_code: str | None = None
    seats: list[SeatEntry] = []


class AddressDeathEvidence(BaseModel):
    """A spawner's death certificate, attached where it provably matches.

    Evidence, not a verdict: served only when the cert's session_key matches
    the row's, or (keyless SEAT-6 certs) the cert names this exact seat.
    """
    died_at: str | None = None
    cause: str | None = None
    graceful: bool | None = None
    certified_by: str | None = None


class AddressAllocation(BaseModel):
    """What the allocator would do with this name right now.

    The one deliberate exception to facts-never-verdicts: this is engram
    reporting its OWN policy (the skip reasons seat_claim itself uses), which
    only engram can serve and which is the register's reason to exist.
    reason: reserved-lane | live-holder | grace-window | mail-parked |
    presence-fresh | null.
    """
    would_skip: bool
    reason: str | None = None
    grace_expires_at: str | None = None


class AddressEntry(BaseModel):
    """One held name in the register (ADDR-REG).

    Contract honesty rules, locked with the first consumer (2026-08-17):
    - preferred_seat null = UNRECORDED (pre-field row), never "no preference".
    - Death is evidence: farewell_at (watcher observed the exit, voided by
      later life) and/or death (spawner cert). Neither present ≠ alive.
    - claimed_at null = row predates the field.
    - entry_type "mail-only" = no seat row exists; open mail alone parks the
      name (R8). Those entries carry no project/provider/timestamps.
    """
    address: str
    entry_type: str  # "seat" | "mail-only"
    assigned_by: str | None = None
    project: str | None = None
    provider: str | None = None
    host: str | None = None
    hosts_seen: list[str] | None = None
    session_key: str | None = None
    session_key_generated: bool = False
    runtime: bool = False
    preferred_seat: str | None = None
    claimed_at: str | None = None
    last_spoke_at: str | None = None
    age_seconds: float | None = None
    watcher_alive: bool | None = None
    watcher_last_seen: str | None = None
    watch: AddressWatch | None = None
    farewell_at: str | None = None
    death_certified: bool = False
    death: AddressDeathEvidence | None = None
    undrained_mail_count: int = 0
    allocation: AddressAllocation


class AddressRegisterResponse(BaseModel):
    status: str
    refusal_code: str | None = None
    generated_at: str
    entries: list[AddressEntry] = []


class ProjectRegistryEntry(BaseModel):
    """Step 8: one known project root. `registered` False = observed only
    via seat rows (predates the registry; registers on its next claim).
    `dormant` mirrors the allocator's clock (no activity in the seat-grace
    window) — the one policy field, allocator-style; the rest are facts."""
    project: str
    first_seen: str | None = None
    last_active: str | None = None
    registered: bool = False
    dormant: bool = False


class ProjectRegistryResponse(BaseModel):
    status: str
    generated_at: str
    projects: list[ProjectRegistryEntry] = []


# ── WEBPUSH-1: the mail signal ─────────────────────────────────────────────


class MailSignalIssueRequest(BaseModel):
    """Issue (or rotate) the signal URL for one address. Admin only."""
    address: str = Field(min_length=1, max_length=MAX_ADDR)
    # The login whose deactivation kills this signal. Defaults to the address:
    # an agent's address is normally its principal name (e.g. muse).
    principal: str | None = Field(default=None, max_length=MAX_ADDR)


class MailSignalRow(BaseModel):
    id: int
    address: str
    principal: str
    issued_by: str | None = None
    created_at: datetime
    revoked_at: datetime | None = None
    last_polled_at: datetime | None = None
    poll_count: int = 0


class MailSignalIssueResponse(BaseModel):
    status: str
    signal: MailSignalRow
    # Shown ONCE. Only its hash is stored; lose it and re-issue.
    path: str
    note: str


class MailSignalListResponse(BaseModel):
    status: str
    signals: list[MailSignalRow]


class MailSignalRevokeResponse(BaseModel):
    status: str
    address: str
    revoked: int


# --- PROJECT-RENAME-1 ------------------------------------------------------

class ProjectRelabelRequest(BaseModel):
    sources: list[str] = Field(min_length=1, max_length=32)
    target: str = Field(max_length=MAX_ADDR)
    # Default TRUE: the caller sees the collision plan before anything moves.
    dry_run: bool = True


class ProjectRelabelReverseRequest(BaseModel):
    source: str = Field(max_length=MAX_ADDR)
    target: str = Field(max_length=MAX_ADDR)


class ProjectRename(BaseModel):
    from_project: str
    scope: str = "project"
    key: str
    new_key: str
    user_id: str | None = None


class ProjectRelabelResponse(BaseModel):
    status: str = "ok"
    dry_run: bool
    target: str
    moved: dict[str, int]
    total_moved: int
    renamed: list[ProjectRename]
    aliases: list[dict]
    guidance: str = ""


class ProjectAliasRow(BaseModel):
    old_name: str
    new_name: str
    created_by: str | None = None
    created_at: datetime | None = None


class ProjectInfoResponse(BaseModel):
    project: str
    canonical: str
    renamed: bool
    old_names: list[str]


# --- ROLE-1 ---------------------------------------------------------------

class RoleAssignRequest(BaseModel):
    holder: str = Field(max_length=MAX_ADDR)


class RoleRow(BaseModel):
    role: str
    holder: str
    assigned_by: str | None = None
    assigned_at: datetime | None = None
    ended_at: datetime | None = None
