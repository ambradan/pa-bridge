"""The whole thing in one command, on fake data:   uv run python -m pa_bridge.demo

Starts the local demo portal, asks for an invented customer's tax documents with their
(simulated) SPID consent, reads them, and prints what a lender gets.

  --phone   you approve the SPID request yourself, on the simulated phone page
  --json    print the whole envelope instead of the summary
  --it      print the summary in Italian

Everything is invented: the people, the employers, the amounts. The CU are the
official 2026 form with that data printed in; every page of the 730 says it's a
fac-simile.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import threading

from .connectors import run_connector
from .connectors.documenti_http import DocumentiHttpConnector
from .demo_portal import pdfs
from .demo_portal.server import serve
from .envelope import Envelope


def start_portal(customer: str = "approve", port: int = 0):
    srv = serve(port=port)
    srv.state.customer = customer
    srv.state.approve_after_s = 1.0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    host, real_port = srv.server_address[:2]
    os.environ["PF_BASE_URL"] = f"http://{host}:{real_port}"
    return srv


RESULT = {"credito": "refund", "debito": "tax due", "nullo": "nil"}


def eur(v: float | None) -> str:
    return "unknown" if v is None else f"€ {v:,.2f}"


RESULT_IT = {"credito": "rimborso", "debito": "da versare", "nullo": "zero"}
ROLE_IT = {"dichiarante": "del dichiarante", "coniuge": "del coniuge"}
# The connector writes its warnings in English. --it translates the known ones;
# anything unknown is printed as it is, in English, never dropped.
IT_TEXT = [
    (r"^(\S+): (\d+) CU from (.+) with the same date; that year's income is unknown$",
     r"\1: \2 CU di \3 con la stessa data; il reddito dell'anno è sconosciuto"),
    (r"^(\S+): (\S+) also certifies (.+); lavoro_dipendente counts points 1 and 2 only$",
     r"\1: \2 certifica anche \3; il lavoro dipendente conta solo i punti 1 e 2"),
    (r"^(\S+): (\S+) has data in boxes not read here \((.+)\)$",
     r"\1: \2 ha dati in riquadri che qui non si leggono (\3)"),
    (r"^(\S+): (\S+) has no text layer; that year's income is unknown, not partial$",
     r"\1: \2 è una scansione senza testo; il reddito dell'anno è sconosciuto, non parziale"),
    (r"^(\S+): (\d+) employers; income is the sum of their CU$",
     r"\1: \2 datori di lavoro; il reddito è la somma delle loro CU"),
    (r"^(\S+): (\d+) days of employment; the income covers part of the year$",
     r"\1: \2 giorni di lavoro; il reddito copre solo una parte dell'anno"),
    (r"^(\S+): (\d+) days over all CU: jobs overlapped, days are not additive$",
     r"\1: \2 giorni sommando le CU: i lavori si sovrappongono, i giorni non si sommano"),
    (r"^(\S+): precompilato never sent; not a tax return, its numbers are a proposal$",
     r"\1: precompilato mai inviato; non è una dichiarazione, i suoi numeri sono una proposta"),
    (r"^(\S+): joint return; figures are the (\S+)'s column only$",
     lambda m: f"{m[1]}: dichiarazione congiunta; i numeri sono solo la colonna {ROLE_IT.get(m[2], m[2])}"),
    (r"^same employer and year, issued earlier \((.+)\): the later one \((.+)\) is taken as its correction$",
     r"stesso datore e stesso anno, emessa prima (\1): quella del \2 vale come sua correzione"),
    (r"^same employer, year and date as another CU: can't tell which is valid$",
     "stesso datore, anno e data di un'altra CU: non si sa quale valga"),
    (r"^(\S+): left out, (.+)$", r"\1: esclusa, \2"),
]


def to_it(text: str) -> str:
    for pattern, repl in IT_TEXT:
        out, n = re.subn(pattern, repl, text)
        if n:
            return out
    return text


def eur_it(v: float | None) -> str:
    if v is None:
        return "sconosciuto"
    return "€ " + f"{v:,.2f}".replace(",", "_").replace(".", ",").replace("_", ".")


def summary_it(env: Envelope, spid_requests: int) -> list[str]:
    if env.status != "ok":
        return [f"esito: {env.status}  motivo: {env.reason}", f"errore: {env.error}"]
    r = env.data["riepilogo"]
    docs = env.data["documenti"]
    kinds = {k: sum(1 for d in docs if d.get("tipo") == k) for k in ("CU", "730")}
    req = "richiesta inviata" if spid_requests == 1 else "richieste inviate"
    out = [
        f"cliente     codice fiscale {pdfs.LUCIA}, persona inventata",
        f"SPID        {spid_requests} {req} al telefono del cliente, approvata",
        f"documenti   {len(docs)} scaricati: {kinds['CU']} CU (modulo ufficiale 2026), "
        f"{kinds['730']} modello 730, {len(r['non_letti'])} scansionato",
        "",
        "reddito dalle CU",
    ]
    for year, y in r["redditi_da_cu"].items():
        line = f"  {year}  {eur_it(y['lavoro_dipendente']):>12}"
        if y["completo"]:
            line += f"   {len(y['cu_considerate'])} CU, {y['giorni_lavoro_dipendente']} giorni"
        else:
            line += "   incompleto: " + ", ".join(d["id"] for d in r["non_letti"] if str(d["anno"]) == year) + " non si legge"
        out.append(line)
        for e in y["cu_escluse"]:
            out.append(f"        esclusa {e['id']}: {to_it(e['motivo'])}")
    out.append("")
    for d in r["dichiarazioni_730_presentate"]:
        esito = d["esito"] or {}
        out.append(f"730 presentato  {d['modello']} ({d['ruolo']})  reddito complessivo {eur_it(d['reddito_complessivo'])}  "
                   f"esito: {RESULT_IT.get(esito.get('tipo'), '?')} {eur_it(esito.get('importo'))}")
    for d in r["730_non_presentati"]:
        out.append(f"non presentato  {d['modello']}: proposta precompilata, mai inviata")
    out.append("")
    out += [f"avviso      {to_it(w)}" for w in env.warnings if "CU left out" not in w]
    return out


def summary(env: Envelope, spid_requests: int) -> list[str]:
    if env.status != "ok":
        return [f"status: {env.status}  reason: {env.reason}", f"error: {env.error}"]
    r = env.data["riepilogo"]
    docs = env.data["documenti"]
    kinds = {k: sum(1 for d in docs if d.get("tipo") == k) for k in ("CU", "730")}
    out = [
        f"customer   codice fiscale {pdfs.LUCIA}, invented person",
        f"SPID       {spid_requests} request sent to the customer's phone, approved",
        f"documents  {len(docs)} downloaded: {kinds['CU']} CU (official 2026 form), "
        f"{kinds['730']} modello 730, {len(r['non_letti'])} scanned",
        "",
        "income from CU",
    ]
    for year, y in r["redditi_da_cu"].items():
        line = f"  {year}  {eur(y['lavoro_dipendente']):>12}"
        if y["completo"]:
            line += f"   {len(y['cu_considerate'])} CU, {y['giorni_lavoro_dipendente']} days"
        else:
            line += "   incomplete: " + ", ".join(d["id"] for d in r["non_letti"] if str(d["anno"]) == year) + " can't be read"
        out.append(line)
        for e in y["cu_escluse"]:
            out.append(f"        left out {e['id']}: {e['motivo']}")
    out.append("")
    for d in r["dichiarazioni_730_presentate"]:
        esito = d["esito"] or {}
        out.append(f"730 filed  {d['modello']} ({d['ruolo']})  total income {eur(d['reddito_complessivo'])}  "
                   f"result: {RESULT.get(esito.get('tipo'), '?')} {eur(esito.get('importo'))}")
    for d in r["730_non_presentati"]:
        out.append(f"not filed  {d['modello']}: precompilato proposal, never sent")
    out.append("")
    out += [f"warning    {w}" for w in env.warnings if "CU left out" not in w]  # already listed under the year
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m pa_bridge.demo", description=__doc__.splitlines()[0])
    ap.add_argument("--phone", action="store_true", help="approve the SPID request yourself")
    ap.add_argument("--json", action="store_true", help="print the whole envelope")
    ap.add_argument("--it", action="store_true", help="print the summary in Italian")
    args = ap.parse_args(argv)
    srv = start_portal("manual" if args.phone else "approve")
    if args.phone:
        print(f"Open {os.environ['PF_BASE_URL']}/idp/app?cf={pdfs.LUCIA} (the customer's phone), "
              "reload until the request shows up, and press Autorizza. Waiting up to 2 minutes...", file=sys.stderr)
    env = run_connector(DocumentiHttpConnector(consent_timeout_s=120 if args.phone else 20, poll_s=0.5), pdfs.LUCIA)
    spid = srv.state.counters["spid_requests"]
    srv.shutdown()
    if args.json:
        print(env.to_json(indent=2))
    else:
        print("\n".join((summary_it if args.it else summary)(env, spid)))
    return 0 if env.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
