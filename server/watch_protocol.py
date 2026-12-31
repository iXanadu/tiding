from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

Sequence = Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)]
Stream = Literal["mail", "wake", "bootstrap"]
Revision = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
Subscription = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]


class WatchFilters(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    unread_only: bool = True
    include_resolved: bool = False
    unhandled_only: bool = False
    include_fyi: bool = False
    include_existing: bool = False


class WatchFence(BaseModel):
    seat: str = Field(min_length=1, max_length=200)
    nonce: str = Field(min_length=8, max_length=64)
    subscription: Subscription
    epoch: UUID
    expected_revision: Revision | None = None


class WatchCommitRequest(WatchFence):
    model_config = ConfigDict(extra="forbid")

    expected_revision: Revision
    op_uuid: UUID
    accepted: dict[Stream, Sequence] = Field(min_length=1)


class WatchFetch(BaseModel):
    seat: str | None = Field(default=None, min_length=1, max_length=200)
    nonce: str | None = Field(default=None, min_length=8, max_length=64)
    subscription: Subscription | None = None
    epoch: UUID | None = None
    expected_revision: Revision | None = None
    fetch_seq: Sequence | None = None
    advance_after: dict[Stream, Sequence] = Field(default_factory=dict)

    @model_validator(mode="after")
    def complete_watch_fetch(self):
        fields = ("seat", "nonce", "subscription", "epoch", "expected_revision", "fetch_seq")
        if self.advance_after or any(getattr(self, field) is not None for field in fields[2:]):
            if any(getattr(self, field) is None for field in fields):
                raise ValueError("progress polling requires a complete fence and fetch_seq")
            if self.delivery_version != 1:
                raise ValueError("progress polling requires delivery_version=1")
        return self

    def watch_fence(self) -> WatchFence:
        return WatchFence.model_validate(self, from_attributes=True)
