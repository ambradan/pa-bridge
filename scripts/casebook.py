"""Build docs/casebook.html, in Italian, English and Spanish.

    uv run --extra browser python scripts/casebook.py

The explanations of each case are written by hand (CASE_TEXT). The results
are not: each case runs the real code when the page is built, and the page
shows what came back. VIES cases replay responses recorded from the live
service, catasto cases replay answers observed live, tax-return cases run
against the local demo portal.
"""

from __future__ import annotations

import html
import io
import json
import os
import re
import sys
import threading
from contextlib import nullcontext
from datetime import UTC, date, datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pa_bridge.cassette import replaying  # noqa: E402
from pa_bridge.connectors import run_connector  # noqa: E402
from pa_bridge.connectors.cassetto_browser import CassettoBrowserConnector  # noqa: E402
from pa_bridge.connectors.cassetto_http import CassettoHttpConnector  # noqa: E402
from pa_bridge.connectors.catasto import CatastoConnector  # noqa: E402
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector  # noqa: E402
from pa_bridge.connectors.vies import ViesConnector  # noqa: E402
from pa_bridge.demo_portal import pdfs  # noqa: E402
from pa_bridge.demo_portal.server import PortalState, serve  # noqa: E402
from pypdf import PdfReader, PdfWriter  # noqa: E402
from pa_bridge.validators import cf_check_char, cf_decode, omocode_variant  # noqa: E402

FX = ROOT / "tests" / "fixtures"
CASSETTE = FX / "catasto_cassette.json"
TODAY = date(2026, 12, 27)
CF = "RSSMRA85T10A562S"
OMO = omocode_variant(CF, 1)
C20 = "BNCLRA20A41H501" + cf_check_char("BNCLRA20A41H501")
C31 = "BNCLRA85B71Z404" + cf_check_char("BNCLRA85B71Z404")


# ---- words ------------------------------------------------------------------
# Per case: t title, s situation, n naive reading, c consequence, d what pa-bridge does.

# All the page's wording lives in casebook_text.json, one entry per language:
# the cases (t title, s situation, n naive reading, c consequence, d what pa-bridge does),
# the groups, where each result comes from, the status chips and the Spain/Italy table.
TEXT = json.loads((Path(__file__).with_name("casebook_text.json")).read_text(encoding="utf-8"))
CASE_TEXT = TEXT["cases"]

GROUPS = TEXT["groups"]

ORIGIN = {k: tuple(v[l] for l in ("it", "en", "es")) for k, v in TEXT["origins"].items()}

STATUS = {k: (v["tone"], v["it"], v["en"], v["es"]) for k, v in TEXT["status"].items()}


# ---- running the cases --------------------------------------------------------

LANGS = ("it", "en", "es")


def eur(v, lang):
    if v is None:
        return "null"
    s = f"{v:,.2f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".") + " €" if lang in ("it", "es") else "€" + s


def env(c, subject):
    return run_connector(c, subject).to_dict()


def vies_fixture(name: str) -> httpx.Client:
    body = (FX / name).read_text()
    return httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body)))


def case(cid, group, run, origin, facts=None):
    try:
        result = run()
    except Exception as e:  # a broken case shows as broken, it doesn't vanish
        result = {"status": "internal_error", "error": f"{type(e).__name__}: {e}"}
    observed = result.pop("_observed", {})
    try:
        f = facts(result, observed) if facts else default_facts(result)
    except Exception as e:
        f = (f"(errore: {e})", f"(error: {e})", f"(error: {e})")
    if result.get("status") == "internal_error":
        f = None
    return {"id": cid, "group": group, "result": result, "origin": origin, "facts": f}


def default_facts(r):
    d = r.get("data") or {}
    if "birth_date_candidates" in d:
        bp, sex = d["birthplace"], d["sex"]
        born_it = d["birth_date"] or (" oppure ".join(d["birth_date_candidates"]) or "data inesistente")
        born_en = d["birth_date"] or (" or ".join(d["birth_date_candidates"]) or "no real date")
        born_es = d["birth_date"] or (" o ".join(d["birth_date_candidates"]) or "fecha inexistente")
        place_it = f"estero ({bp['code']})" if bp["foreign"] else f"{bp['comune']} ({bp['code']})"
        place_en = f"abroad ({bp['code']})" if bp["foreign"] else f"{bp['comune']} ({bp['code']})"
        place_es = f"extranjero ({bp['code']})" if bp["foreign"] else f"{bp['comune']} ({bp['code']})"
        k = d["omocodia_level"]
        return (f"nascita: {born_it} · sesso {sex} · {place_it} · omocodia: {'sì' if k else 'no'}",
                f"born: {born_en} · sex {sex} · {place_en} · omocodia: {'yes' if k else 'no'}",
                f"nacimiento: {born_es} · sexo {sex} · {place_es} · omocodia: {'sí' if k else 'no'}")
    if "partita_iva" in d:
        g = d["vat_group"]
        return (f"{d['name']} · Gruppo IVA: {'sì' if g else 'no'}", f"{d['name']} · VAT group: {'yes' if g else 'no'}",
                f"{d['name']} · Gruppo IVA: {'sí' if g else 'no'}")
    if "national_cadastral_reference" in d:
        tipo = {"edificiale": ("particella edificiale", "building parcel", "parcela edificada"),
                "fondiaria": ("particella fondiaria", "land parcel", "parcela de terreno")}
        reg = {"tavolare": ("Libro fondiario (tavolare)", "land book (tavolare)", "Libro fondiario (tavolare)"),
               "catasto": ("catasto AdE", "AdE catasto", "catasto AdE")}
        out = []
        for i, (sez, fog, par, rg) in enumerate((("sezione", "foglio", "particella", "registro"),
                                                 ("section", "sheet", "parcel", "registry"),
                                                 ("sección", "hoja", "parcela", "registro"))):
            bits = [d["comune"], d["sezione"] and f"{sez} {d['sezione']}", f"{fog} {d['foglio']}", f"{par} {d['particella']}",
                    d["particella_tipo"] and tipo[d["particella_tipo"]][i],
                    f"{rg}: " + reg.get(d["registry"], (d["registry"],) * 3)[i]]
            out.append(" · ".join(b for b in bits if b))
        return tuple(out)
    return None


