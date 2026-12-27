"""HTTP with the manners public systems need.

Public administration endpoints go down, answer slowly, and rate-limit. The
policy here: retry only what can succeed on retry (timeouts, 502/503/504,
connection resets), honour Retry-After, back off with jitter, and never retry a
4xx that means "your request is wrong".
"""

from __future__ import annotations

import random
import time
from dataclasses import dataclass

import httpx

from .envelope import Provenance, RateLimited, SourceUnavailable

RETRYABLE_STATUS = {502, 503, 504}
DEFAULT_UA = "pa-bridge/0.1 (portfolio demo; low volume)"


@dataclass
class RetryPolicy:
    attempts: int = 4
    base_delay: float = 0.5
    max_delay: float = 8.0
    max_retry_after: float = 30.0  # longer than this and we give up instead of sleeping inside a Lambda

    def delay(self, attempt: int) -> float:
        capped = min(self.max_delay, self.base_delay * 2 ** (attempt - 1))
        return random.uniform(0, capped)  # full jitter


def make_client(**kw) -> httpx.Client:
    headers = {"User-Agent": DEFAULT_UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.5"}
    headers.update(kw.pop("headers", {}))
    return httpx.Client(timeout=kw.pop("timeout", httpx.Timeout(15.0, connect=5.0)), headers=headers, follow_redirects=True, **kw)


def request(
    client: httpx.Client,
    method: str,
    url: str,
    *,
    prov: Provenance,
    policy: RetryPolicy | None = None,
    sleep=time.sleep,
    **kw,
) -> httpx.Response:
    policy = policy or RetryPolicy()
    last_err: str = ""
    for attempt in range(1, policy.attempts + 1):
        prov.requests_sent += 1
        try:
            resp = client.request(method, url, **kw)
        except (httpx.TimeoutException, httpx.TransportError) as e:
            last_err = f"{type(e).__name__}: {e}"
        else:
            if resp.status_code == 429:
                wait = _retry_after(resp)
                if wait is None or wait > policy.max_retry_after or attempt == policy.attempts:
                    raise RateLimited(f"429 from {url} (Retry-After={resp.headers.get('Retry-After')})", retry_after=wait)
                sleep(wait)
                continue
            if resp.status_code in RETRYABLE_STATUS:
                last_err = f"HTTP {resp.status_code}"
            else:
                return resp
        if attempt < policy.attempts:
            sleep(policy.delay(attempt))
    raise SourceUnavailable(f"{url} unavailable after {policy.attempts} attempts: {last_err}")


def _retry_after(resp: httpx.Response) -> float | None:
    v = resp.headers.get("Retry-After")
    if v is None:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        return None
