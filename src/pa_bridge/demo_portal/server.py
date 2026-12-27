"""A fake "cassetto fiscale" portal, for local testing only.

The real sources (the cassetto fiscale and the like) sit behind SPID/CIE logins, which a demo can't
and shouldn't touch. This portal reproduces the parts that make those sources
hard to automate, so the connectors have something honest to fight with:

  * SPID-style access: no password. The customer gets a request on their phone
    and approves it (or refuses it, or ignores it). A simulated customer answers;
    PF_CUSTOMER=manual leaves it to a person on /idp/app.
  * login form with a CSRF token bound to a pre-session cookie
  * an HttpOnly session cookie
  * a page whose table is EMPTY in the HTML and filled by JavaScript
  * an internal JSON API that wants a short-lived token plus a request
    signature computed in the browser (see app.js)
  * pagination, random 503s, slow answers, 429 with Retry-After
  * a "v3" deploy that renames a field, to exercise drift detection
  * PDF documents (CU, 730) behind the same signed API, see pdfs.py

Everything is fake: users, codici fiscali, amounts.

Run:  python -m pa_bridge.demo_portal.server
      PF_CHAOS=0.2 PF_VARIANT=v3 PF_CUSTOMER=deny|ignore|manual PF_SPID_LEVEL=1 to taste
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import random
import secrets
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.resources import files
from urllib.parse import parse_qs, urlparse

from . import pdfs

# codici fiscali that have a cassetto here. No passwords: access is the customer's SPID approval.
DEMO_USERS = {"RSSMRA85T10A562S", "VRDGPP80A01H501U", pdfs.LUCIA, pdfs.MARCO}
SPID_LEVEL_REQUIRED = 2
PAGE_SIZE = 2
TOKEN_TTL = 60
SIG_WINDOW = 30
RATE_PER_SEC = 20


class PortalState:
    def __init__(self, chaos: float = 0.0, slow_ms: int = 0, variant: str = "v2", seed: int | None = None):
        self.chaos = chaos
        self.truncate = False  # bug simulation: `next` goes null after page 1 while `total` stays right
        self.maintenance = False  # every page answers 200 with an HTML maintenance notice, API included
        self.token_ttl = TOKEN_TTL
        self.kick_after_page: int | None = None  # simulate the customer logging in elsewhere after page N
        self.kick_repeats = 1  # how many times that happens
        self.slow_ms = slow_ms
        # the simulated customer holding the phone
        self.customer = "approve"  # approve | deny | ignore | manual
        self.approve_after_s = 0.3
        self.spid_level = SPID_LEVEL_REQUIRED
        self.request_ttl_s = 90.0  # an unanswered SPID request expires
        self.auth: dict[str, dict] = {}  # request id -> {cf, created, state}
        self.codes: dict[str, str] = {}  # one-time callback code -> cf
        self.variant = variant
        self.rng = random.Random(seed)
        self.lock = threading.Lock()
        self.pre: dict[str, str] = {}  # pre-session id -> csrf
        self.sessions: dict[str, dict] = {}  # session id -> {cf, key}
        self.tokens: dict[str, tuple[str, float]] = {}  # token -> (session id, expiry)
        self.hits: dict[str, list[float]] = {}
        self.counters = {"api_calls": 0, "injected_503": 0, "rate_limited": 0, "bad_sig": 0, "logins": 0, "tokens": 0, "kicks": 0,
                         "spid_requests": 0, "pdf_downloads": 0}

    def roll_chaos(self) -> bool:
        with self.lock:
            return self.rng.random() < self.chaos

    def auth_state(self, req: str) -> str | None:
        """What the customer has done with request `req` so far."""
        a = self.auth.get(req)
        if a is None:
            return None
        if a["state"] == "pending":
            age = time.time() - a["created"]
            if self.customer == "approve" and age >= self.approve_after_s:
                a["state"] = "approved"
            elif self.customer == "deny" and age >= self.approve_after_s:
                a["state"] = "denied"
            elif age > self.request_ttl_s:
                a["state"] = "expired"
        return a["state"]


def declarations(cf: str, variant: str) -> list[dict]:
    """Five tax years plus one integrativa. Shaped like the real thing:

    * `anno` is the year of the MODEL (730/2026 is filed in 2026 for 2025 income).
      Read naively it's off by one.
    * an integrativa filed later replaces the ordinaria for the same tax year.
    * one year has no imposta netta at all (incapienza): null, which is not 0.
    """
    rng = random.Random(cf)
    out = []
    for model_year in range(2026, 2021, -1):
        reddito = round(rng.uniform(18_000, 95_000), 2)
        imposta = round(reddito * rng.uniform(0.17, 0.33), 2)
        kind = rng.choice(["730", "Redditi PF"])
        out.append({
            "anno": model_year,
            "modello": f"730/{model_year}" if kind == "730" else f"Redditi PF {model_year}",
            "tipo": "ordinaria",
            "reddito_complessivo": reddito,
            "imposta_netta": imposta,
            "data_presentazione": f"{model_year}-{rng.randint(5, 9):02d}-{rng.randint(1, 28):02d}",
            "protocollo": f"{model_year}{rng.randint(10**12, 10**13 - 1)}",
        })
    out[3]["imposta_netta"] = None  # incapienza
    base = out[2]
    out.insert(3, base | {
        "tipo": "integrativa",
        "reddito_complessivo": round(base["reddito_complessivo"] * 0.82, 2),
        "imposta_netta": round(base["imposta_netta"] * 0.82, 2),
        "data_presentazione": f"{base['anno'] + 1}-03-{rng.randint(1, 28):02d}",
        "protocollo": f"{base['anno'] + 1}{rng.randint(10**12, 10**13 - 1)}",
    })
    if variant == "v3":
        for row in out:
            row["redditoComplessivo"] = row.pop("reddito_complessivo")
    return out


def signature(key: str, path: str, ts: str) -> str:
    return hashlib.sha256(f"{key}|{path}|{ts}".encode()).hexdigest()[:16]


def make_handler(state: PortalState):
    app_js = files("pa_bridge.demo_portal").joinpath("app.js").read_text()

    class Handler(BaseHTTPRequestHandler):
        server_version = "PortaleFiscaleDemo/2.4"

        def log_message(self, *a):  # quiet by default
            if os.environ.get("PF_LOG"):
                super().log_message(*a)

        # -- helpers -------------------------------------------------------
        def cookies(self) -> dict[str, str]:
            c = SimpleCookie(self.headers.get("Cookie", ""))
            return {k: v.value for k, v in c.items()}

        def send(self, code: int, body: str | bytes = b"", ctype="text/html; charset=utf-8", headers=None):
            raw = body.encode() if isinstance(body, str) else body
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(raw)))
            for k, v in (headers or []):
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def json(self, code: int, obj, headers=None):
            self.send(code, json.dumps(obj), "application/json", headers)

        def session(self) -> tuple[str, dict] | None:
            sid = self.cookies().get("PFSESSION")
            s = state.sessions.get(sid or "")
            return (sid, s) if s else None

        # -- routes --------------------------------------------------------
        def do_GET(self):
            url = urlparse(self.path)
            if state.maintenance and url.path != "/static/app.js":
                return self.send(200, MAINTENANCE_HTML)
            if url.path == "/":
                return self.send(302, headers=[("Location", "/login")])
            if url.path == "/login":
                pre, csrf = secrets.token_urlsafe(12), secrets.token_urlsafe(24)
                state.pre[pre] = csrf
                return self.send(200, LOGIN_HTML.format(csrf=csrf, error=""), headers=[("Set-Cookie", f"pf_pre={pre}; Path=/; HttpOnly; SameSite=Lax")])
            if url.path == "/idp/attesa":
                req = parse_qs(url.query).get("req", [""])[0]
                if req not in state.auth:
                    return self.send(404, "richiesta sconosciuta", "text/plain")
                return self.send(200, WAIT_HTML.format(req=req))
            if url.path == "/idp/stato":
                req = parse_qs(url.query).get("req", [""])[0]
                st = state.auth_state(req)
                if st is None:
                    return self.json(404, {"error": "unknown_request"})
                body = {"state": st}
                if st == "approved":
                    code = state.auth[req].setdefault("code", secrets.token_urlsafe(16))
                    state.codes.setdefault(code, state.auth[req]["cf"])
                    body["next"] = f"/sso/callback?code={code}"
                return self.json(200, body)
            if url.path == "/idp/app":  # the customer's phone, for a person to click
                cf = parse_qs(url.query).get("cf", [""])[0].upper()
                pending = [r for r, a in state.auth.items() if a["cf"] == cf and state.auth_state(r) == "pending"]
                items = "".join(APP_ITEM.format(req=r) for r in pending) or "<p id='nessuna'>Nessuna richiesta in attesa.</p>"
                return self.send(200, APP_HTML.format(cf=cf, items=items))
            if url.path == "/sso/callback":
                cf = state.codes.pop(parse_qs(url.query).get("code", [""])[0], None)
                if cf is None:
                    return self.send(403, SPID_ERROR_HTML.format(reason="bad_code", msg="Codice di accesso non valido o gia' usato."))
                if state.spid_level < SPID_LEVEL_REQUIRED:
                    return self.send(403, SPID_ERROR_HTML.format(
                        reason="spid_level_insufficient", msg=f"Per questo servizio serve SPID di livello {SPID_LEVEL_REQUIRED}."))
                # one session per user, like the real portals: a new login ends the old one
                for old in [k for k, v in state.sessions.items() if v["cf"] == cf]:
                    del state.sessions[old]
                state.counters["logins"] += 1
                sid = secrets.token_urlsafe(24)
                state.sessions[sid] = {"cf": cf, "key": secrets.token_hex(8)}
                return self.send(302, headers=[("Location", "/cassetto"), ("Set-Cookie", f"PFSESSION={sid}; Path=/; HttpOnly; SameSite=Strict")])
            if url.path == "/static/app.js":
                return self.send(200, app_js, "application/javascript")
            if url.path == "/cassetto":
                s = self.session()
                if not s:
                    return self.send(302, headers=[("Location", "/login")])
                cfg = json.dumps({"api": f"/api/{state.variant}", "k": s[1]["key"], "v": state.variant})
                return self.send(200, CASSETTO_HTML.format(cfg=cfg, cf=s[1]["cf"]))
            if url.path.startswith("/api/") and url.path.endswith("/dichiarazioni"):
                return self.api_declarations(url)
            if url.path.startswith("/api/") and url.path.endswith("/documenti"):
                return self.api_documents(url)
            if url.path.startswith("/api/") and "/documenti/" in url.path and url.path.endswith(".pdf"):
                return self.api_pdf(url)
            self.send(404, "not found", "text/plain")

        def do_POST(self):
            url = urlparse(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(length).decode()
            if state.maintenance:
                return self.send(200, MAINTENANCE_HTML)
            if url.path == "/login":
                form = {k: v[0] for k, v in parse_qs(body).items()}
                pre = self.cookies().get("pf_pre", "")
                expected = state.pre.pop(pre, None)
                if not expected or not hmac.compare_digest(expected, form.get("_csrf", "")):
                    return self.send(403, "<h1>Sessione scaduta</h1><p>Token di sicurezza non valido.</p>")
                cf = form.get("codice_fiscale", "").upper()
                if cf not in DEMO_USERS:
                    pre2, csrf2 = secrets.token_urlsafe(12), secrets.token_urlsafe(24)
                    state.pre[pre2] = csrf2
                    return self.send(200, LOGIN_HTML.format(csrf=csrf2, error='<p class="err" id="login-error">Codice fiscale non registrato</p>'),
                                     headers=[("Set-Cookie", f"pf_pre={pre2}; Path=/; HttpOnly")])
                # this is the moment a notification reaches the customer's phone
                req = secrets.token_urlsafe(12)
                state.auth[req] = {"cf": cf, "created": time.time(), "state": "pending"}
                state.counters["spid_requests"] += 1
                return self.send(302, headers=[("Location", f"/idp/attesa?req={req}")])
            if url.path == "/idp/app/decide":
                form = {k: v[0] for k, v in parse_qs(body).items()}
                a = state.auth.get(form.get("req", ""))
                if a and state.auth_state(form["req"]) == "pending":
                    a["state"] = "approved" if form.get("decision") == "approve" else "denied"
                return self.send(302, headers=[("Location", f"/idp/app?cf={a['cf'] if a else ''}")])
            if url.path.startswith("/api/") and url.path.endswith("/session/token"):
                s = self.session()
                if not s:
                    return self.json(401, {"error": "no_session"})
                tok = secrets.token_urlsafe(18)
                state.counters["tokens"] += 1
                state.tokens[tok] = (s[0], time.time() + state.token_ttl)
                return self.json(200, {"token": tok, "expires_in": state.token_ttl})
            self.send(404, "not found", "text/plain")

        def signed(self, url) -> tuple[str, dict] | None:
            """Session + rate limit + token + signature, as for every API call. None if an error was sent."""
            state.counters["api_calls"] += 1
            s = self.session()
            if not s:
                self.json(401, {"error": "no_session"})
                return None
            sid, sess = s
            now = time.time()
            window = [t for t in state.hits.get(sid, []) if now - t < 1.0] + [now]
            state.hits[sid] = window
            if len(window) > RATE_PER_SEC:
                state.counters["rate_limited"] += 1
                self.json(429, {"error": "too_many_requests"}, headers=[("Retry-After", "1")])
                return None
            tok = self.headers.get("X-PF-Token", "")
            owner = state.tokens.get(tok)
            if not owner or owner[0] != sid or owner[1] < now:
                self.json(401, {"error": "token"})
                return None
            ts = self.headers.get("X-PF-Ts", "0")
            try:
                fresh = abs(now - int(ts) / 1000) < SIG_WINDOW
            except ValueError:
                fresh = False
            expected = signature(sess["key"], url.path + ("?" + url.query if url.query else ""), ts)
            if not fresh or not hmac.compare_digest(expected, self.headers.get("X-PF-Sig", "")):
                state.counters["bad_sig"] += 1
                self.json(403, {"error": "signature"})
                return None
            if state.roll_chaos():
                state.counters["injected_503"] += 1
                self.json(503, {"error": "servizio momentaneamente non disponibile"})
                return None
            if state.slow_ms:
                time.sleep(state.slow_ms / 1000)
            return sid, sess

        def api_declarations(self, url):
            s = self.signed(url)
            if not s:
                return
            sid, sess = s
            page = int(parse_qs(url.query).get("page", ["1"])[0])
            rows = declarations(sess["cf"], state.variant)
            chunk = rows[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
            nxt = page + 1 if page * PAGE_SIZE < len(rows) and not state.truncate else None
            if state.kick_after_page is not None and page >= state.kick_after_page and state.kick_repeats > 0:
                state.kick_repeats -= 1
                state.counters["kicks"] += 1
                del state.sessions[sid]  # the customer just logged in from their own browser
            return self.json(200, {"items": chunk, "page": page, "next": nxt, "total": len(rows)})

        def api_documents(self, url):
            s = self.signed(url)
            if not s:
                return
            api = url.path.rsplit("/", 1)[0]
            items = [d | {"pdf": f"{api}/documenti/{d['id']}.pdf"} for d in pdfs.documents(s[1]["cf"])]
            return self.json(200, {"items": items, "page": 1, "next": None, "total": len(items)})

        def api_pdf(self, url):
            s = self.signed(url)
            if not s:
                return
            data = pdfs.render(s[1]["cf"], url.path.rsplit("/", 1)[1][: -len(".pdf")])
            if data is None:
                return self.json(404, {"error": "not_found"})
            state.counters["pdf_downloads"] += 1
            return self.send(200, data, "application/pdf")

    return Handler


def serve(host="127.0.0.1", port=8765, state: PortalState | None = None) -> ThreadingHTTPServer:
    if state is None:
        state = PortalState(
            chaos=float(os.environ.get("PF_CHAOS", 0)),
            slow_ms=int(os.environ.get("PF_SLOW_MS", 0)),
            variant=os.environ.get("PF_VARIANT", "v2"),
        )
        state.customer = os.environ.get("PF_CUSTOMER", "approve")
        state.spid_level = int(os.environ.get("PF_SPID_LEVEL", SPID_LEVEL_REQUIRED))
    httpd = ThreadingHTTPServer((host, port), make_handler(state))
    httpd.state = state  # type: ignore[attr-defined]
    return httpd


LOGIN_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>Portale Fiscale (DEMO)</title></head>
<body><h1>Portale Fiscale <small>ambiente dimostrativo, dati finti</small></h1>
{error}
<form method="post" action="/login" id="login">
  <input type="hidden" name="_csrf" value="{csrf}">
  <label>Codice fiscale <input name="codice_fiscale" id="cf" autocomplete="username"></label>
  <button type="submit" id="spid">Entra con SPID (simulato)</button>
</form>
<p>Dopo il clic arriva una richiesta sul telefono del titolare: l'accesso parte solo se la approva.</p></body></html>"""