OBSERVED = {
    # What the live WMS answered at each point on 27 Dec 2026.
    # (parcel reference or None, whether the sheet layer had a sheet)
    (45.0703, 7.6869): (None, True),                    # Torino, middle of the street
    (46.4983, 11.3548): (None, False),                  # Bolzano
    (43.0, 10.0): (None, False),                        # Tyrrhenian sea
    (45.6495, 13.7768): ("L424A001700.2873/1", True),   # Trieste
    (45.9410, 13.6220): ("E098A001800..962", True),     # Gorizia
    (44.5017, 11.0870): ("M320B0016A0.56", True),       # Valsamoggia, Bazzano
    (46.5405, 12.1357): ("A266_006900.8969/2", True),   # Cortina d'Ampezzo
}
SHEET_STUB = "<table><tr><th>Label</th><td>sheet</td></tr></table>"


def observed_wms() -> httpx.Client:
    """Replays the observed answers. Parcel pages are the recorded Lodi Vecchio
    response with the observed reference grafted in; empty pages are the
    recorded empty body. Used while the live WMS refuses this client."""
    parcel = (FX / "catasto_parcel.html").read_text()
    empty = (FX / "catasto_empty.html").read_text()

    def handler(req):
        p = dict(req.url.params)
        b = list(map(float, p["BBOX"].split(",")))
        ref, sheet = OBSERVED[(round((b[0] + b[2]) / 2, 4), round((b[1] + b[3]) / 2, 4))]
        if p["LAYERS"] == "CP.CadastralZoning":
            return httpx.Response(200, text=SHEET_STUB if sheet else empty)
        if not ref:
            return httpx.Response(200, text=empty)
        # Drop the recorded Label row (it belongs to Lodi Vecchio); the real one wasn't kept.
        page = parcel.replace("E651_001100.48</td>", f"{ref}</td>")
        page = page.replace('<tr><th class="wmstable" scope="col">Label</th><td>48</td></tr>', "")
        return httpx.Response(200, text=page)

    return httpx.Client(transport=httpx.MockTransport(handler))


def catasto_cases() -> list[dict]:
    if CASSETTE.exists():
        client_for, origin = (lambda: replaying(CASSETTE)), "rec_cassette"
    else:
        client_for, origin = (lambda: nullcontext(observed_wms())), "observed"

    def cat(subject):
        def run():
            with client_for() as client:
                return env(CatastoConnector(client), subject)
        return run

    def refused():
        body = (FX / "catasto_refused_errx.xml").read_text()
        return env(CatastoConnector(httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, text=body)))), "45.3,9.45")

    return [
        case("street", "catasto", cat("45.0703,7.6869"), origin),
        case("bolzano", "catasto", cat("46.4983,11.3548"), origin),
        case("sea", "catasto", cat("43.0,10.0"), origin),
        case("trieste", "catasto", cat("45.6495,13.7768"), origin),
        case("gorizia", "catasto", cat("45.9410,13.6220"), origin),
        case("cortina", "catasto", cat("46.5405,12.1357"), origin),
        case("valsamoggia", "catasto", cat("44.5017,11.0870"), origin),
        case("refused", "catasto", refused, "refused"),
    ]


def build_cases(portal: PortalState) -> list[dict]:
    cases = spid_cases(portal) + pdf_cases(portal) + redditi_cases(portal)
    cases += [
        case("omocodia", "cf", lambda: {"status": "decoded", "data": cf_decode(OMO, TODAY)}, "local"),
        case("century", "cf", lambda: {"status": "decoded", "data": cf_decode(C20, TODAY)}, "local"),
        case("feb31", "cf", lambda: {"status": "decoded", "data": cf_decode(C31, TODAY)}, "local"),
        case("vat_group_prefix", "vies", lambda: env(ViesConnector(vies_fixture("vies_group_prefix.json")), "11991500015"), "rec"),
        case("vat_group_suffix", "vies", lambda: env(ViesConnector(vies_fixture("vies_group_suffix.json")), "10536040966"), "rec"),
        case("group_member", "vies", lambda: env(ViesConnector(vies_fixture("vies_group_member_cf.json")), "00799960158"), "rec"),
        case("typo", "vies", lambda: env(ViesConnector(vies_fixture("vies_invalid.json")), "00905811007"), "local_none"),
    ]
    cases += catasto_cases()
    return cases


def runner(portal: PortalState, make=CassettoHttpConnector, subject=CF, **tweak):
    """Run one connector against the demo portal with some state tweaked; report what the portal saw."""
    def run():
        saved = {k: getattr(portal, k) for k in tweak}
        for k, v in tweak.items():
            setattr(portal, k, v)
        before = dict(portal.counters)
        try:
            out = env(make(), subject)
            out["_observed"] = {k: portal.counters[k] - before[k] for k in before}
            return out
        finally:
            for k, v in saved.items():
                setattr(portal, k, v)
    return run


def spid_cases(portal: PortalState) -> list[dict]:
    def seen(r, o):
        return (f"notifiche inviate al cliente: {o['spid_requests']} · accessi riusciti: {o['logins']}",
                f"notifications sent to the customer: {o['spid_requests']} · successful logins: {o['logins']}",
                f"notificaciones enviadas al cliente: {o['spid_requests']} · accesos completados: {o['logins']}")

    def post_503():
        posts = []

        def handler(request):
            if request.method == "POST" and request.url.path == "/login":
                posts.append(1)
                return httpx.Response(503, request=request)
            return real.handle_request(request)

        real = httpx.HTTPTransport()
        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)
        out = env(CassettoHttpConnector(client=client, poll_s=0.05), CF)
        out["_observed"] = {"posts": len(posts), "attempts": CassettoHttpConnector().policy.attempts}
        return out

    return [
        case("spid_denied", "spid", runner(portal, customer="deny", approve_after_s=0.2), "demo", seen),
        case("spid_timeout", "spid", runner(portal, lambda: CassettoHttpConnector(consent_timeout_s=2, poll_s=0.25), customer="ignore"), "demo",
             lambda r, o: (f"atteso 2 s · notifiche inviate: {o['spid_requests']} · stato controllato, nessun nuovo invio",
                           f"waited 2 s · notifications sent: {o['spid_requests']} · status checked, nothing resent",
                           f"esperado 2 s · notificaciones enviadas: {o['spid_requests']} · estado consultado, nada reenviado")),
        case("spid_level", "spid", runner(portal, spid_level=1), "demo", seen),
        case("spid_post_once", "spid", post_503, "demo",
             lambda r, o: (f"richieste di accesso inviate: {o['posts']} (le altre richieste ne possono fare fino a {o['attempts']})",
                           f"login requests sent: {o['posts']} (other requests may make up to {o['attempts']})",
                           f"solicitudes de acceso enviadas: {o['posts']} (las demás solicitudes pueden hacer hasta {o['attempts']})")),
    ]


