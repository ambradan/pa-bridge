"""Cassetto (demo portal) read by replaying its HTTP flow, no browser.

How the flow was recovered, from the browser's network tab and app.js:
  1. GET  /login               -> cookie pf_pre + hidden _csrf in the form
  2. POST /login (cf, _csrf)   -> 302 to /idp/attesa?req=R: a SPID request is now
                                  on the customer's phone
  3. GET  /idp/stato?req=R     -> pending | approved (+ next) | denied | expired
  4. GET  next (/sso/callback) -> 302 to /cassetto + cookie PFSESSION
  5. GET  /cassetto            -> `window.__PF__ = {api, k, v}` inline: API base and a per-session key
  6. POST {api}/session/token  -> short-lived token
  7. GET  {api}/dichiarazioni?page=N with
       X-PF-Token: token
       X-PF-Ts:    epoch millis
       X-PF-Sig:   sha256(k + "|" + path_with_query + "|" + ts)[:16]
     until `next` is null.

What goes wrong in real life, and what this does about it:
  * step 2 is never retried: each POST is one more notification on the
    customer's phone. Refused, expired and unanswered requests are reported as
    three different reasons and left to the customer, not to a retry loop.
  * maintenance pages come back as 200 + HTML, even from the JSON API.
    Detected and reported as source_unavailable/maintenance, not schema drift.
  * the token expires halfway through a long pagination -> fetch a new one, once per page.
  * one session per user: if the customer logs in on their own while we read,
    our session dies. Ask again once (a second request on their phone) and
    resume from the same page; if it happens twice, stop. Two jobs for the same
    codice fiscale running at once kick each other out forever, so jobs must
    be serialised per subject upstream (see README).
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..envelope import AuthFailed, Provenance, RateLimited, SchemaDrift, SourceUnavailable
from ..http import RetryPolicy, make_client, request
from . import cassetto_common as common
from .base import Connector

_CSRF = re.compile(r'name="_csrf"\s+value="([^"]+)"')
_REQ = re.compile(r'id="spid-wait"\s+data-req="([^"]+)"')
_SPID_ERROR = re.compile(r'id="spid-error"\s+data-reason="([^"]+)"')
_CFG = re.compile(r"window\.__PF__\s*=\s*(\{.*?\});", re.S)
_MAINTENANCE = re.compile(r"manutenzione|temporaneamente non disponibile", re.I)


def sign(key: str, path: str, ts: str) -> str:
    return hashlib.sha256(f"{key}|{path}|{ts}".encode()).hexdigest()[:16]


@dataclass
class _Session:
    api: str
    key: str
    token: str


@dataclass
class _Run:
    """One fetch: the client, the subject, the live session, and how often we had to ask again."""

    client: httpx.Client
    base: str
    cf: str
    prov: Provenance
    sess: _Session | None = None
    relogins: int = 0
    warnings: list[str] = field(default_factory=list)


class _SessionLost(AuthFailed):
    """Another login for the same user ended our session. Handled where we can resume; anywhere else
    it reaches the caller as auth_failed/session_taken_over, never as a crash."""

    def __init__(self) -> None:
        super().__init__("our portal session was ended by another login for the same user", reason="session_taken_over")


class _TokenExpired(AuthFailed):
    def __init__(self) -> None:
        super().__init__("API token rejected", reason="token_expired")


class CassettoHttpConnector(Connector):
    name = "cassetto-http"
    source_id = "demo.portale-fiscale.cassetto"
    method = "http"
    runtime = "lambda"
    logs_in_as_subject = True
    MAX_RELOGINS = 1

    def __init__(self, client: httpx.Client | None = None, policy: RetryPolicy | None = None,
                 consent_timeout_s: float = 120.0, poll_s: float = 1.0):
        self.client = client
        self.policy = policy or RetryPolicy()
        self.consent_timeout_s = consent_timeout_s
        self.poll_s = poll_s

    def subject(self, raw: str) -> dict[str, Any]:
        return common.subject(raw)

    def fetch(self, subject: dict[str, Any], prov: Provenance) -> tuple[dict[str, Any], list[str]]:
        client = self.client or make_client()
        run = _Run(client=client, base=common.base_url(), cf=subject["value"], prov=prov)
        try:
            run.sess = self._login(run)
            return self.collect(run)
        finally:
            if self.client is None:
                client.close()

    def collect(self, run: _Run) -> tuple[dict[str, Any], list[str]]:
        raw_pages: list[bytes] = []
        rows: list[dict[str, Any]] = []
        page: int | None = 1
        total = None
        while page:
            r = self.signed(run, lambda api: f"{api}/dichiarazioni?page={page}")
            raw_pages.append(r.content)
            try:
                body = r.json()
                rows.extend(body["items"])
            except (ValueError, KeyError, TypeError) as e:
                raise SchemaDrift(f"page {page}: unexpected body ({type(e).__name__}: {e})") from e
            total, page = body.get("total"), body.get("next")
        run.prov.url = f"{run.base}{run.sess.api}/dichiarazioni"
        run.prov.record_raw(b"\n".join(raw_pages))
        data, more = common.normalize_rows(rows, total)
        return data, run.warnings + more

    def signed(self, run: _Run, path_for) -> httpx.Response:
        """A signed API GET; if our session was taken over, ask the customer again once and redo it."""
        while True:
            path = path_for(run.sess.api)
            try:
                return self._page(run.client, run.base, path, run.sess, run.prov)
            except _SessionLost:
                if run.relogins >= self.MAX_RELOGINS:
                    raise AuthFailed(
                        "our portal session was ended by another login for the same user, twice. "
                        "Is the customer logged in right now, or is another job running for this codice fiscale?",
                        reason="session_taken_over",
                    ) from None
                run.relogins += 1
                run.warnings.append(f"session ended by another login at {path}; the customer approved a second SPID request and we resumed")
                run.client.cookies.clear()
                run.sess = self._login(run)

    # -- steps -----------------------------------------------------------

    def _get(self, client, method, url, prov, **kw) -> httpx.Response:
        r = request(client, method, url, prov=prov, policy=self.policy, **kw)
        _raise_if_maintenance(r)
        return r

    def _login(self, run: _Run) -> _Session:
        client, base, prov = run.client, run.base, run.prov
        r = self._get(client, "GET", f"{base}/login", prov)
        m = _CSRF.search(r.text)
        if not m:
            raise SchemaDrift("login page has no _csrf field")
        # one attempt only: a retried POST is a second notification on the customer's phone
        r = request(client, "POST", f"{base}/login", prov=prov, policy=RetryPolicy(attempts=1),
                    data={"_csrf": m.group(1), "codice_fiscale": run.cf})
        _raise_if_maintenance(r)
        if "login-error" in r.text:
            raise AuthFailed("the portal has no cassetto for this codice fiscale", reason="unknown_user")
        m = _REQ.search(r.text)
        if not m:
            raise SchemaDrift("after login, no SPID waiting page (id=spid-wait)")
        nxt = self._wait_for_consent(run, m.group(1))
        # The callback carries a one-time code. Sent once and not followed: a retry, ours or one
        # triggered by an error on the page it redirects to, would replay a used code, the portal
        # would refuse it, and the only way back is a second SPID request to the customer.
        r = request(client, "GET", f"{base}{nxt}", prov=prov, policy=RetryPolicy(attempts=1), follow_redirects=False)
        _raise_if_maintenance(r)
        err = _SPID_ERROR.search(r.text)
        if err:
            reason = err.group(1)
            if reason in common.CONSENT_REASONS:
                raise common.consent_failure(reason)
            raise AuthFailed(f"SPID callback refused: {reason}", reason="spid_callback_refused")
        if not r.is_redirect or r.next_request is None:
            raise SchemaDrift(f"SPID callback answered {r.status_code}, not a redirect")
        # the session cookie is set now: the landing page can be retried like any other GET
        r = self._get(client, "GET", str(r.next_request.url), prov)
        if r.url.path != "/cassetto":
            raise SchemaDrift(f"SPID callback ended on {r.url.path}, not /cassetto")
        m = _CFG.search(r.text)
        if not m:
            raise SchemaDrift("cassetto page no longer exposes window.__PF__")
        try:
            cfg = json.loads(m.group(1))
            api, key = cfg["api"], cfg["k"]
        except (ValueError, KeyError, TypeError) as e:
            raise SchemaDrift(f"window.__PF__ changed shape ({type(e).__name__})") from e
        return _Session(api=api, key=key, token=self._token(client, base, api, prov))

    def _wait_for_consent(self, run: _Run, req: str) -> str:
        deadline = time.monotonic() + self.consent_timeout_s
        while True:
            r = self._get(run.client, "GET", f"{run.base}/idp/stato?req={req}", run.prov)
            try:
                st = r.json()
                state = st["state"]
            except (ValueError, KeyError, TypeError) as e:
                raise SchemaDrift(f"/idp/stato: unexpected body ({type(e).__name__})") from e
            if state == "approved":
                return st["next"]
            if state == "denied":
                raise common.consent_failure("consent_denied")
            if state == "expired":
                raise common.consent_failure("consent_expired")
            if state != "pending":
                raise SchemaDrift(f"/idp/stato: unknown state {state!r}")
            if time.monotonic() >= deadline:
                raise common.consent_failure("consent_timeout", f" ({self.consent_timeout_s:g}s)")
            time.sleep(self.poll_s)

    def _token(self, client, base, api, prov) -> str:
        r = self._get(client, "POST", f"{base}{api}/session/token", prov)
        if r.status_code == 401:
            raise _SessionLost()
        if r.status_code != 200:
            raise AuthFailed(f"token endpoint answered {r.status_code}")
        return r.json()["token"]

    def _page(self, client, base, path, sess: _Session, prov) -> httpx.Response:
        refreshed = False
        for attempt in range(1, self.policy.attempts + 1):
            try:
                return self._signed_get(client, base, path, sess, prov)
            except _TokenExpired:
                if refreshed:
                    raise AuthFailed(
                        f"{path}: token rejected right after a refresh (signature or token scheme changed?)",
                        reason="token_rejected",
                    ) from None
                sess.token = self._token(client, base, sess.api, prov)
                refreshed = True
            except SourceUnavailable as e:
                if e.reason == "maintenance" or attempt == self.policy.attempts:
                    raise
                time.sleep(self.policy.delay(attempt))
            except RateLimited as e:
                if e.retry_after is None or e.retry_after > self.policy.max_retry_after or attempt == self.policy.attempts:
                    raise
                time.sleep(e.retry_after)
        raise SourceUnavailable(f"{path}: gave up")

    def _signed_get(self, client, base, path, sess: _Session, prov) -> httpx.Response:
        ts = str(int(time.time() * 1000))  # signed per attempt: a retry with a stale ts is rejected
        headers = {"X-PF-Token": sess.token, "X-PF-Ts": ts, "X-PF-Sig": sign(sess.key, path, ts)}
        r = request(client, "GET", f"{base}{path}", prov=prov, policy=RetryPolicy(attempts=1), headers=headers)
        _raise_if_maintenance(r)
        if r.status_code == 401:
            err = _error_code(r)
            if err == "no_session":
                raise _SessionLost()
            if err == "token":
                raise _TokenExpired()
        if r.status_code in (401, 403):
            raise AuthFailed(f"{path}: {r.status_code} {r.text[:80]} (signature scheme changed?)", reason="signature_rejected")
        if r.status_code != 200:
            raise SourceUnavailable(f"{path}: HTTP {r.status_code}")
        return r


def _raise_if_maintenance(r: httpx.Response) -> None:
    if r.status_code == 200 and "html" in r.headers.get("content-type", "") and _MAINTENANCE.search(r.text):
        raise SourceUnavailable("portal is in scheduled maintenance (200 + HTML notice)", reason="maintenance")


def _error_code(r: httpx.Response) -> str | None:
    try:
        return r.json().get("error")
    except ValueError:
        return None
