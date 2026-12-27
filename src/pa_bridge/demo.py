"""The whole thing in one command, on fake data:   uv run python -m pa_bridge.demo

Starts the local demo portal, asks for Lucia Neri's tax documents with her
(simulated) SPID consent, reads them, and prints what a lender gets.

  --phone   you approve the SPID request yourself, on the simulated phone page
  --json    print the whole envelope instead of the summary

Everything is invented: the people, the employers, the amounts. The CU are the
official 2026 form with that data printed in; every page of the 730 says it's a
fac-simile.
"""

from __future__ import annotations

import argparse
import os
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


def summary(env: Envelope, spid_requests: int) -> list[str]:
    if env.status != "ok":
        return [f"status: {env.status}  reason: {env.reason}", f"error: {env.error}"]
    r = env.data["riepilogo"]
    docs = env.data["documenti"]
    kinds = {k: sum(1 for d in docs if d.get("tipo") == k) for k in ("CU", "730")}
    out = [
        f"customer   Lucia Neri ({pdfs.LUCIA}), invented",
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
        print("\n".join(summary(env, spid)))
    return 0 if env.status == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
