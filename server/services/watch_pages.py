"""Read watch pages from committed positions and server-issued offers."""

import json
from copy import deepcopy
from datetime import datetime

from fastapi import HTTPException

from server.services.delivery_cursor import (
    beginning_position,
    capture_delivery_snapshot,
    decode_delivery_arm,
    decode_delivery_token,
    encode_delivery_token,
    listen_context,
    normalize_delivery_addresses,
)
from server.services.memory_service import FORWARD_WINDOW_LIMIT, inbox_list_page, wake_list_fresh

_AUTHORITY = "authority-directive"


def _timestamp(value):
    return datetime.fromisoformat(value) if value else None


class WatchPages:
    def __init__(self, row, req, addresses, streams, principal_name):
        self.row = row
        self.binding = binding = json.loads(row["binding"])
        self.bootstrap = json.loads(row["bootstrap"])
        self.offers = json.loads(row["offers"])
        self.ctx = listen_context(binding["listen_set"])
        self.arm = decode_delivery_arm(row["arm"], context=self.ctx)
        self.reader = binding["reader"]
        self.own = {self.reader, binding["seat"]}
        self.filters = binding["filters"]
        self.streams = streams
        self.advance_after = req.advance_after
        if self.advance_after.keys() - set(streams):
            raise HTTPException(422, detail={"code": "watch_offer_stream_mismatch"})
        self.highwater = {stream: self.offers.get(stream, {}).get("highwater", 0) for stream in streams}
        self.scoped_reader = principal_name
        if (normalize_delivery_addresses(addresses) != binding["listen_set"]
                or (req.reader_identity or "").strip().lower() != self.reader
                or any(
                    getattr(req, field) != value for field, value in self.filters.items()
                    if field in req.model_fields_set
                )):
            raise HTTPException(409, detail={"code": "watch_binding_mismatch"})
        if any(getattr(req, field, None) is not None for field in (
            "since", "watch_since", "mail_after", "wake_after", "delivery_arm",
        )):
            raise HTTPException(422, detail={"code": "watch_server_positions_required"})
        if (getattr(req, "mark_delivered", False) or getattr(req, "newest_first", False)
                or ("limit" in req.model_fields_set and req.limit != FORWARD_WINDOW_LIMIT)):
            raise HTTPException(422, detail={"code": "watch_fixed_page_required"})
        if getattr(req, "watch_nonce", None) not in (None, req.nonce):
            raise HTTPException(409, detail={"code": "watch_binding_mismatch"})
        if "bootstrap" in streams and self.bootstrap["phase"] == "done":
            raise HTTPException(409, detail={"code": "watch_bootstrap_phase"})
        if "mail" in streams and self.bootstrap["phase"] != "done":
            raise HTTPException(409, detail={"code": "watch_bootstrap_phase"})

    def echo(self):
        fields = {"delivery_version": 1, "delivery_arm": self.row["arm"]}
        for stream in self.streams:
            key = "mail" if stream == "bootstrap" else stream
            fields[f"{key}_next"] = self.position(stream)
            fields[f"{key}_more"] = (
                not self.decode(stream, self.position(stream)).completed
                if stream == "bootstrap" else self.row[f"{stream}_more"]
            )
        return fields

    def position(self, stream):
        return self.bootstrap["next"] if stream == "bootstrap" else self.row[f"{stream}_next"]

    def decode(self, stream, token):
        return decode_delivery_token(
            token, stream="mail" if stream == "bootstrap" else stream, context=self.ctx,
        )

    async def read(self, conn, addresses):
        pages, payload = {}, {"messages": [], "wakes": []}
        snap = await capture_delivery_snapshot(conn)
        for stream in self.streams:
            pending = self.offers.get(stream, {}).get("page")
            after = self.advance_after.get(stream)
            start_token = pending.get("start", self.position(stream)) if pending else self.position(stream)
            seed = self.bootstrap
            if after is not None:
                if pending and after == self.highwater[stream]:
                    start_token = pending["next"]
                    if stream == "bootstrap":
                        seed = pending["bootstrap"]
                        if seed["phase"] == "done":
                            raise HTTPException(409, detail={"code": "watch_bootstrap_phase"})
                    pending = None
                elif not pending or after != pending.get("after"):
                    raise HTTPException(409, detail={"code": "watch_offer_conflict"})
            start = self.decode(stream, start_token)
            stop = (
                self.decode(stream, pending["next"]).t if pending else
                self.arm if stream == "bootstrap" else start.t if not start.completed else snap
            )
            ids = pending["ids"] if pending else None
            if stream == "wake":
                items, nxt, more, raw_count = await wake_list_fresh(
                    addresses, reader_identity=self.reader, expand_addresses=False,
                    connection=conn, delivery_start=start, delivery_stop=stop, delivery_keys=ids,
                )
            else:
                history = stream == "bootstrap" and seed["phase"] == "history"
                items, _, nxt, more, raw_count = await self._mail(
                    conn, addresses, start, stop, ids=ids, history=history,
                )
                if not history:
                    items = [item for item in items if self._eligible(item)]
            if stream != "bootstrap" and not (pending or raw_count or not start.completed):
                continue
            page = pending or {
                "start": start_token, "next": encode_delivery_token(nxt), "more": more, "after": after,
            }
            if stream == "bootstrap":
                if pending is None:
                    page["bootstrap"], items = self._seed(items, page, history, seed)
                if not page["more"] and not history:
                    await self._finish_seed(conn, addresses, page["bootstrap"], payload)
            if pending is None:
                page["ids"] = [item["id"] if stream == "wake" else item.id for item in items]
            pages[stream] = page
            payload["wakes" if stream == "wake" else "messages"] = items
        return pages, payload

    def _mail(self, conn, addresses, start, stop, *, ids, history=False):
        return inbox_list_page(
            addresses, reader_identity=self.reader, connection=conn,
            limit=FORWARD_WINDOW_LIMIT, count_hidden=False, expand_addresses=False,
            scoped_reader=self.scoped_reader,
            unread_only=False if history else self.filters["unread_only"],
            include_resolved=True if history else self.filters["include_resolved"],
            unhandled_only=False if history else self.filters["unhandled_only"],
            delivery_start=start, delivery_stop=stop, delivery_keys=ids,
        )

    def _eligible(self, item):
        return (
            (item.from_ or item.from_principal or "").strip().lower() not in self.own
            and (self.filters["include_fyi"] or (item.intent or "").strip().lower() != "fyi")
        )

    def _seed(self, items, page, history, seed):
        seed = deepcopy(seed)
        seed["next"] = page["next"]
        if not page["more"]:
            seed["phase"] = "done"
        if history:
            return seed, items

        grant = _timestamp(self.binding["grant"]) if self.binding["grant"] != "shared" else None
        catch_up = _timestamp(seed["catch_up_after"])
        direct = grant is not None and self.binding["seat"] != self.binding["project"]
        emitted = []
        for item in items:
            intent = (item.intent or "").strip().lower()
            at = item.created_at
            to = item.to.lower()
            if direct and to in self.own:
                deliver = bool(at and at > grant and intent != _AUTHORITY)
            else:
                deliver = bool(at and catch_up and at > catch_up)
            if deliver:
                emitted.append(item)
                continue
            if intent == _AUTHORITY:
                seed["authority_count"] += 1
                newest = seed.get("newest_authority")
                if not newest or (at and (not newest["at"] or at > _timestamp(newest["at"]))):
                    seed["newest_authority"] = {"id": item.id, "at": at.isoformat() if at else None}
            if to.startswith("machine:") or (direct and to.partition("@")[0] == self.binding["seat"]):
                continue
            counts = seed["addresses"].setdefault(to, {
                "unread_count": 0, "senders": {}, "oldest_at": None, "newest_at": None,
            })
            counts["unread_count"] += 1
            sender = item.from_ or "?"
            counts["senders"][sender] = counts["senders"].get(sender, 0) + 1
            if at:
                old, new = _timestamp(counts["oldest_at"]), _timestamp(counts["newest_at"])
                counts["oldest_at"] = min(old or at, at).isoformat()
                counts["newest_at"] = max(new or at, at).isoformat()
            seed["directive_count"] += intent in {"action", "proceed", "escalate"}
        return seed, emitted

    async def _finish_seed(self, conn, addresses, seed, payload):
        if seed["addresses"]:
            payload["bootstrap_digest"] = {
                "addresses": {
                    address: {
                        "unread_count": counts["unread_count"], "oldest_at": counts["oldest_at"],
                        "newest_at": counts["newest_at"],
                        "top_senders": sorted(counts["senders"], key=lambda sender: (
                            -counts["senders"][sender], sender,
                        ))[:3],
                    }
                    for address, counts in seed["addresses"].items()
                },
                "directive_count": seed["directive_count"],
            }
        newest = seed.get("newest_authority")
        if newest:
            items, *_ = await self._mail(
                conn, addresses, beginning_position(stream="mail", context=self.ctx),
                self.arm, ids=[newest["id"]],
            )
            if items and (items[0].intent or "").strip().lower() == _AUTHORITY:
                payload["bootstrap_directive"] = {
                    **items[0].model_dump(mode="json", by_alias=True, exclude={"body"}),
                    "count": seed["authority_count"],
                }
