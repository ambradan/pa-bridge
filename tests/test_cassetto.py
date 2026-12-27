"""Both cassetto connectors against the demo portal, including when it misbehaves."""

import pytest

from pa_bridge.connectors import cassetto_http, run_connector
from pa_bridge.connectors.cassetto_browser import CassettoBrowserConnector
from pa_bridge.connectors.cassetto_http import CassettoHttpConnector
from pa_bridge.envelope import Status
from pa_bridge.lambda_handler import handler

from .conftest import browser_available

CF = "RSSMRA85T10A562S"
needs_browser = pytest.mark.skipif(not browser_available(), reason="no Playwright browser available")


def test_http_reads_all_pages(portal):
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.OK, env.error
    assert env.data["count"] == 6  # 5 tax years + 1 integrativa
    assert list(env.data["per_anno_imposta"]) == ["2025", "2024", "2023", "2022", "2021"]
    assert portal.counters["bad_sig"] == 0


@needs_browser
def test_browser_and_http_return_identical_data(portal):
    http_env = run_connector(CassettoHttpConnector(), CF)
    browser_env = run_connector(CassettoBrowserConnector(), CF)
    assert http_env.status is Status.OK and browser_env.status is Status.OK, (http_env.error, browser_env.error)
    assert http_env.data == browser_env.data  # incl. parsing "45.123,40" from the Italian-locale DOM


def test_http_survives_flaky_portal(portal):
    portal.chaos = 0.35
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.OK, env.error
    assert portal.counters["injected_503"] > 0  # calibration: the chaos really fired
    assert env.data["count"] == 6


def test_http_reports_unavailable_when_portal_is_down(portal):
    portal.chaos = 1.0
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.SOURCE_UNAVAILABLE and env.data is None


def test_lost_pages_are_drift_not_a_shorter_history(portal):
    # A bank would read 2 declarations as "this person filed twice". It must be an error.
    portal.truncate = True
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.SCHEMA_DRIFT and "announced 6" in env.error


def test_unknown_codice_fiscale_sends_no_spid_request(portal):
    from pa_bridge.validators import cf_check_char

    stranger = "BNCGPP80A01H501" + cf_check_char("BNCGPP80A01H501")  # valid, but no cassetto here
    env = run_connector(CassettoHttpConnector(), stranger)
    assert env.status is Status.AUTH_FAILED and env.reason == "unknown_user"
    assert portal.counters["spid_requests"] == 0
    run_connector(CassettoHttpConnector(), CF)
    assert portal.counters["spid_requests"] == 1  # calibration: a known one does send one


def test_signature_scheme_change_is_auth_failed_not_empty_data(portal, monkeypatch):
    monkeypatch.setattr(cassetto_http, "sign", lambda k, p, t: "0" * 16)
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.AUTH_FAILED and portal.counters["bad_sig"] == 1


def test_field_rename_is_drift_on_http(portal):
    portal.variant = "v3"
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.SCHEMA_DRIFT and "reddito_complessivo" in env.error


@needs_browser
def test_field_rename_is_drift_on_browser(portal):
    portal.variant = "v3"
    env = run_connector(CassettoBrowserConnector(), CF)
    assert env.status is Status.SCHEMA_DRIFT


def test_session_secrets_never_in_envelope(portal):
    env = run_connector(CassettoHttpConnector(), CF)
    out = env.to_json()
    assert env.status is Status.OK
    sid = next(iter(portal.sessions))  # calibration: there is a live session whose id we could leak
    key = portal.sessions[sid]["key"]
    tokens = list(portal.tokens)
    assert sid not in out and key not in out and not any(t in out for t in tokens)


def test_unexpected_crash_still_returns_an_envelope(portal, monkeypatch):
    from pa_bridge.connectors import cassetto_common

    def boom(*a, **k):
        raise KeyError("surprise")

    monkeypatch.setattr(cassetto_common, "normalize_rows", boom)
    out = handler({"connector": "cassetto-http", "subject": CF})
    assert out["status"] == "internal_error" and "KeyError" in out["error"]
    assert "surprise" not in out["error"]  # the exception text can hold document data: logged, not returned


def test_lambda_refuses_browser_connector():
    out = handler({"connector": "cassetto-browser", "subject": CF})
    assert out["status"] == "invalid_input" and "browser worker" in out["error"]


def test_lambda_unknown_connector():
    assert handler({"connector": "nope"})["status"] == "invalid_input"


