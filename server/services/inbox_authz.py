"""Authorization decisions and report-mode telemetry for inbox and seats."""

import logging
from collections import Counter, deque
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from threading import Lock

from fastapi import HTTPException

from server.config import settings

logger = logging.getLogger(__name__)
REPORT_LIMIT = 200
_counts: Counter[tuple[str, str]] = Counter()
_recent: deque[dict] = deque(maxlen=REPORT_LIMIT)
_report_lock = Lock()


@dataclass
class Decision:
    endpoint: str
    principal: dict | None
    mode: str
    reported: bool = False

    @property
    def checking(self) -> bool:
        return self.mode != "off"

    @property
    def name(self) -> str | None:
        return (self.principal or {}).get("name")

    @property
    def admin(self) -> bool:
        return bool((self.principal or {}).get("is_admin"))

    def refuse(self, reason: str, target_id: str | None = None, *, partial=False) -> bool:
        """Return whether to apply the restriction, raising for a full refusal."""
        if self.mode == "off":
            return False
        if self.mode == "enforce":
            if not partial:
                raise HTTPException(403, detail={"code": reason})
            return True
        if not self.reported:
            self.reported = True
            record = ReportRecord(
                at=datetime.now(timezone.utc).isoformat(),
                principal=self.name,
                endpoint=self.endpoint,
                reason=reason,
                target_id=target_id,
            )
            with _report_lock:
                _recent.append(asdict(record))
                _counts[(self.endpoint, reason)] += 1
            logger.warning("inbox_authz_would_refuse %s", record)
        return False


@dataclass(frozen=True)
class ReportRecord:
    at: str
    principal: str | None
    endpoint: str
    reason: str
    target_id: str | None


def decision(endpoint: str, principal: dict | None) -> Decision:
    return Decision(endpoint, principal, settings.inbox_authz_mode)


def report_snapshot() -> dict:
    with _report_lock:
        return {
            "counts": [
                {"endpoint": endpoint, "reason": reason, "count": count}
                for (endpoint, reason), count in sorted(_counts.items())
            ],
            "recent": list(reversed(_recent)),
            "recent_limit": REPORT_LIMIT,
        }
