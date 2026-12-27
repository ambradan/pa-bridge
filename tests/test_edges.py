"""Edges found in an outside review: each one made the code break a promise the README makes."""

import re
import threading
from pathlib import Path

import httpx
import pytest

from pa_bridge import lambda_handler, pdf_docs
from pa_bridge.connectors import catasto, run_connector
from pa_bridge.connectors.cassetto_http import CassettoHttpConnector
from pa_bridge.demo_portal import pdfs, server
from pa_bridge.envelope import RateLimited, Status
from pa_bridge.http import RetryPolicy

ROOT = Path(__file__).resolve().parents[1]
CF = "RSSMRA85T10A562S"


# ---- SPID: one notification, even when things go wrong around it -------------

class _Context:
    def __init__(self, ms: int):
        self.ms = ms

    def get_remaining_time_in_millis(self) -> int:
        return self.ms


def test_lambda_shortens_the_spid_wait_to_the_time_it_has(monkeypatch):
    seen = {}

    def capture(conn, subject):
        seen["wait"] = conn.consent_timeout_s
        return _ok()

    monkeypatch.setattr(lambda_handler, "run_connector", capture)
    lambda_handler.handler({"connector": "documenti-http", "subject": CF}, _Context(60_000))
    assert seen["wait"] == pytest.approx(30.0)  # 60 s left, 30 kept for the downloads


def test_lambda_too_short_to_wait_refuses_before_any_request(monkeypatch):
    monkeypatch.setattr(lambda_handler, "run_connector", lambda *a: pytest.fail("no run expected"))
    out = lambda_handler.handler({"connector": "cassetto-http", "subject": CF}, _Context(35_000))
    assert out["status"] == "invalid_input" and "too short" in out["error"]


def test_template_timeout_outlasts_the_spid_wait():
    timeout = int(re.search(r"^\s*Timeout:\s*(\d+)", (ROOT / "deploy/template.yaml").read_text(), re.M).group(1))
    assert timeout > CassettoHttpConnector().consent_timeout_s


def _ok():
    class _E:
        def to_dict(self):
            return {"status": "ok"}
    return _E()


@pytest.fixture
def flaky_portal(monkeypatch):
    """A demo portal whose handler a test can bend: `bend(method, path) -> (code, body) | None`."""
    rules = []
    orig = server.make_handler

    def make_handler(state):
        base = orig(state)

        class Bent(base):
            def _bent(self, method):
                for rule in rules:
                    hit = rule(method, self.path)
                    if hit:
                        self.send(*hit)
                        return True
                return False

            def do_GET(self):
                if not self._bent("GET"):
                    super().do_GET()

            def do_POST(self):
                if not self._bent("POST"):
                    super().do_POST()
        return Bent

    monkeypatch.setattr(server, "make_handler", make_handler)
    state = server.PortalState(seed=7)
    state.approve_after_s = 0
    srv = server.serve(port=0, state=state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host, port = srv.server_address[:2]
    monkeypatch.setenv("PF_BASE_URL", f"http://{host}:{port}")
    yield state, rules
    srv.shutdown()
    srv.server_close()


def test_error_after_approval_does_not_replay_the_one_time_code(flaky_portal):
    state, rules = flaky_portal
    hits = []

    def once_503_on_landing(method, path):
        if path == "/cassetto" and not hits:
            hits.append(path)
            return 503, "busy"
        return None

    rules.append(once_503_on_landing)
    env = run_connector(CassettoHttpConnector(poll_s=0.05, policy=RetryPolicy(base_delay=0.01)), CF)
    assert hits, "the 503 never fired"
    assert env.status is Status.OK, (env.reason, env.error)
    assert state.counters["spid_requests"] == 1


def test_session_lost_during_login_is_an_envelope_not_a_crash(flaky_portal):
    state, rules = flaky_portal
    rules.append(lambda method, path: (401, '{"error": "no_session"}', "application/json")
                 if method == "POST" and path.endswith("/session/token") else None)
    env = run_connector(CassettoHttpConnector(poll_s=0.05), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "session_taken_over", (env.status, env.error)


# ---- catasto: an error is never an empty map ---------------------------------

@pytest.mark.parametrize("code,body,status", [
    (500, "Internal Server Error", Status.SOURCE_UNAVAILABLE),
    (403, "Forbidden", Status.SOURCE_UNAVAILABLE),
    (200, "<html><body>Servizio in manutenzione</body></html>", Status.SCHEMA_DRIFT),
])
def test_catasto_error_is_not_not_found(code, body, status):
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(code, text=body)))
    env = run_connector(catasto.CatastoConnector(client), "45.4384,12.3359")
    assert env.status is status, (env.status, env.reason, env.error)


def test_catasto_empty_reply_is_still_not_found(fixture_text):
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=fixture_text("catasto_empty.html"))))
    env = run_connector(catasto.CatastoConnector(client), "43.0,10.0")
    assert env.status is Status.NOT_FOUND and env.reason == "outside_ade_coverage"


# ---- documents: no one else's data, no silent zero ---------------------------

def test_someone_elses_cu_does_not_name_them():
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs._cu(pdfs.CU_ALFA), pdfs.MARCO)
    assert e.value.reason == "other_person" and pdfs.LUCIA not in str(e.value)


def test_someone_elses_730_does_not_name_them():
    joint = dict((d[0], d[4]) for d in pdfs._DOCS)["730-2025"]()
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(joint, CF)
    msg = str(e.value)
    assert e.value.reason == "other_person" and pdfs.LUCIA not in msg and pdfs.MARCO not in msg


def test_pension_only_cu_is_not_a_silent_zero():
    d = pdfs.CU_ALFA | {"indeterminato": None, "pensione": 21000.0, "giorni": None, "data_cessazione": None}
    parsed = pdf_docs.parse(pdfs._cu(d), pdfs.LUCIA)
    assert parsed["pensione"] == 21000.0
    _, warnings = pdf_docs.summarize([parsed | {"id": "cu-pens", "anno": 2025}])
    assert any("pensione 21000.00" in w and "points 1 and 2 only" in w for w in warnings), warnings


# ---- the caller gets what it needs to act ------------------------------------

def test_retry_after_reaches_the_envelope():
    client = httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(429, headers={"Retry-After": "120"})))
    env = run_connector(catasto.CatastoConnector(client), "45.4384,12.3359")
    assert env.status is Status.RATE_LIMITED and env.details == {"retry_after_s": 120.0}


def test_rate_limited_keeps_other_details():
    e = RateLimited("busy", retry_after=30, details={"x": 1})
    assert e.details == {"x": 1, "retry_after_s": 30}