def test_lambda_runs_http_connector(portal):
    out = handler({"connector": "cassetto-http", "subject": CF})
    assert out["status"] == "ok" and out["data"]["count"] == 6


# ---- domain traps -------------------------------------------------------

def test_model_year_is_not_tax_year(portal):
    # 730/2026 is filed in 2026 for 2025 income. Reading `anno` as the income year is off by one.
    env = run_connector(CassettoHttpConnector(), CF)
    for d in env.data["dichiarazioni"]:
        assert d["anno_imposta"] == d["anno_modello"] - 1 and str(d["anno_modello"]) in d["modello"]
        assert "anno" not in d  # no bare, ambiguous `anno` leaves this module


def test_model_label_disagreeing_with_year_is_drift():
    from pa_bridge.connectors.cassetto_common import normalize_rows
    from pa_bridge.envelope import SchemaDrift

    row = {"anno": 2025, "modello": "730/2026", "tipo": "ordinaria", "reddito_complessivo": 1.0,
           "imposta_netta": 1.0, "data_presentazione": "2026-06-01", "protocollo": "x"}
    with pytest.raises(SchemaDrift):
        normalize_rows([row], 1)


def test_integrativa_replaces_ordinaria_and_is_not_double_counted(portal):
    env = run_connector(CassettoHttpConnector(), CF)
    rows_2023 = [d for d in env.data["dichiarazioni"] if d["anno_imposta"] == 2023]
    assert sorted(d["tipo"] for d in rows_2023) == ["integrativa", "ordinaria"]
    eff = env.data["per_anno_imposta"]["2023"]
    integrativa = next(d for d in rows_2023 if d["tipo"] == "integrativa")
    ordinaria = next(d for d in rows_2023 if d["tipo"] == "ordinaria")
    assert eff["protocollo"] == integrativa["protocollo"] and integrativa["effective"]
    assert ordinaria["superseded_by"] == integrativa["protocollo"] and not ordinaria["effective"]
    naive = sum(d["reddito_complessivo"] for d in env.data["dichiarazioni"])
    right = sum(v["reddito_complessivo"] for v in env.data["per_anno_imposta"].values())
    assert naive > right  # the naive sum counts 2023 twice


def test_missing_tax_is_null_not_zero(portal):
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.data["per_anno_imposta"]["2022"]["imposta_netta"] is None
    assert any("null, not 0" in w for w in env.warnings)


@pytest.mark.parametrize("raw,expected", [("\u2014", None), (None, None), ("0,00", 0.0), ("45.123,40", 45123.4), (12.5, 12.5)])
def test_money(raw, expected):
    from pa_bridge.connectors.cassetto_common import _money

    assert _money(raw) == expected


@pytest.mark.parametrize("conn", [CassettoHttpConnector, pytest.param(CassettoBrowserConnector, marks=needs_browser)])
def test_maintenance_page_with_200_is_unavailable_not_drift(portal, conn):
    portal.maintenance = True
    env = run_connector(conn(), CF)
    assert env.status is Status.SOURCE_UNAVAILABLE and env.reason == "maintenance"
    assert env.provenance.requests_sent <= 3  # no pointless retries against a planned outage


@pytest.mark.parametrize("conn", [CassettoHttpConnector, pytest.param(CassettoBrowserConnector, marks=needs_browser)])
def test_token_expiring_mid_pagination_is_refreshed(portal, conn):
    portal.token_ttl, portal.slow_ms = 0.15, 100
    env = run_connector(conn(), CF)
    assert env.status is Status.OK, env.error
    assert portal.counters["tokens"] >= 2  # calibration: it really expired


def test_kicked_out_once_logs_in_again_and_resumes(portal):
    portal.kick_after_page = 1
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.OK and env.data["count"] == 6
    assert portal.counters["kicks"] == 1 and portal.counters["logins"] == 2
    assert portal.counters["spid_requests"] == 2  # logging in again means a second request on the customer's phone
    assert any("another login" in w for w in env.warnings)


def test_kicked_out_repeatedly_stops_with_a_clear_reason(portal):
    portal.kick_after_page, portal.kick_repeats = 1, 10
    env = run_connector(CassettoHttpConnector(), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "session_taken_over"
    assert portal.counters["logins"] == 2  # one retry, not a login loop that locks the customer out


@needs_browser
def test_browser_kicked_out_is_session_taken_over(portal):
    portal.kick_after_page = 1
    env = run_connector(CassettoBrowserConnector(), CF)
    assert env.status is Status.AUTH_FAILED and env.reason == "session_taken_over"
