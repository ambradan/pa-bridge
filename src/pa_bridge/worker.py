"""Browser worker for EKS: a tiny HTTP service that runs one connector job at a time.

    POST /run      {"connector": "cassetto-browser", "subject": "..."}  -> envelope
    GET  /healthz  liveness: the process answers
    GET  /readyz   readiness: a browser can actually start (checked once, cached)

One job per pod at a time (a lock, not a queue): Chromium is memory-hungry and
two in one small pod make both slow. Scale with replicas / HPA instead.
A busy pod answers 429 so the caller (or the Service) tries another one.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .connectors import REGISTRY, run_connector

log = logging.getLogger("pa_bridge.worker")
_busy = threading.Lock()
_ready: bool | None = None


def _browser_ready() -> bool:
    global _ready
    if _ready is None:
        try:
            from playwright.sync_api import sync_playwright

            with sync_playwright() as p:
                p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None).close()
            _ready = True
        except Exception:
            log.exception("browser not available")
            _ready = False
    return _ready


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        log.info("%s %s", self.address_string(), fmt % args)

    def _json(self, code: int, obj) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/healthz":
            return self._json(200, {"ok": True})
        if self.path == "/readyz":
            ok = _browser_ready()
            return self._json(200 if ok else 503, {"ready": ok})
        self._json(404, {"error": "not found"})

    def do_POST(self):
        if self.path != "/run":
            return self._json(404, {"error": "not found"})
        try:
            job = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            cls = REGISTRY[job["connector"]]
        except (ValueError, KeyError) as e:
            return self._json(400, {"error": f"bad job: {e}"})
        if not _busy.acquire(blocking=False):
            return self._json(429, {"error": "busy"})
        try:
            env = run_connector(cls(), str(job.get("subject", "")))
        finally:
            _busy.release()
        self._json(200, env.to_dict())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    port = int(os.environ.get("PORT", 8080))
    log.info("worker listening on :%d", port)
    ThreadingHTTPServer(("0.0.0.0", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
