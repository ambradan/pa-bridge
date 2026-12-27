from __future__ import annotations

import logging
import time
from abc import ABC, abstractmethod
from contextlib import nullcontext
from typing import Any, ClassVar

from .. import subject_lock
from ..envelope import ConnectorError, Envelope, Provenance, Status

log = logging.getLogger(__name__)


class Connector(ABC):
    """One public source. Subclasses implement `fetch` and raise ConnectorError on failure."""

    name: ClassVar[str]
    source_id: ClassVar[str]  # stable id that ends up in the envelope, e.g. "eu.vies"
    method: ClassVar[str] = "http"
    runtime: ClassVar[str] = "lambda"  # "lambda" | "worker": browser connectors don't belong in a Lambda
    logs_in_as_subject: ClassVar[bool] = False  # True: one job at a time per customer (subject_lock.py)

    @abstractmethod
    def subject(self, raw: str) -> dict[str, Any]:
        """Validate and normalise the input. Raise InvalidInput before any network call."""

    @abstractmethod
    def fetch(self, subject: dict[str, Any], prov: Provenance) -> tuple[dict[str, Any], list[str]]:
        """Return (data, warnings)."""


def run_connector(conn: Connector, raw_subject: str) -> Envelope:
    prov = Provenance(method=conn.method)
    started = time.monotonic()
    subject: dict[str, Any] = {"raw": raw_subject}
    reason: str | None = None
    details: dict[str, Any] | None = None
    try:
        subject = conn.subject(raw_subject)
        with subject_lock.hold(subject["value"]) if conn.logs_in_as_subject else nullcontext():
            data, warnings = conn.fetch(subject, prov)
        status, error = Status.OK, None
    except ConnectorError as e:
        data, warnings, status, error = None, [], e.status, str(e)
        reason, details = e.reason, e.details
    except Exception as e:  # a caller must always get an envelope, never a stack trace
        log.exception("connector %s crashed", conn.name)
        # the message can hold document content; it stays in our logs, the caller gets the type
        data, warnings, status, error = None, [], Status.INTERNAL_ERROR, f"{type(e).__name__} (details in the connector log)"
    prov.duration_ms = int((time.monotonic() - started) * 1000)
    return Envelope(
        source=conn.source_id,
        subject=subject,
        status=status,
        data=data,
        provenance=prov,
        warnings=warnings,
        error=error,
        reason=reason,
        details=details,
    )
