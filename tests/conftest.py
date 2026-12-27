from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest

from pa_bridge.demo_portal.server import PortalState, serve

FIXTURES = Path(__file__).parent / "fixtures"


def pytest_configure(config):
    config.addinivalue_line("markers", "live: hits real public endpoints (opt-in: pytest -m live)")
    config.addinivalue_line("markers", "browser: needs Playwright and a Chromium/Chrome")


def pytest_collection_modifyitems(config, items):
    if "live" in (config.getoption("-m") or ""):
        return
    skip = pytest.mark.skip(reason="live test; run with -m live")
    for item in items:
        if "live" in item.keywords:
            item.add_marker(skip)


@pytest.fixture
def fixture_text():
    return lambda name: (FIXTURES / name).read_text()


@pytest.fixture
def portal(monkeypatch):
    """Start a fresh demo portal on a free port. Yields its PortalState so tests can tune chaos."""
    state = PortalState(seed=7)
    state.approve_after_s = 0  # the simulated customer approves the SPID request at once
    srv = serve(port=0, state=state)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    host, port = srv.server_address[:2]
    monkeypatch.setenv("PF_BASE_URL", f"http://{host}:{port}")
    yield state
    srv.shutdown()
    srv.server_close()


def browser_available() -> bool:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return False
    try:
        with sync_playwright() as p:
            p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None).close()
        return True
    except Exception:
        return False
