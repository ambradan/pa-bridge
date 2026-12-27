"""One job at a time per customer: the second one is refused before it sends anything."""

import json
import os
import subprocess
import sys
import threading

from pa_bridge import subject_lock
from pa_bridge.connectors import run_connector
from pa_bridge.connectors.cassetto_http import CassettoHttpConnector
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector
from pa_bridge.connectors.vies import ViesConnector
from pa_bridge.demo_portal import pdfs
from pa_bridge.envelope import Status

CF = "RSSMRA85T10A562S"


def run_together(*jobs):
    out = [None] * len(jobs)
    start = threading.Barrier(len(jobs))

    def go(i, conn, subject):
        start.wait()
        out[i] = run_connector(conn, subject)

    threads = [threading.Thread(target=go, args=(i, c, s)) for i, (c, s) in enumerate(jobs)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return out


def test_same_customer_twice_at_once_second_is_refused_and_sends_nothing(portal):
    portal.approve_after_s = 0.5  # the first job is still waiting for the customer when the second arrives
    a, b = run_together((CassettoHttpConnector(poll_s=0.05), CF), (DocumentiHttpConnector(poll_s=0.05), CF))
    statuses = sorted([(a.status, a.reason), (b.status, b.reason)])
    assert statuses == sorted([(Status.OK, None), (Status.RATE_LIMITED, "subject_busy")])
    busy = a if a.status is Status.RATE_LIMITED else b
    assert busy.provenance.requests_sent == 0 and busy.details == {"retry_after_s": 30.0}
    assert portal.counters["spid_requests"] == 1  # calibration below: without the lock it is 2


def test_without_the_lock_the_customer_gets_two_requests(portal, monkeypatch):
    portal.approve_after_s = 0.5
    monkeypatch.setattr(CassettoHttpConnector, "logs_in_as_subject", False)
    run_together((CassettoHttpConnector(poll_s=0.05), CF), (CassettoHttpConnector(poll_s=0.05), CF))
    assert portal.counters["spid_requests"] == 2


def test_different_customers_run_in_parallel(portal):
    portal.approve_after_s = 0.3
    a, b = run_together((CassettoHttpConnector(poll_s=0.05), CF), (DocumentiHttpConnector(poll_s=0.05), pdfs.LUCIA))
    assert a.status is Status.OK and b.status is Status.OK


def test_the_lock_is_released_after_a_failure(portal):
    portal.customer = "deny"
    assert run_connector(CassettoHttpConnector(poll_s=0.05), CF).reason == "consent_denied"
    portal.customer = "approve"
    assert run_connector(CassettoHttpConnector(poll_s=0.05), CF).status is Status.OK


def test_public_sources_are_not_locked():
    assert not ViesConnector.logs_in_as_subject
    locks = subject_lock.MemoryLocks()
    with subject_lock.hold(CF, locks):
        assert not locks.acquire(subject_lock.key(CF))
    assert locks.acquire(subject_lock.key(CF))


def test_lock_names_do_not_contain_the_codice_fiscale(tmp_path):
    locks = subject_lock.FileLocks(tmp_path)
    with subject_lock.hold(CF, locks):
        names = [p.name for p in tmp_path.iterdir()]
    assert len(names) == 1 and CF not in names[0] and CF.lower() not in names[0]
    assert subject_lock.message_group_id(CF) == subject_lock.key(CF) and CF not in subject_lock.message_group_id(CF)


def test_two_processes_from_the_command_line(portal, tmp_path):
    """The operator path: two `python -m pa_bridge` for the same customer, sharing a lock directory."""
    portal.approve_after_s = 2.0
    env = dict(os.environ, PA_BRIDGE_LOCK_DIR=str(tmp_path))
    cmd = [sys.executable, "-m", "pa_bridge", "cassetto-http", CF]
    first = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, text=True)
    while not portal.counters["spid_requests"]:  # the first one has sent its SPID request
        threading.Event().wait(0.05)
    second = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=30)
    out_first = json.loads(first.communicate(timeout=30)[0])
    out_second = json.loads(second.stdout)
    assert (out_first["status"], out_second["status"], out_second["reason"]) == ("ok", "rate_limited", "subject_busy")
    assert second.returncode == 1 and portal.counters["spid_requests"] == 1
