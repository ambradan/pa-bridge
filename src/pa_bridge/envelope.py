"""The one shape every connector returns.

A bank plugs this JSON into a credit decision, so the envelope carries enough
provenance to answer "where did this number come from, and when" without
re-running the scrape: source URL, timing, attempts, and a hash of the raw
payload that was parsed.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any


class Status(StrEnum):
    OK = "ok"
    NOT_FOUND = "not_found"  # the source answered and has no record
    INVALID_INPUT = "invalid_input"  # rejected locally, no request sent
    SOURCE_UNAVAILABLE = "source_unavailable"  # 5xx/timeouts after retries
    RATE_LIMITED = "rate_limited"  # the source told us to back off
    AUTH_FAILED = "auth_failed"
    SCHEMA_DRIFT = "schema_drift"  # the source answered in a shape we no longer understand
    AMBIGUOUS = "ambiguous"  # several plausible records; the caller must choose, we won't guess
    INTERNAL_ERROR = "internal_error"  # a bug on our side; the envelope still goes out


class ConnectorError(Exception):
    """Raised inside a connector; turned into an envelope by `run_connector`."""

    status: Status = Status.SOURCE_UNAVAILABLE

    def __init__(self, message: str, *, status: Status | None = None, reason: str | None = None, details: dict | None = None):
        super().__init__(message)
        if status is not None:
            self.status = status
        self.reason = reason  # machine-readable sub-status, e.g. "outside_ade_coverage"
        self.details = details


class InvalidInput(ConnectorError):
    status = Status.INVALID_INPUT


class NotFound(ConnectorError):
    status = Status.NOT_FOUND


class Ambiguous(ConnectorError):
    status = Status.AMBIGUOUS


class SourceUnavailable(ConnectorError):
    status = Status.SOURCE_UNAVAILABLE


class RateLimited(ConnectorError):
    status = Status.RATE_LIMITED

    def __init__(self, message: str, *, retry_after: float | None = None, **kw):
        if retry_after is not None:  # the caller schedules the retry, so it needs the number
            kw["details"] = {**(kw.get("details") or {}), "retry_after_s": retry_after}
        super().__init__(message, **kw)
        self.retry_after = retry_after


class AuthFailed(ConnectorError):
    status = Status.AUTH_FAILED


class SchemaDrift(ConnectorError):
    status = Status.SCHEMA_DRIFT


@dataclass
class Provenance:
    url: str | None = None
    method: str = "http"  # "http" | "browser"
    fetched_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat(timespec="seconds"))
    duration_ms: int | None = None
    requests_sent: int = 0  # every HTTP request, retries included
    raw_sha256: str | None = None

    def record_raw(self, raw: bytes | str) -> None:
        if isinstance(raw, str):
            raw = raw.encode()
        self.raw_sha256 = hashlib.sha256(raw).hexdigest()


@dataclass
class Envelope:
    source: str
    subject: dict[str, Any]
    status: Status
    data: dict[str, Any] | None
    provenance: Provenance
    warnings: list[str] = field(default_factory=list)
    error: str | None = None
    reason: str | None = None
    details: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    def to_json(self, **kw: Any) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, **kw)