EN_WORD = {"credito": "credit", "debito": "debt", "nullo": "nil", "coniuge": "spouse", "dichiarante": "declarant"}
ES_WORD = {"credito": "a devolver", "debito": "a pagar", "nullo": "nulo", "coniuge": "cónyuge", "dichiarante": "declarante"}


def pdf_cases(portal: PortalState) -> list[dict]:
    def doc(r, i):
        return next(d for d in r["data"]["documenti"] if d["id"] == i)

    def cu_two(r, o):
        y = r["data"]["riepilogo"]["redditi_da_cu"]["2025"]
        a, b = doc(r, "cu-2026-alfa"), doc(r, "cu-2026-beta-2")

        def line(l):
            if l == "it":
                return (f"2025: lavoro dipendente {eur(y['lavoro_dipendente'], l)} da {len(y['cu_considerate'])} CU "
                        f"(Alfa {eur(a['lavoro_dipendente'], l)}, {a['giorni_lavoro_dipendente']} giorni; "
                        f"Beta {eur(b['lavoro_dipendente'], l)}, {b['giorni_lavoro_dipendente']} giorni)")
            if l == "en":
                return (f"2025: employment income {eur(y['lavoro_dipendente'], l)} from {len(y['cu_considerate'])} CUs "
                        f"(Alfa {eur(a['lavoro_dipendente'], l)}, {a['giorni_lavoro_dipendente']} days; "
                        f"Beta {eur(b['lavoro_dipendente'], l)}, {b['giorni_lavoro_dipendente']} days)")
            return (f"2025: rendimientos del trabajo {eur(y['lavoro_dipendente'], l)} de {len(y['cu_considerate'])} CU "
                    f"(Alfa {eur(a['lavoro_dipendente'], l)}, {a['giorni_lavoro_dipendente']} días; "
                    f"Beta {eur(b['lavoro_dipendente'], l)}, {b['giorni_lavoro_dipendente']} días)")
        return tuple(line(l) for l in LANGS)

    def cu_replaced(r, o):
        y = r["data"]["riepilogo"]["redditi_da_cu"]["2025"]
        every = sum(d["lavoro_dipendente"] for d in r["data"]["documenti"] if d["tipo"] == "CU" and d.get("anno_imposta") == 2025)
        old, new = doc(r, "cu-2026-beta"), doc(r, "cu-2026-beta-2")
        dd = lambda d: "/".join(reversed(d["data_rilascio"].split("-")))  # noqa: E731
        words = {"it": ("esclusa", "vale", "stesso datore", "somma di tutte", "giusto"),
                 "en": ("left out", "kept", "same employer", "sum of all", "correct"),
                 "es": ("excluida", "vale", "mismo empleador", "suma de todas", "correcto")}
        return tuple(
            (f"{w[0]}: {old['id']} ({dd(old)}) · {w[1]}: {new['id']} ({dd(new)}), {w[2]} · "
             f"{w[3]} {eur(every, l)}, {w[4]} {eur(y['lavoro_dipendente'], l)}")
            for l in LANGS for w in [words[l]])

    def point2(r, o):
        a, b = doc(r, "cu-2026-alfa"), doc(r, "cu-2026-beta-2")
        only1 = sum(d["tempo_indeterminato"] or 0 for d in (a, b))
        words = {"it": ("punto 1 (indeterminato)", "punto 2 (determinato)", "solo punto 1"),
                 "en": ("point 1 (open-ended)", "point 2 (fixed-term)", "point 1 only"),
                 "es": ("punto 1 (indefinido)", "punto 2 (temporal)", "solo punto 1")}
        return tuple(
            (f"{w[0]}: Alfa {eur(a['tempo_indeterminato'], l)} · {w[1]}: Beta {eur(b['tempo_determinato'], l)} · "
             f"{w[2]}: {eur(only1, l)}")
            for l in LANGS for w in [words[l]])

    def other_form():
        orig = pdfs.render

        def next_year(cf, doc_id):
            data = orig(cf, doc_id)
            if data is None or doc_id != "cu-2026-alfa":
                return data
            w = PdfWriter(clone_from=io.BytesIO(data))  # the 2026 form with "2027" in the header
            c = w.pages[0].get_contents()
            c.set_data(c.get_data().replace(b"2026", b"2027"))
            w.pages[0].replace_contents(c)
            out = io.BytesIO()
            w.write(out)
            return out.getvalue()

        pdfs.render = next_year
        try:
            return runner(portal, DocumentiHttpConnector, pdfs.LUCIA)()
        finally:
            pdfs.render = orig

    def busy():
        out: list = [None, None]
        start = threading.Barrier(2)
        saved = portal.approve_after_s
        portal.approve_after_s = 0.5
        before = portal.counters["spid_requests"]

        def go(i, make):
            start.wait()
            out[i] = env(make(), pdfs.LUCIA)

        jobs = [threading.Thread(target=go, args=(0, lambda: CassettoHttpConnector(poll_s=0.05))),
                threading.Thread(target=go, args=(1, lambda: DocumentiHttpConnector(poll_s=0.05)))]
        for t in jobs:
            t.start()
        for t in jobs:
            t.join(30)
        portal.approve_after_s = saved
        refused = next(e for e in out if e["status"] == "rate_limited")
        other = next(e for e in out if e is not refused)
        refused["_observed"] = {"other": other["status"], "spid": portal.counters["spid_requests"] - before}
        return refused

    def busy_facts(r, o):
        sent = r["provenance"]["requests_sent"]
        return (f"l'altro lavoro: {o['other']} · richieste inviate da questo: {sent} · notifiche al cliente: {o['spid']}",
                f"the other job: {o['other']} · requests sent by this one: {sent} · notifications to the customer: {o['spid']}",
                f"el otro trabajo: {o['other']} · solicitudes enviadas por este: {sent} · notificaciones al cliente: {o['spid']}")

    def draft(r, o):
        d = doc(r, "730-2026")
        filed = [x["modello"] for x in r["data"]["riepilogo"]["dichiarazioni_730_presentate"]]
        return (f"{d['modello']}: presentato no, protocollo {json.dumps(d['protocollo'])} · 730 presentati: {', '.join(filed)}",
                f"{d['modello']}: filed no, protocollo {json.dumps(d['protocollo'])} · 730s filed: {', '.join(filed)}",
                f"{d['modello']}: presentado no, protocollo {json.dumps(d['protocollo'])} · 730 presentados: {', '.join(filed)}")

    def joint(r, o):
        d = r["data"]["documenti"][0]
        lucia = o["lucia"]

        def line(l):
            if l == "it":
                return (f"richiedente: colonna {d['ruolo']} · reddito complessivo {eur(d['reddito_complessivo'], l)} "
                        f"(la prima colonna, del dichiarante: {eur(lucia, l)})")
            if l == "en":
                return (f"applicant: {EN_WORD[d['ruolo']]} column · total income {eur(d['reddito_complessivo'], l)} "
                        f"(the first column, the declarant's: {eur(lucia, l)})")
            return (f"solicitante: columna {ES_WORD[d['ruolo']]} · ingresos totales {eur(d['reddito_complessivo'], l)} "
                    f"(la primera columna, la del declarante: {eur(lucia, l)})")
        return tuple(line(l) for l in LANGS)

    def sign(r, o):
        lu, ma = doc(r, "730-2025")["esito"], o["marco"]
        w = lambda t, l: t if l == "it" else (EN_WORD if l == "en" else ES_WORD)[t]  # noqa: E731
        return tuple(
            (f"{w('dichiarante', l)}: {w(lu['tipo'], l)} {eur(lu['importo'], l)} · {w('coniuge', l)}: {w(ma['tipo'], l)} {eur(ma['importo'], l)}")
            for l in LANGS)

    def scan(r, o):
        y = r["data"]["riepilogo"]["redditi_da_cu"]["2024"]
        ids = ", ".join(d["id"] for d in r["data"]["riepilogo"]["non_letti"])
        v = json.dumps(y["lavoro_dipendente"])
        return (f"non letti: {ids} · 2024: completo {'sì' if y['completo'] else 'no'}, lavoro dipendente {v}",
                f"not read: {ids} · 2024: complete {'yes' if y['completo'] else 'no'}, employment income {v}",
                f"no leídos: {ids} · 2024: completo {'sí' if y['completo'] else 'no'}, rendimientos del trabajo {v}")

    def order(r, o):
        data = pdfs.render(pdfs.LUCIA, "cu-2026-beta-2")
        text = PdfReader(io.BytesIO(data)).pages[1].extract_text().splitlines()
        label = next(i for i, t in enumerate(text) if "tempo determinato" in t) + 1
        value = next(i for i, t in enumerate(text) if "23.410,00" in t) + 1
        right = doc(r, "cu-2026-beta-2")["tempo_determinato"]
        return (f"testo estratto: etichetta del punto 2 alla riga {label}, importo alla riga {value} · "
                f"letto per posizione: punto 2, {eur(right, 'it')}",
                f"extracted text: point 2's label on line {label}, the amount on line {value} · "
                f"read by position: point 2, {eur(right, 'en')}",
                f"texto extraído: etiqueta del punto 2 en la línea {label}, importe en la línea {value} · "
                f"leído por posición: punto 2, {eur(right, 'es')}")

    docs = runner(portal, DocumentiHttpConnector, pdfs.LUCIA)
    lucia = docs()
    marco = runner(portal, DocumentiHttpConnector, pdfs.MARCO)()
    lucia_first = next(d for d in lucia["data"]["documenti"] if d["id"] == "730-2025")["reddito_complessivo"]
    same = lambda: dict(lucia, _observed={})  # noqa: E731
    return [
        case("cu_two", "documenti", same, "demo_cu", cu_two),
        case("cu_point2", "documenti", same, "demo_cu", point2),
        case("cu_replaced", "documenti", same, "demo_cu", cu_replaced),
        case("cu_other_form", "documenti", other_form, "demo_cu"),
        case("draft_730", "documenti", same, "demo_pdf", draft),
        case("joint", "documenti", lambda: dict(marco, _observed={"lucia": lucia_first}), "demo_pdf", joint),
        case("sign", "documenti", lambda: dict(lucia, _observed={"marco": marco["data"]["documenti"][0]["esito"]}), "demo_pdf", sign),
        case("scan", "documenti", same, "demo_pdf", scan),
        case("order", "documenti", same, "demo_cu", order),
        case("subject_busy", "spid", busy, "demo", busy_facts),
    ]


