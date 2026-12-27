"""The SPID step: the customer's phone decides, and we never ask twice on our own."""

import pytest

from pa_bridge.connectors import run_connector
from pa_bridge.connectors.cassetto_browser import CassettoBrowserConnector
from pa_bridge.connectors.cassetto_http import CassettoHttpConnector
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector
from pa_bridge.envelope import Status

from .conftest import browser_available

CF = "RSSMRA85T10A562S"
needs_browser = pytest.mark.skipif(not browser_available(), reason="no Playwright browser available")


def fast(cls=CassettoHttpConnector, **kw):
    return cls(poll_s=0.05, consent_timeout_s=kw.pop("timeout", 0.5), **kw)


@pytest.mark.parametrize("cls", [CassettoHttpConnector, DocumentiHttpConnector])
def test_approved_request_reads_data_with_one_notification(portal, cls):
    env = run_connector(fast(cls), CF)
    assert env.status is Status.OK, env.error
    assert portal.counters["spid_requests"] == 1 and portal.counters["logins"] == 1


def test_customer_refuses(portal):
    portal.customer = "deny"
    env = run_connector(fast(), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "consent_denied"
    assert env.details["retry"].startswith("only on a new request from the customer")
    assert portal.counters["spid_requests"] == 1 and portal.counters["logins"] == 0


def test_customer_never_answers_is_timeout_not_portal_down(portal):
    portal.customer = "ignore"
    env = run_connector(fast(timeout=0.4), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "consent_timeout"
    assert portal.counters["spid_requests"] == 1  # waiting is polling the status, not sending again


def test_request_expired_on_the_idp(portal):
    portal.customer, portal.request_ttl_s = "ignore", 0.1
    env = run_connector(fast(timeout=2), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "consent_expired"


def test_spid_level_1_is_refused_with_its_own_reason(portal):
    portal.spid_level = 1
    env = run_connector(fast(), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "spid_level_insufficient"
    assert portal.counters["logins"] == 0


def test_login_post_is_sent_once_even_when_it_fails(portal, monkeypatch):
    from pa_bridge import http as pb_http

    sent = []
    real = pb_http.httpx.Client.request

    def flaky(self, method, url, **kw):
        if method == "POST" and str(url).endswith("/login"):
            sent.append(url)
            return pb_http.httpx.Response(503, request=pb_http.httpx.Request(method, url))
        return real(self, method, url, **kw)

    monkeypatch.setattr(pb_http.httpx.Client, "request", flaky)
    env = run_connector(fast(), CF)
    assert env.status is Status.SOURCE_UNAVAILABLE
    assert len(sent) == 1  # the generic retry policy (4 attempts) did not apply to this POST


@needs_browser
@pytest.mark.parametrize("customer,level,reason", [
    ("deny", 2, "consent_denied"),
    ("ignore", 2, "consent_timeout"),
    ("approve", 1, "spid_level_insufficient"),
])
def test_browser_reports_the_same_spid_reasons(portal, customer, level, reason):
    portal.customer, portal.spid_level = customer, level
    env = run_connector(CassettoBrowserConnector(consent_timeout_s=1.5), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == reason, env.error
    assert portal.counters["spid_requests"] == 1
