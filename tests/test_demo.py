"""The one-command demo, run the way the README says: python -m pa_bridge.demo."""

import json
import subprocess
import sys


def run(*args):
    return subprocess.run([sys.executable, "-m", "pa_bridge.demo", *args], capture_output=True, text=True, timeout=60)


def test_demo_prints_what_the_lender_gets():
    r = run()
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert "1 request sent to the customer's phone" in out
    assert "2025   € 37,610.00   2 CU, 365 days" in out
    assert "left out cu-2026-beta: same employer and year, issued earlier" in out
    assert "2024       unknown" in out
    assert "result: refund € 412.00" in out
    assert "730/2026: precompilato proposal, never sent" in out


def test_demo_json_is_the_envelope():
    r = run("--json")
    assert r.returncode == 0, r.stderr
    env = json.loads(r.stdout)
    assert env["status"] == "ok"
    assert env["data"]["riepilogo"]["redditi_da_cu"]["2025"]["lavoro_dipendente"] == 37610.0