def redditi_cases(portal: PortalState) -> list[dict]:
    cases: list[dict] = []

    def cas(conn=CassettoHttpConnector, **tweak):
        def run():
            saved = {k: getattr(portal, k) for k in tweak}
            for k, v in tweak.items():
                setattr(portal, k, v)
            before = dict(portal.counters)
            try:
                out = env(conn(), CF)
                out["_observed"] = {k: portal.counters[k] - before[k] for k in before}
                return out
            finally:
                for k, v in saved.items():
                    setattr(portal, k, v)
        return run

    def browser_vs_http():
        h = env(CassettoHttpConnector(), CF)
        b = env(CassettoBrowserConnector(), CF)
        b["_observed"] = {"identical": h["data"] == b["data"], "http_ms": h["provenance"]["duration_ms"]}
        return b

    def years(r, o):
        rows = r["data"]["dichiarazioni"]
        d = next((x for x in rows if x["modello"].startswith("730")), rows[0])
        return (f"{d['modello']}: anno del modello {d['anno_modello']}, anno d'imposta {d['anno_imposta']}",
                f"{d['modello']}: model year {d['anno_modello']}, tax year {d['anno_imposta']}",
                f"{d['modello']}: año del modelo {d['anno_modello']}, año fiscal {d['anno_imposta']}")

    def integrativa(r, o):
        rows = [x for x in r["data"]["dichiarazioni"] if x["anno_imposta"] == 2023]
        eff = next(x for x in rows if x["effective"])
        old = next(x for x in rows if not x["effective"])
        naive = sum(x["reddito_complessivo"] for x in r["data"]["dichiarazioni"])
        right = sum(v["reddito_complessivo"] for v in r["data"]["per_anno_imposta"].values())
        def line(l):
            if l == "it":
                return (f"2023: vale l'integrativa del {eff['data_presentazione']}, {eur(eff['reddito_complessivo'], l)}; "
                        f"l'ordinaria ({eur(old['reddito_complessivo'], l)}) è sostituita · totale cinque anni {eur(right, l)}, "
                        f"non {eur(naive, l)}")
            if l == "en":
                return (f"2023: the integrativa of {eff['data_presentazione']} counts, {eur(eff['reddito_complessivo'], l)}; "
                        f"the original ({eur(old['reddito_complessivo'], l)}) is superseded · five-year total {eur(right, l)}, "
                        f"not {eur(naive, l)}")
            return (f"2023: vale la integrativa del {eff['data_presentazione']}, {eur(eff['reddito_complessivo'], l)}; "
                    f"la ordinaria ({eur(old['reddito_complessivo'], l)}) queda sustituida · total de cinco años {eur(right, l)}, "
                    f"no {eur(naive, l)}")
        return tuple(line(l) for l in LANGS)

    def nulls(r, o):
        v = json.dumps(r["data"]["per_anno_imposta"]["2022"]["imposta_netta"])
        return (f"imposta netta 2022: {v} (non 0,00)", f"2022 net tax: {v} (not 0.00)", f"impuesto neto 2022: {v} (no 0,00)")

    def truncated(r, o):
        m = re.search(r"announced (\d+)\D+?(\d+)", r.get("error") or "")
        return (f"annunciate {m[1]}, ricevute {m[2]}", f"announced {m[1]}, received {m[2]}",
                f"anunciadas {m[1]}, recibidas {m[2]}") if m else None

    n_req = lambda r, o: (f"richieste inviate: {r['provenance']['requests_sent']}",  # noqa: E731
                          f"requests sent: {r['provenance']['requests_sent']}",
                          f"solicitudes enviadas: {r['provenance']['requests_sent']}")
    cases += [
        case("years", "redditi", cas(), "demo", years),
        case("integrativa", "redditi", cas(), "demo", integrativa),
        case("nulls", "redditi", cas(), "demo", nulls),
        case("maintenance", "redditi", cas(maintenance=True), "demo", n_req),
        case("token", "redditi", cas(token_ttl=0.15, slow_ms=100), "demo",
             lambda r, o: (f"permessi richiesti: {o['tokens']} · dichiarazioni lette: {r['data']['count']} su {r['data']['count']}",
                           f"access tokens requested: {o['tokens']} · returns read: {r['data']['count']} of {r['data']['count']}",
                           f"permisos solicitados: {o['tokens']} · declaraciones leídas: {r['data']['count']} de {r['data']['count']}")),
        case("kicked", "redditi", cas(kick_after_page=1, kick_repeats=1), "demo",
             lambda r, o: (f"accessi: {o['logins']} · notifiche al cliente: {o['spid_requests']} · sessioni perse: {o['kicks']} · dichiarazioni lette: {r['data']['count']}",
                           f"logins: {o['logins']} · notifications to the customer: {o['spid_requests']} · sessions lost: {o['kicks']} · returns read: {r['data']['count']}",
                           f"accesos: {o['logins']} · notificaciones al cliente: {o['spid_requests']} · sesiones perdidas: {o['kicks']} · declaraciones leídas: {r['data']['count']}")),
        case("kicked_twice", "redditi", cas(kick_after_page=1, kick_repeats=10), "demo",
             lambda r, o: (f"accessi: {o['logins']}, poi si ferma", f"logins: {o['logins']}, then it stops",
                           f"accesos: {o['logins']}, después se detiene")),
        case("truncated", "redditi", cas(truncate=True), "demo", truncated),
        case("browser", "redditi", browser_vs_http, "demo_browser",
             lambda r, o: (f"{r['data']['count']} dichiarazioni in {r['provenance']['duration_ms']} ms con il browser, "
                           f"{o['http_ms']} ms ripetendo le chiamate · dati identici: {'sì' if o['identical'] else 'NO'}",
                           f"{r['data']['count']} returns in {r['provenance']['duration_ms']} ms with the browser, "
                           f"{o['http_ms']} ms replaying the calls · identical data: {'yes' if o['identical'] else 'NO'}",
                           f"{r['data']['count']} declaraciones en {r['provenance']['duration_ms']} ms con el navegador, "
                           f"{o['http_ms']} ms repitiendo las llamadas · datos idénticos: {'sí' if o['identical'] else 'NO'}")),
    ]
    return cases


