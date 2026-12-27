"""Cassetto (demo portal) read the way a person reads it: in a real browser.

Slower and heavier than the HTTP replay, but it survives front-end changes
that break the replay (new signature scheme, new bundle), because the page's
own JavaScript does the work. It runs on the EKS workers, not in Lambda.

It reads `td[data-field=...]` and waits on the page's own "done" marker
rather than sleeping: a fixed sleep is either too short on a slow day or
wasted on a fast one. The SPID step is the same as in the HTTP connector:
one click, one notification on the customer's phone, never a second one.
"""

from __future__ import annotations

import os
from typing import Any

from ..envelope import AuthFailed, Provenance, SchemaDrift, SourceUnavailable
from . import cassetto_common as common
from .base import Connector

NAV_TIMEOUT_MS = 20_000
DATA_TIMEOUT_MS = 30_000
_DONE = "#status[data-state=done], #status[data-state=error], #spid-error"


class CassettoBrowserConnector(Connector):
    name = "cassetto-browser"
    source_id = "demo.portale-fiscale.cassetto"
    method = "browser"
    runtime = "worker"
    logs_in_as_subject = True

    def __init__(self, consent_timeout_s: float = 120.0):
        self.consent_timeout_s = consent_timeout_s

    def subject(self, raw: str) -> dict[str, Any]:
        return common.subject(raw)

    def fetch(self, subject: dict[str, Any], prov: Provenance) -> tuple[dict[str, Any], list[str]]:
        try:
            from playwright.sync_api import Error as PWError
            from playwright.sync_api import TimeoutError as PWTimeout
            from playwright.sync_api import sync_playwright
        except ImportError as e:  # Lambda image doesn't ship a browser
            raise SourceUnavailable("playwright not installed in this runtime; route to a worker") from e

        base = common.base_url()
        channel = os.environ.get("PW_CHANNEL") or None  # "chrome" to use the system browser
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, channel=channel)
            try:
                ctx = browser.new_context(locale="it-IT")
                page = ctx.new_page()
                page.set_default_navigation_timeout(NAV_TIMEOUT_MS)
                page.on("request", lambda _r: setattr(prov, "requests_sent", prov.requests_sent + 1))
                try:
                    page.goto(f"{base}/login")
                    if page.locator("#maint").count():
                        raise SourceUnavailable("portal is in scheduled maintenance (200 + HTML notice)", reason="maintenance")
                    page.fill("#cf", subject["value"])
                    with page.expect_navigation():
                        page.click("#spid")  # the notification goes out now; never click twice
                    if page.locator("#login-error").count():
                        raise AuthFailed("the portal has no cassetto for this codice fiscale", reason="unknown_user")
                    # the waiting page follows the customer's answer by itself: first the answer...
                    page.wait_for_selector("#spid-error, #status", timeout=self.consent_timeout_s * 1000)
                    # ...then, if it was yes, the cassetto's own data loading
                    page.wait_for_selector(_DONE, timeout=DATA_TIMEOUT_MS)
                except PWTimeout as e:
                    if "/idp/attesa" in page.url:
                        raise common.consent_failure("consent_timeout", f" ({self.consent_timeout_s:g}s)") from e
                    raise SourceUnavailable(f"portal did not finish loading: {e.message.splitlines()[0]}") from e
                except PWError as e:
                    raise SourceUnavailable(f"browser error: {e.message.splitlines()[0]}") from e

                spid_error = page.locator("#spid-error")
                if spid_error.count():
                    reason = spid_error.get_attribute("data-reason") or ""
                    if reason in common.CONSENT_REASONS:
                        raise common.consent_failure(reason)
                    raise AuthFailed(f"SPID callback refused: {reason}", reason="spid_callback_refused")
                status = page.locator("#status")
                if status.get_attribute("data-state") == "error":
                    text = status.inner_text()
                    if "Sessione scaduta" in text:
                        raise AuthFailed(
                            "portal session ended by another login for the same user", reason="session_taken_over"
                        )
                    raise SourceUnavailable(f"portal shows an error: {text}")
                total = int(status.get_attribute("data-total") or -1)
                rows = page.eval_on_selector_all(
                    "#dichiarazioni tbody tr[data-row]",
                    """trs => trs.map(tr => Object.fromEntries(
                        [...tr.querySelectorAll('td[data-field]')].map(td => [td.dataset.field, td.textContent.trim()])))""",
                )
                html = page.content()
            finally:
                browser.close()
        prov.url = f"{base}/cassetto"
        prov.record_raw(html)
        if total < 0:
            raise SchemaDrift("status element has no data-total")
        return common.normalize_rows(rows, total)