WAIT_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>SPID (DEMO) - in attesa</title></head>
<body><h1>Approva la richiesta sull'app</h1>
<p id="spid-wait" data-req="{req}">Abbiamo inviato una notifica al tuo telefono. Questa pagina prosegue da sola.</p>
<script>
(function poll() {{
  fetch("/idp/stato?req={req}").then(function (r) {{ return r.json(); }}).then(function (j) {{
    if (j.state === "approved") {{ location.href = j.next; return; }}
    if (j.state === "pending") {{ setTimeout(poll, 400); return; }}
    var p = document.getElementById("spid-wait");
    p.id = "spid-error";
    p.setAttribute("data-reason", j.state === "denied" ? "consent_denied" : "consent_expired");
    p.textContent = j.state === "denied" ? "Richiesta rifiutata dal titolare." : "Richiesta scaduta senza risposta.";
  }});
}})();
</script></body></html>"""

SPID_ERROR_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>SPID (DEMO) - errore</title></head>
<body><h1>Accesso non riuscito</h1><p id="spid-error" data-reason="{reason}">{msg}</p></body></html>"""

APP_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>App SPID (DEMO)</title>
<meta name="viewport" content="width=device-width"><style>body{{font:15px system-ui,sans-serif;margin:16px;color:#1b2430}}
h1{{font-size:18px}} .richiesta{{border:1px solid #c9d3df;border-radius:10px;padding:12px;margin:12px 0;background:#f5f8fc}}
button{{font-size:15px;padding:8px 14px;border-radius:8px;border:1px solid #0b5fb4;background:#fff}} #approva{{background:#0b5fb4;color:#fff}}</style></head>
<body><h1>App SPID simulata</h1><p>Telefono del titolare di <b>{cf}</b>. Ricarica per vedere nuove richieste.</p>{items}</body></html>"""

APP_ITEM = """<form method="post" action="/idp/app/decide" class="richiesta"><p>Il Portale Fiscale (DEMO) chiede di accedere ai tuoi dati.</p>
<input type="hidden" name="req" value="{req}">
<button name="decision" value="approve" id="approva">Autorizza</button> <button name="decision" value="deny" id="nega">Nega</button></form>"""

MAINTENANCE_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>Portale Fiscale</title></head>
<body><h1>Servizio temporaneamente non disponibile</h1>
<p id="maint">Il servizio e' in manutenzione programmata. Si prega di riprovare piu' tardi.</p></body></html>"""

CASSETTO_HTML = """<!doctype html><html lang="it"><head><meta charset="utf-8"><title>Cassetto fiscale (DEMO)</title>
<script>window.__PF__ = {cfg};</script><script src="/static/app.js" defer></script></head>
<body><h1>Cassetto fiscale di <span id="cf">{cf}</span></h1>
<p id="status" data-state="loading">Caricamento in corso...</p>
<table id="dichiarazioni"><thead><tr><th>Anno</th><th>Modello</th><th>Tipo</th><th>Reddito complessivo</th><th>Imposta netta</th><th>Presentata il</th><th>Protocollo</th></tr></thead>
<tbody></tbody></table></body></html>"""


if __name__ == "__main__":
    srv = serve(port=int(os.environ.get("PF_PORT", 8765)))
    print(f"demo portal on http://{srv.server_address[0]}:{srv.server_address[1]}  variant={srv.state.variant} chaos={srv.state.chaos}")
    srv.serve_forever()