# ---- rendering ----------------------------------------------------------------

def e(s) -> str:
    return html.escape(str(s))


def tri(it, en, es, tag="span", cls="") -> str:
    c = f" {cls}" if cls else ""
    return "".join(f'<{tag} class="{l}{c}">{e(t)}</{tag}>' for l, t in zip(LANGS, (it, en, es)))


def render(cases: list[dict]) -> str:
    groups: dict[str, list[dict]] = {}
    for c in cases:
        groups.setdefault(c["group"], []).append(c)

    nav = "".join(
        f'<a href="#g-{g}">{tri(GROUPS[g]["it"][0], GROUPS[g]["en"][0], GROUPS[g]["es"][0])}<span class="count">{len(items)}</span></a>'
        for g, items in groups.items())

    out, n = [], 0
    for g, items in groups.items():
        k = len(items)
        out.append(f'<section id="g-{g}"><div class="group-h"><p class="eyebrow">{tri(f"{k} casi", f"{k} cases", f"{k} casos")}</p><h2>{tri(GROUPS[g]["it"][0], GROUPS[g]["en"][0], GROUPS[g]["es"][0])}</h2>'
                   f'{tri(GROUPS[g]["it"][1], GROUPS[g]["en"][1], GROUPS[g]["es"][1], "p", "group-intro")}</div>')
        for c in items:
            n += 1
            r, it, en, es = c["result"], CASE_TEXT[c["id"]]["it"], CASE_TEXT[c["id"]]["en"], CASE_TEXT[c["id"]]["es"]
            status = r.get("status", "?")
            tone, lab_it, lab_en, lab_es = STATUS.get(status, ("bad", status, status, status))
            reason = f'<code>{e(status)}{" · " + e(r["reason"]) if r.get("reason") else ""}</code>'
            facts = f'<div class="facts">{tri(*c["facts"])}</div>' if c["facts"] else ""
            msgs = ([r["error"]] if r.get("error") else []) + (r.get("warnings") or []) + ((r.get("data") or {}).get("warnings") or [])
            msg_html = ("<ul class='msgs'>" + "".join(f"<li>{e(m)}</li>" for m in msgs) + "</ul>") if msgs else ""
            o_it, o_en, o_es = ORIGIN[c["origin"]]
            out.append(f'''
<article class="case" id="c{n:02d}">
  <div class="case-h"><span class="num">{n:02d}</span><h3>{tri(it["t"], en["t"], es["t"])}</h3></div>
  {tri(it["s"], en["s"], es["s"], "p", "sit")}
  <div class="vs">
    <div class="side wrong">
      <div class="side-lbl">{tri("Lettura ingenua", "Naive reading", "Lectura ingenua")}</div>
      {tri(it["n"], en["n"], es["n"], "p", "claim")}
      <p class="cons"><b>{tri("Conseguenza:", "Consequence:", "Consecuencia:")}</b> {tri(it["c"], en["c"], es["c"])}</p>
    </div>
    <div class="side right">
      <div class="side-lbl">pa-bridge</div>
      {tri(it["d"], en["d"], es["d"], "p", "claim")}
      <div class="result">
        <div class="result-lbl">{tri("Risultato del codice", "Result from the code", "Resultado del código")}</div>
        <div class="result-row"><span class="chip {tone}">{tri(lab_it, lab_en, lab_es)}</span>{reason}</div>
        {facts}
      </div>
    </div>
  </div>
  <details>
    <summary>{tri("Dettaglio tecnico", "Technical detail", "Detalle técnico")} <span class="origin">· {tri(o_it, o_en, o_es)}</span></summary>
    {f'<div class="msgs-lbl">{tri("Messaggi restituiti (in inglese, come li riceve chi integra)", "Messages returned", "Mensajes devueltos (en inglés, tal como los recibe quien integra)")}</div>{msg_html}' if msgs else ""}
    <pre>{e(json.dumps(r, indent=2, ensure_ascii=False))}</pre>
  </details>
</article>''')
        out.append("</section>")
    generated = datetime.now(UTC)
    return PAGE.format(
        nav=nav, cases="".join(out), n=n, bridge=bridge_table(),
        gen_it=generated.strftime("%d/%m/%Y, %H:%M UTC"), gen_en=generated.strftime("%d %b %Y, %H:%M UTC"),
        gen_es=generated.strftime("%d/%m/%Y, %H:%M UTC"))


