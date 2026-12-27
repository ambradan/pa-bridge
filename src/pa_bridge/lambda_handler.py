"""AWS Lambda entry point for the HTTP connectors.

Event:  {"connector": "vies", "subject": "00488410010"}
Return: the envelope as a dict.

Browser connectors are refused here on purpose: a headless Chromium in Lambda
works but is slow to start and memory-hungry, and those jobs belong on the EKS
worker pool (deploy/k8s/worker.yaml). The refusal is an envelope, not an
exception, so the caller can re-route without parsing a stack trace.
"""

from __future__ import annotations

from typing import Any

from .connectors import REGISTRY, run_connector
from .envelope import Envelope, Provenance, Status


def handler(event: dict[str, Any], context: Any = None) -> dict[str, Any]:
    name = (event or {}).get("connector")
    subject = (event or {}).get("subject", "")
    cls = REGISTRY.get(name or "")
    if cls is None:
        return _refuse(name, subject, f"unknown connector {name!r}; known: {sorted(REGISTRY)}")
    if cls.runtime != "lambda":
        return _refuse(cls.source_id, subject, f"{name} needs a browser; send it to the browser worker (deploy/k8s/worker.yaml)")
    return run_connector(cls(), str(subject)).to_dict()


def _refuse(source: Any, subject: Any, message: str) -> dict[str, Any]:
    return Envelope(
        source=str(source),
        subject={"raw": subject},
        status=Status.INVALID_INPUT,
        data=None,
        provenance=Provenance(method="none"),
        error=message,
    ).to_dict()
