import httpx
import pytest

from pa_bridge.envelope import Provenance, RateLimited, SourceUnavailable
from pa_bridge.http import RetryPolicy, request


def scripted(*responses):
    it = iter(responses)

    def handler(req):
        r = next(it)
        if isinstance(r, Exception):
            raise r
        return r

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_retries_5xx_then_succeeds():
    sleeps, prov = [], Provenance()
    c = scripted(httpx.Response(503), httpx.Response(502), httpx.Response(200, text="ok"))
    r = request(c, "GET", "https://x/", prov=prov, sleep=sleeps.append)
    assert r.text == "ok" and prov.requests_sent == 3 and len(sleeps) == 2


def test_retries_timeouts():
    prov = Provenance()
    c = scripted(httpx.ReadTimeout("slow"), httpx.Response(200))
    assert request(c, "GET", "https://x/", prov=prov, sleep=lambda s: None).status_code == 200


def test_4xx_is_not_retried():
    prov = Provenance()
    c = scripted(httpx.Response(404))
    assert request(c, "GET", "https://x/", prov=prov, sleep=lambda s: None).status_code == 404
    assert prov.requests_sent == 1


def test_gives_up_with_source_unavailable():
    prov = Provenance()
    c = scripted(*[httpx.Response(503)] * 4)
    with pytest.raises(SourceUnavailable):
        request(c, "GET", "https://x/", prov=prov, sleep=lambda s: None)
    assert prov.requests_sent == 4


def test_honours_retry_after():
    sleeps, prov = [], Provenance()
    c = scripted(httpx.Response(429, headers={"Retry-After": "2"}), httpx.Response(200))
    request(c, "GET", "https://x/", prov=prov, sleep=sleeps.append)
    assert sleeps == [2.0]


def test_long_retry_after_fails_fast_instead_of_sleeping():
    sleeps = []
    c = scripted(httpx.Response(429, headers={"Retry-After": "600"}))
    with pytest.raises(RateLimited) as ei:
        request(c, "GET", "https://x/", prov=Provenance(), sleep=sleeps.append)
    assert sleeps == [] and ei.value.retry_after == 600


def test_backoff_is_bounded():
    p = RetryPolicy(base_delay=0.5, max_delay=8)
    assert all(0 <= p.delay(a) <= 8 for a in range(1, 20))