BRIDGE = [tuple(tuple(cell[l] for l in ("it", "en", "es")) for cell in row) for row in TEXT["bridge"]]  # (Spain, Italy, this repo)


def bridge_table() -> str:
    head = (f"<tr><th>{tri('In Spagna', 'In Spain', 'En España')}</th><th>{tri('In Italia', 'In Italy', 'En Italia')}</th>"
            f"<th>{tri('In questo progetto', 'In this project', 'En este proyecto')}</th></tr>")
    rows = "".join(f"<tr><td>{tri(*a)}</td><td>{tri(*b)}</td><td>{tri(*c)}</td></tr>" for a, b, c in BRIDGE)
    return (f'<div class="bridge"><p class="eyebrow">{tri("Spagna e Italia", "Spain and Italy", "España e Italia")}</p><div class="bridge-h">{tri("Le stesse fonti, in Italia", "The same sources, in Italy", "Las mismas fuentes, en Italia")}</div>'
            f"<table>{head}{rows}</table></div>")


PAGE = """<!doctype html>
<html lang="it" data-lang="it"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>pa-bridge · casi / cases / casos</title>
<link rel="preconnect" href="https://fonts.googleapis.com"><link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600;700&family=Sora:wght@600;700&display=swap" rel="stylesheet">
<script>
(function () {{
  var ok = ["it", "en", "es"], q = new URLSearchParams(location.search).get("lang"), s = localStorage.getItem("pb-lang");
  var l = ok.indexOf(q) >= 0 ? q : ok.indexOf(s) >= 0 ? s : ((navigator.language || "").slice(0, 2) === "it" ? "it" : "en");
  document.documentElement.dataset.lang = l; document.documentElement.lang = l;
}})();
</script>
<style>
:root {{
  --ink:#0b1120; --ink-2:#4a5468; --muted:#7a8396; --line:#e6e9f0; --line-2:#e3e7f0; --soft:#f6f8fc; --card:#fff;
  --g1:#5e8f4a; --g2:#9cc77d; --grad:linear-gradient(120deg,var(--g1),var(--g2));
  --red:#b4412f; --red-bg:#fbf4f3; --red-line:#f1dedb;
  --green:#4f7d3d; --green-bg:#f4f9f0; --green-line:#dcebd2;
  --good:#3f6e2f; --good-bg:#eaf4e2; --warn:#8a5a00; --warn-bg:#fcf1da; --bad:#a3261b; --bad-bg:#fbe7e4;
  --info:#2c4c7a; --info-bg:#e8eef8;
  --shadow:rgba(11,17,32,.22) 0 14px 34px -22px;
  --head:"Sora",system-ui,sans-serif; --body:"Hanken Grotesk",system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;
  --mono:ui-monospace,SFMono-Regular,Menlo,monospace;
}}
* {{ box-sizing:border-box }}
html[data-lang="it"] .en, html[data-lang="it"] .es, html[data-lang="en"] .it, html[data-lang="en"] .es,
html[data-lang="es"] .it, html[data-lang="es"] .en {{ display:none !important }}
body {{ margin:0; background:#fff; color:var(--ink); font:16px/1.6 var(--body); -webkit-font-smoothing:antialiased }}
a {{ color:inherit }}
h1, h2, h3, .brand {{ font-family:var(--head); font-weight:700 }}
.bar {{ position:sticky; top:0; z-index:5; background:rgba(255,255,255,.92); backdrop-filter:blur(10px); border-bottom:1px solid var(--line) }}
.bar-in {{ max-width:1100px; margin:0 auto; padding:12px 24px; display:flex; align-items:center; gap:22px }}
.brand {{ font-size:19px; letter-spacing:-.03em; white-space:nowrap }}
.brand .g {{ background:var(--grad); -webkit-background-clip:text; background-clip:text; color:transparent }}
.nav {{ display:flex; gap:0; flex-wrap:nowrap; flex:1; min-width:0; overflow-x:auto; scrollbar-width:none;
  -webkit-mask-image:linear-gradient(90deg,#000 88%,transparent); mask-image:linear-gradient(90deg,#000 88%,transparent) }}
.nav a {{ white-space:nowrap }}
.nav a {{ text-decoration:none; font-size:13.5px; font-weight:500; color:var(--ink-2); padding:6px 10px; border-radius:10px }}
.nav a:hover {{ background:var(--soft); color:var(--ink) }}
.count {{ font-size:11.5px; color:var(--g1); font-weight:700; margin-left:5px }}
.lang {{ display:flex; gap:2px; padding:3px; border:1px solid var(--line-2); border-radius:999px; background:#fff }}
.lang button {{ border:0; background:none; font:600 12.5px/1 var(--body); padding:7px 10px; border-radius:999px; cursor:pointer; color:var(--muted) }}
html[data-lang="it"] .lang [data-l="it"], html[data-lang="en"] .lang [data-l="en"], html[data-lang="es"] .lang [data-l="es"] {{ background:var(--ink); color:#fff }}
.hero {{ position:relative; overflow:hidden; padding:84px 24px 64px; text-align:center }}
.deco {{ position:absolute; border-radius:50%; pointer-events:none }}
.d1 {{ width:340px; height:340px; left:-120px; top:-110px; background:radial-gradient(circle at 60% 60%,#e3efd9,#f3f8ee 70%) }}
.d2 {{ width:300px; height:300px; right:-90px; top:40px; border:1.5px solid #e3efd9 }}
.d3 {{ width:420px; height:420px; right:6%; bottom:-260px; background:radial-gradient(circle,#eef6e8,rgba(255,255,255,0) 70%) }}
.hero-in {{ position:relative; max-width:900px; margin:0 auto }}
.pill {{ display:inline-flex; align-items:center; gap:8px; margin:0 0 26px; padding:6px 14px; border:1px solid var(--line-2);
  border-radius:999px; background:var(--soft); font-size:13px; font-weight:600; color:var(--ink-2) }}
.pill i {{ width:8px; height:8px; border-radius:50%; background:var(--g2); box-shadow:0 0 0 3px #e3efd9 }}
.hero h1 {{ font-size:clamp(34px,5.4vw,60px); line-height:1.08; letter-spacing:-.025em; margin:0 auto 26px; max-width:860px }}
.grad {{ background:var(--grad); -webkit-background-clip:text; background-clip:text; color:transparent }}
.lead {{ font-size:18px; color:var(--ink-2); max-width:700px; margin:0 auto 14px }}
.lead b {{ color:var(--ink); font-weight:600 }}
.howto {{ display:grid; grid-template-columns:repeat(3,1fr); gap:16px; margin:44px 0 0; text-align:left }}
.how {{ background:var(--card); border:1px solid var(--line); border-radius:18px; padding:22px 22px 20px; box-shadow:var(--shadow);
  font-size:14.5px; color:var(--ink-2) }}
.how b {{ display:flex; align-items:center; gap:8px; color:var(--ink); font:700 15px/1.3 var(--head); margin-bottom:6px }}
.how b::before {{ content:""; width:10px; height:10px; border-radius:3px; flex:none }}
.how.wrong b::before {{ background:var(--red) }} .how.right b::before {{ background:var(--grad) }} .how.code b::before {{ background:var(--ink) }}
.band {{ background:var(--soft); border-top:1px solid var(--line); border-bottom:1px solid var(--line); padding:56px 24px }}
.band-in {{ max-width:1100px; margin:0 auto }}
.eyebrow {{ font-size:13px; font-weight:700; letter-spacing:.12em; text-transform:uppercase; color:var(--g1); margin:0 0 10px }}
.bridge {{ background:var(--card); border:1px solid var(--line); border-radius:18px; padding:22px 24px; box-shadow:var(--shadow) }}
.bridge-h {{ font:700 22px/1.2 var(--head); letter-spacing:-.02em; margin:0 0 14px }}
.bridge table {{ width:100%; border-collapse:collapse; font-size:14.5px }}
.bridge th {{ text-align:left; font-size:12px; text-transform:uppercase; letter-spacing:.1em; color:var(--muted); font-weight:700; padding:6px 14px 8px 0 }}
.bridge td {{ padding:10px 14px 10px 0; border-top:1px solid var(--line); vertical-align:top; color:var(--ink-2) }}
.bridge td:first-child {{ color:var(--ink); font-weight:600 }}
.bridge td:last-child {{ color:var(--g1); font-weight:500 }}
.fine {{ font-size:13.5px; color:var(--muted); margin:18px 0 0; max-width:780px }}
main {{ max-width:1100px; margin:0 auto; padding:0 24px 96px }}
section {{ scroll-margin-top:70px }}
.group-h {{ margin:72px 0 22px; max-width:760px }}
.group-h h2 {{ font-size:clamp(26px,3.2vw,36px); line-height:1.12; letter-spacing:-.025em; margin:0 0 10px }}
.group-intro {{ margin:0; color:var(--ink-2); font-size:16.5px }}
.case {{ background:var(--card); border:1px solid var(--line); border-radius:18px; padding:26px 26px 20px; margin:0 0 18px;
  box-shadow:var(--shadow); scroll-margin-top:70px }}
.case-h {{ display:flex; align-items:center; gap:14px }}
.num {{ flex:none; width:38px; height:38px; display:grid; place-items:center; border:1px solid var(--line-2); border-radius:11px;
  background:#fff; font:700 13px/1 var(--head); color:var(--g1) }}
h3 {{ margin:0; font-size:19px; line-height:1.3; letter-spacing:-.015em }}
.sit {{ margin:10px 0 20px 52px; color:var(--ink-2) }}
.vs {{ display:grid; grid-template-columns:1fr 1fr; gap:14px }}
.side {{ border-radius:14px; padding:16px 18px }}
.wrong {{ background:var(--red-bg); border:1px solid var(--red-line) }}
.right {{ background:var(--green-bg); border:1px solid var(--green-line) }}
.side-lbl {{ font-size:12px; font-weight:700; letter-spacing:.1em; text-transform:uppercase; margin-bottom:6px }}
.wrong .side-lbl {{ color:var(--red) }} .right .side-lbl {{ color:var(--green) }}
.wrong .side-lbl::before {{ content:"\\2717  " }} .right .side-lbl::before {{ content:"\\2713  " }}
.claim {{ margin:0 0 8px; font-weight:500; color:var(--ink) }}
.cons {{ margin:0; font-size:14.5px; color:#6b2c22 }}
.result {{ margin-top:14px; padding-top:12px; border-top:1px dashed var(--green-line) }}
.result-lbl {{ font-size:11.5px; font-weight:700; color:var(--muted); text-transform:uppercase; letter-spacing:.1em; margin-bottom:7px }}
.result-row {{ display:flex; align-items:center; gap:8px; flex-wrap:wrap }}
.result-row code {{ font:12px var(--mono); color:var(--muted) }}
.chip {{ display:inline-block; font-weight:700; font-size:12.5px; padding:4px 10px; border-radius:999px }}
.good {{ color:var(--good); background:var(--good-bg) }} .warn {{ color:var(--warn); background:var(--warn-bg) }}
.bad {{ color:var(--bad); background:var(--bad-bg) }} .info {{ color:var(--info); background:var(--info-bg) }}
.facts {{ margin-top:9px; font:13px/1.55 var(--mono); color:var(--ink) }}
details {{ margin:16px 0 0 }}
summary {{ cursor:pointer; font-size:13.5px; font-weight:600; color:var(--muted) }}
summary:hover {{ color:var(--ink) }}
.origin {{ font-weight:400 }}
.msgs-lbl {{ font-size:12.5px; color:var(--muted); margin:12px 0 4px }}
.msgs {{ margin:0 0 10px; padding-left:18px; font-size:13.5px; color:var(--ink-2) }}
pre {{ background:var(--soft); border:1px solid var(--line); border-radius:12px; padding:14px; overflow:auto; font:12px/1.5 var(--mono); max-height:380px }}
footer {{ background:var(--ink); color:#c5cbd8; font-size:14px }}
.foot-in {{ max-width:1100px; margin:0 auto; padding:40px 24px 48px }}
footer code {{ font:13px var(--mono); color:#fff; background:rgba(255,255,255,.08); padding:2px 6px; border-radius:6px }}
@media (max-width:820px) {{
  .vs, .howto {{ grid-template-columns:1fr }} .sit {{ margin-left:0 }} .nav {{ display:none }}
  .case {{ padding:20px 16px 16px }} .hero {{ padding:56px 20px 44px }}
}}
</style></head>
<body>
<div class="bar"><div class="bar-in">
  <span class="brand">pa<span class="g">-bridge</span></span>
  <nav class="nav">{nav}</nav>
  <div class="lang" role="group" aria-label="Lingua / Language / Idioma">
    <button data-l="it" type="button">IT</button><button data-l="en" type="button">EN</button><button data-l="es" type="button">ES</button>
  </div>
</div></div>

<header class="hero">
  <div class="deco d1"></div><div class="deco d2"></div><div class="deco d3"></div>
  <div class="hero-in">
  <p class="pill"><i></i><span class="it">Catalogo dei casi · {n}</span><span class="en">Casebook · {n} cases</span><span class="es">Catálogo de casos · {n}</span></p>
  <h1><span class="it">Risposte corrette che portano a un <span class="grad">prestito sbagliato</span></span><span class="en">Correct answers that lead to the <span class="grad">wrong loan</span></span><span class="es">Respuestas correctas que llevan a un <span class="grad">préstamo equivocado</span></span></h1>
  <p class="lead it">Prima di concedere un prestito, la banca chiede al cliente i documenti fiscali: dichiarazioni dei redditi e
    Certificazione Unica. Il cliente entra con SPID e dà il consenso. <b>pa-bridge</b> scarica i documenti e li trasforma in dati
    che puoi verificare, insieme a due controlli pubblici: partita IVA e catasto.</p>
  <p class="lead en">Before granting a loan, the lender asks the customer for their tax documents: tax returns and the Certificazione
    Unica (employer income statement). The customer logs in with SPID and consents. <b>pa-bridge</b> downloads the documents and turns
    them into data you can check, plus two public lookups: VAT number and land registry.</p>
  <p class="lead es">Antes de conceder un préstamo, el banco pide al cliente sus documentos fiscales: declaraciones de la renta y la
    Certificazione Unica (certificado de retenciones del empleador). El cliente entra con SPID (el Cl@ve italiano) y da su consentimiento.
    <b>pa-bridge</b> descarga los documentos y los convierte en datos que puedes comprobar, junto con dos consultas públicas: partita IVA y catastro.</p>
  <p class="lead it">Qui trovi <b>{n} casi</b>. In ognuno la fonte dà la risposta giusta e un sistema che la prende alla lettera decide male.</p>
  <p class="lead en">You'll find <b>{n} cases</b> here. In each one the source gives the right answer, and a system that takes it at face value makes the wrong call.</p>
  <p class="lead es">Aquí tienes <b>{n} casos</b>. En cada uno la fuente da la respuesta correcta y un sistema que la toma al pie de la letra decide mal.</p>
  <div class="howto">
    <div class="how wrong"><b><span class="it">Lettura ingenua</span><span class="en">Naive reading</span><span class="es">Lectura ingenua</span></b>
      <span class="it">La conclusione di un sistema che prende la risposta alla lettera, e quanto costa alla banca.</span>
      <span class="en">The conclusion a system reaches when it takes the answer at face value, and what that costs the bank.</span>
      <span class="es">La conclusión de un sistema que toma la respuesta al pie de la letra, y lo que le cuesta al banco.</span></div>
    <div class="how right"><b>pa-bridge</b>
      <span class="it">Riconosce il caso e lo scrive nella risposta.</span>
      <span class="en">It recognises the case and says so in the response.</span>
      <span class="es">Reconoce el caso y lo indica en la respuesta.</span></div>
    <div class="how code"><b><span class="it">Risultato del codice</span><span class="en">Result from the code</span><span class="es">Resultado del código</span></b>
      <span class="it">Lo script che genera questa pagina esegue il codice e riporta quello che restituisce.</span>
      <span class="en">The script that builds this page runs the code and prints what it returns.</span>
      <span class="es">El script que genera esta página ejecuta el código y muestra lo que devuelve.</span></div>
  </div>
  </div>
</header>

<div class="band"><div class="band-in">
  {bridge}
  <p class="fine it">Le spiegazioni sono scritte a mano, i risultati vengono dal codice. Sotto ogni caso, «Dettaglio tecnico» mostra
    la provenienza del dato e la risposta completa. Generata il {gen_it}.</p>
  <p class="fine en">The explanations are hand-written and the results come from the code. Under each case, "Technical detail" shows
    where the data came from and the full response. Generated {gen_en}.</p>
  <p class="fine es">Las explicaciones están escritas a mano y los resultados salen del código. Debajo de cada caso, «Detalle técnico»
    muestra de dónde viene el dato y la respuesta completa. Generada el {gen_es}.</p>
</div></div>

<main>{cases}</main>

<footer><div class="foot-in">
  <span class="it">pa-bridge, Python. Per rigenerare questa pagina: <code>uv run --extra browser python scripts/casebook.py</code></span>
  <span class="en">pa-bridge, Python. To rebuild this page: <code>uv run --extra browser python scripts/casebook.py</code></span>
  <span class="es">pa-bridge, Python. Para regenerar esta página: <code>uv run --extra browser python scripts/casebook.py</code></span>
</div></footer>
<script>
document.querySelectorAll(".lang button").forEach(function (b) {{
  b.addEventListener("click", function () {{
    var l = b.dataset.l; document.documentElement.dataset.lang = l; document.documentElement.lang = l;
    localStorage.setItem("pb-lang", l);
  }});
}});
</script>
</body></html>
"""


def main() -> None:
    state = PortalState(seed=7)
    state.approve_after_s = 0  # the simulated customer approves at once, except in the SPID cases
    srv = serve(port=0, state=state)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    os.environ["PF_BASE_URL"] = f"http://127.0.0.1:{srv.server_address[1]}"
    try:
        cases = build_cases(state)
    finally:
        srv.shutdown()
    missing = [c["id"] for c in cases if c["id"] not in CASE_TEXT]
    if missing:
        raise SystemExit(f"no text for cases: {missing}")
    out = ROOT / "docs" / "casebook.html"
    out.parent.mkdir(exist_ok=True)
    out.write_text(render(cases), encoding="utf-8")
    print(out)


if __name__ == "__main__":
    main()
