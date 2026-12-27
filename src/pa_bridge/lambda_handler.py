"""AWS Lambda entry point for the HTTP connectors.

Event:  {"connector": "vies", "subject": "00488410010"}
Return: the envelope as a dict.

Browser connectors are refused here on purpose: a headless Chromium in Lambda
works but is slow to start and memory-hungry, and those jobs belong on the EKS
worker pool (deploy/k8s/worker.yaml). The refusal is an envelope, not an
exception, so the caller can re-route without parsing a stack trace.
"""

from __future__ import annotations

import logging
from typing import Any

from .connectors import REGISTRY, run_connector
from .envelope import Envelope, Provenance, Status

# httpx logs every URL at INFO: partite IVA, coordinates, the SPID callback code. Not for CloudWatch.
logging.getLogger("httpx").setLevel(logging.WARNING)

# Time kept after the customer's answer for the token and the downloads. The wait for consent
# must end inside the Lambda's own timeout: a Lambda killed mid-wait returns no envelope, and
# whatever re-runs the job sends the customer a second SPID notification.
AFTER_CONSENT_S = 30.0


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    name = (event or {}).get("connector")
    subject = (event or {}).get("subject", "")
    cls = REGISTRY.get(name or "")
    if cls is None:
        return _refuse(name, subject, f"unknown connector {name!r}; known: {sorted(REGISTRY)}")
    if cls.runtime != "lambda":
        return _refuse(cls.source_id, subject, f"{name} needs a browser; send it to the browser worker (deploy/k8s/worker.yaml)")
    conn = cls()
    if context is not None and hasattr(conn, "consent_timeout_s"):
        left_s = context.get_remaining_time_in_millis() / 1000 - AFTER_CONSENT_S
        if left_s < 10:
            return _refuse(cls.source_id, subject, f"Lambda timeout too short to wait for SPID consent ({left_s + AFTER_CONSENT_S:.0f}s left)")
        conn.consent_timeout_s = min(conn.consent_timeout_s, left_s)
    return run_connector(conn, str(subject)).to_dict()


def _refuse(source: Any, subject: Any, message: str) -> dict[str, Any]:
    return Envelope(
        source=str(source),
        subject={"raw": subject},
        status=Status.INVALID_INPUT,
        data=None,
        provenance=Provenance(method="none"),
        error=message,
    ).to_dict()
