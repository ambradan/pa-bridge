"""Record real HTTP exchanges once, replay them forever.

Public services are shared and rate-limited (the cadastral WMS started refusing
this project's requests after a burst of ~50). So tests and the casebook never
hit them: a single, slow, recorded pass does, and everything else replays.

    with recording("tests/fixtures/catasto_cassette.json", delay_s=2) as client: ...
    with replaying("tests/fixtures/catasto_cassette.json") as client: ...

Replay is strict: a request that wasn't recorded fails loudly instead of
silently going to the network.
"""

from __future__ import annotations

import json
import time
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode

import httpx


def _key(req: httpx.Request) -> str:
    q = urlencode(sorted(parse_qsl(req.url.query.decode() if isinstance(req.url.query, bytes) else req.url.query)))
    return f"{req.method} {req.url.scheme}://{req.url.host}{req.url.path}?{q}"


class _Recorder(httpx.BaseTransport):
    def __init__(self, path: Path, delay_s: float):
        self.path, self.delay_s = path, delay_s
        self.inner = httpx.HTTPTransport()
        self.tape: dict = json.loads(path.read_text()) if path.exists() else {}

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        k = _key(request)
        if k in self.tape:  # recorded already: don't ask the service twice
            e = self.tape[k]
            return httpx.Response(e["status"], headers=e["headers"], content=e["body"].encode("latin-1"), request=request)
        time.sleep(self.delay_s)
        resp = self.inner.handle_request(request)
        body = resp.read()
        self.tape[k] = {
            "status": resp.status_code,
            "headers": {k2: v for k2, v in resp.headers.items() if k2.lower() in ("content-type", "retry-after")},
            "body": body.decode("latin-1"),
            "recorded_at": datetime.now(UTC).isoformat(timespec="seconds"),
        }
        self.path.write_text(json.dumps(self.tape, indent=1, ensure_ascii=False, sort_keys=True))
        return httpx.Response(resp.status_code, headers=resp.headers, content=body, request=request)


class _Replayer(httpx.BaseTransport):
    def __init__(self, path: Path):
        self.tape = json.loads(path.read_text())

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        k = _key(request)
        if k not in self.tape:
            raise AssertionError(f"request not in cassette: {k}")
        e = self.tape[k]
        return httpx.Response(e["status"], headers=e["headers"], content=e["body"].encode("latin-1"), request=request)


@contextmanager
def recording(path: str | Path, delay_s: float = 2.0):
    with httpx.Client(transport=_Recorder(Path(path), delay_s), timeout=20) as c:
        yield c


@contextmanager
def replaying(path: str | Path):
    with httpx.Client(transport=_Replayer(Path(path))) as c:
        yield c
