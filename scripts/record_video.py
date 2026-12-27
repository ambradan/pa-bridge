"""Record a walkthrough video (WebM, 1280x720) of pa-bridge running for real.

    PW_CHANNEL=chrome uv run --extra browser python scripts/record_video.py --lang it [out.webm]

Made to be watched without sound: the captions say what is on screen and why it
matters. In order: the problem, the idea, the demo started from a terminal, the
SPID request approved on the simulated phone, what the lender gets, what the
code caught on its own, the CU read box by box, the casebook page, why it's
worth having. Nothing is mocked up: the connector runs against the local
portal, the terminal shows `python -m pa_bridge.demo` output, and every number
on screen comes from the run.

The run checks what it shows and writes no video if a check fails.
Needs `pdftoppm` (poppler) for the CU scene.
"""

from __future__ import annotations

import argparse
import base64
import html
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import Page, sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pa_bridge.connectors import run_connector  # noqa: E402
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector  # noqa: E402
from pa_bridge.demo import eur, eur_it, start_portal, summary, summary_it  # noqa: E402
from pa_bridge.demo_portal import pdfs  # noqa: E402

TEXT = {
    "it": {
        "problem_step": "Il problema",
        "problem_h1": "Per un prestito, la banca ti chiede<br>i documenti dei redditi.",
        "problem_items": ["Li scarichi dal sito dell'Agenzia delle Entrate.",
                          "Li mandi alla banca per mail.",
                          "Qualcuno li legge e ricopia i numeri a mano."],
        "idea_step": "L'idea",
        "idea_h1": "Il cliente approva dal telefono, con SPID.<br>Il codice scarica i documenti e li <span class='g'>legge</span>.",
        "idea_lead": "Il portale è simulato, persone e importi sono inventati. Il codice è quello del repo.",
        "cmd": "$ uv run python -m pa_bridge.demo --phone --it",
        "narr_sent": "Richiesta SPID inviata al telefono del cliente, una volta sola: un secondo invio gli farebbe arrivare un'altra notifica.",
        "narr_wait": "In attesa della risposta. Nessun altro invio…",
        "approved": "approvata ✓",
        "cap1": "La banca chiede i documenti dei redditi del cliente.",
        "cap2": "Sul telefono del cliente arriva la richiesta SPID. Tocca «Autorizza».",
        "cap3": "{t} la banca ha i redditi del cliente, anno per anno.",
        "secs": lambda t: "In meno di un secondo" if t < 1 else f"In {round(t)} second{'o' if round(t) == 1 else 'i'}",
        "cap4": "Quattro punti in cui una lettura ingenua darebbe numeri sbagliati.",
        "traps_title": "Riconosciuti in questi documenti",
        "trap_sum": "{y}: {n} datori di lavoro. Somma le loro CU: {v}.",
        "trap_fix": "Una CU corregge un'altra uscita prima: tiene solo la più recente.",
        "trap_scan": "{y}: una CU è una scansione e non si legge. Reddito dell'anno: «sconosciuto».",
        "trap_draft": "{m} precompilato e mai inviato: lo segnala a parte.",
        "cu_step": "la CU: la certificazione dei redditi che rilascia il datore di lavoro",
        "cap5": "Legge il modulo ufficiale per riquadri: il contratto a termine sta nel punto 2.",
        "cap6": "38 casi come questi, ognuno eseguito dal codice. In italiano, inglese e spagnolo.",
        "page_lang": "it", "page_other": "es",
        "why_step": "Perché serve",
        "why_h1": "Numeri letti dal documento,<br>senza <span class='g'>ricopiarli a mano</span>.",
        "why_lead": "Documenti della PA letti con il consenso del cliente. Python, Playwright, flusso HTTP ricostruito.",
        "money": eur_it, "summary": summary_it,
    },
    "en": {
        "problem_step": "The problem",
        "problem_h1": "For a loan, the bank asks<br>for your tax documents.",
        "problem_items": ["You download them from the Agenzia delle Entrate website.",
                          "You email them to the bank.",
                          "Someone reads them and types the numbers in by hand."],
        "idea_step": "The idea",
        "idea_h1": "The customer approves on their phone, with SPID.<br>The code downloads the documents and <span class='g'>reads</span> them.",
        "idea_lead": "The portal is simulated, people and amounts are invented. The code is the one in the repo.",
        "cmd": "$ uv run python -m pa_bridge.demo --phone",
        "narr_sent": "SPID request sent to the customer's phone, once: a second send would mean another notification.",
        "narr_wait": "Waiting for the answer. Nothing else sent…",
        "approved": "approved ✓",
        "cap1": "The bank asks for the customer's income documents.",
        "cap2": "A SPID request reaches the customer's phone. They tap «Autorizza».",
        "cap3": "{t} the bank has the customer's income, year by year.",
        "secs": lambda t: "In under a second" if t < 1 else f"In {round(t)} second{'' if round(t) == 1 else 's'}",
        "cap4": "Four places where a naive reading would get the numbers wrong.",
        "traps_title": "Found in these documents",
        "trap_sum": "{y}: {n} employers. It adds up their CU: {v}.",
        "trap_fix": "One CU corrects an earlier one: it keeps only the latest.",
        "trap_scan": "{y}: one CU is a scan and can't be read. Income for the year: “unknown”.",
        "trap_draft": "{m} pre-filled and never sent: listed apart.",
        "cu_step": "the CU: the income statement the employer issues",
        "cap5": "It reads the official form box by box and finds fixed-term income in point 2.",
        "cap6": "38 cases like these, each one run by the code. In Italian, English and Spanish.",
        "page_lang": "en", "page_other": "es",
        "why_step": "Why it matters",
        "why_h1": "Numbers read from the document,<br>with no <span class='g'>retyping by hand</span>.",
        "why_lead": "Italian public-administration documents, read with the customer's consent. "
                    "Python, Playwright, a reverse-engineered HTTP flow.",
        "money": eur, "summary": summary,
    },
}
HEADLINE = {"it": "Risposte corrette", "en": "Correct answers", "es": "Respuestas correctas"}

W, H = 1280, 720
FONTS = "https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;600;700&family=Sora:wght@600;700&display=block"
CSS = """
*{box-sizing:border-box} body{margin:0;width:1280px;height:720px;overflow:hidden;color:#0b1120;
font:17px/1.5 "Hanken Grotesk",system-ui,sans-serif;background:radial-gradient(circle at 0 0,#e3efd9 0,#f3f8ee 170px,#fff 171px)}
h1{font:700 50px/1.14 "Sora",system-ui,sans-serif;letter-spacing:-.025em;margin:0 0 22px}
.g{background:linear-gradient(120deg,#5e8f4a,#9cc77d);-webkit-background-clip:text;background-clip:text;color:transparent}
.step{font-size:15px;font-weight:700;letter-spacing:.12em;text-transform:uppercase;color:#5e8f4a;margin-bottom:12px}
.step.big{font:700 60px/1.05 "Sora",system-ui,sans-serif;letter-spacing:-.01em;text-transform:none;margin-bottom:26px}
.center{height:720px;display:flex;flex-direction:column;justify-content:center;padding:0 110px}
.lead{font-size:23px;line-height:1.45;color:#4a5468;max-width:960px;margin:0}
.items{display:flex;flex-direction:column;gap:14px;margin-top:6px}
.items div{display:flex;gap:16px;align-items:center;font:600 24px/1.3 "Sora",system-ui,sans-serif;letter-spacing:-.01em;
opacity:0;transform:translateY(8px);transition:opacity .5s,transform .5s}
.items div.on{opacity:1;transform:none}
.items b{flex:none;width:40px;height:40px;border-radius:12px;display:grid;place-items:center;font-size:16px;
background:#fbf4f3;border:1px solid #f1dedb;color:#b4412f}
.stage{display:flex;gap:28px;align-items:center;height:610px;padding:34px 48px 0}
.term{flex:1;min-width:0;height:540px;background:#0b1120;border-radius:16px;padding:16px 18px;color:#e7ecf5;
font:13.5px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace;overflow:hidden;box-shadow:rgba(11,17,32,.3) 0 24px 50px -28px}
.term .bar{display:flex;gap:7px;margin-bottom:12px}.term .bar i{width:11px;height:11px;border-radius:50%;background:#2a3346}
.term .p{color:#9cc77d}.term .dim{color:#8a93a6}.term .ok{color:#9cc77d}
.term pre{margin:0;white-space:pre-wrap;font:inherit}
.side{width:310px;height:540px;flex:none;display:flex;align-items:center;justify-content:center}
.phone{width:300px;height:540px;border:11px solid #0b1120;border-radius:38px;background:#fff;overflow:hidden;
box-shadow:rgba(11,17,32,.28) 0 24px 50px -26px}
iframe{width:100%;height:100%;border:0}
.traps{width:400px;background:#fff;border:1px solid #e6e9f0;border-radius:18px;padding:22px 22px 10px;
box-shadow:rgba(11,17,32,.22) 0 14px 34px -22px}
.traps h3{font:700 20px/1.2 "Sora",system-ui,sans-serif;margin:0 0 14px;letter-spacing:-.01em}
.traps div{display:flex;gap:12px;font-size:17px;line-height:1.4;padding:10px 0;border-top:1px solid #eef0f5;
opacity:0;transition:opacity .5s}
.traps div.on{opacity:1}
.traps b{flex:none;width:24px;height:24px;border-radius:8px;background:#eaf4e2;color:#3f6e2f;display:grid;place-items:center;font-size:13px}
.cap{position:fixed;left:48px;right:48px;bottom:18px;min-height:64px;display:flex;align-items:center;gap:14px;z-index:9999;
font:600 24px/1.3 "Sora",system-ui,sans-serif;letter-spacing:-.01em;color:#0b1120;background:rgba(255,255,255,.94);
border-radius:14px;padding:8px 14px}
.cap .n{flex:none;width:38px;height:38px;border-radius:11px;border:1px solid #e3e7f0;display:grid;place-items:center;
font-size:15px;color:#5e8f4a;background:#fff}
img.cu{width:1060px;border:1px solid #e6e9f0;border-radius:14px;box-shadow:rgba(11,17,32,.22) 0 14px 34px -22px}
.json{margin-top:16px;background:#0b1120;color:#e7ecf5;border-radius:14px;padding:14px 18px;font:15px/1.6 ui-monospace,monospace;width:1060px}
.json b{color:#9cc77d;font-weight:400} .json mark{background:#9cc77d;color:#0b1120;border-radius:4px;padding:0 4px}
.links{font:600 24px/1.7 "Sora",system-ui,sans-serif;margin-top:26px}
"""
CURSOR_JS = """
(() => {
  if (document.getElementById('pb-cursor')) return;
  const c = document.createElement('div'); c.id = 'pb-cursor';
  c.style.cssText = 'position:fixed;left:640px;top:360px;width:24px;height:24px;margin:-12px 0 0 -12px;border-radius:50%;' +
    'background:rgba(94,143,74,.35);border:2px solid #5e8f4a;z-index:99999;pointer-events:none;' +
    'transition:left .9s cubic-bezier(.4,0,.2,1),top .9s cubic-bezier(.4,0,.2,1),transform .15s';
  document.documentElement.appendChild(c);
})()
"""
CAPTION_JS = """([n, t, css]) => {
  let c = document.querySelector('.cap');
  if (!c) {
    if (css) { const s = document.createElement('style'); s.textContent = css; document.head.appendChild(s); }
    c = document.createElement('div'); c.className = 'cap';
    c.innerHTML = "<span class='n'></span><span class='t'></span>"; document.body.appendChild(c);
  }
  c.querySelector('.n').textContent = n; c.querySelector('.t').textContent = t;
}"""
# The casebook page has its own CSS: only the caption bar's rules go in there.
CAP_CSS = "\n".join(line for line in CSS.splitlines() if line.startswith((".cap", "font:600 24px", "border-radius:14px", "font-size:15px;color")))


def doc(body: str) -> str:
    return (f"<!doctype html><html><head><meta charset='utf-8'><link rel='stylesheet' href='{FONTS}'>"
            f"<style>{CSS}</style></head><body>{body}</body></html>")


def check(ok: bool, what: str) -> None:
    if not ok:
        raise SystemExit(f"check failed, no video written: {what}")
    print(f"  check ok: {what}")


def cursor_to(page: Page, x: float, y: float, wait: float = 1.0) -> None:
    page.evaluate(CURSOR_JS)
    page.evaluate(f"(() => {{ const c = document.getElementById('pb-cursor'); c.style.left = '{x}px'; c.style.top = '{y}px'; }})()")
    time.sleep(wait)


def cursor_click(page: Page) -> None:
    page.evaluate("(() => { const c = document.getElementById('pb-cursor'); c.style.transform = 'scale(.6)'; "
                  "setTimeout(() => c.style.transform = 'scale(1)', 180); })()")
    time.sleep(0.25)


def term_add(page: Page, text: str, cls: str = "", pause: float = 0.35) -> None:
    page.evaluate("([t, c]) => { const e = document.createElement('pre'); e.textContent = t || ' '; if (c) e.className = c; "
                  "document.getElementById('out').appendChild(e); }", [text, cls])
    time.sleep(pause)


def caption(page: Page, n: str, text: str, css: str = "") -> None:
    page.evaluate(CAPTION_JS, [n, text, css])


def reveal(page: Page, selector: str, pause: float) -> None:
    for i in range(page.locator(selector).count()):
        page.locator(selector).nth(i).evaluate("e => e.classList.add('on')")
        time.sleep(pause)


def no_names(page: Page) -> None:
    """The video talks about "the customer": no invented first name on screen."""
    seen = page.evaluate(r"""() => {
      const out = [], w = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      while (w.nextNode()) {
        const n = w.currentNode, m = n.textContent.match(/Lucia|Marco/);
        if (!m || !n.parentElement || !n.parentElement.offsetParent) continue;
        const r = n.parentElement.getBoundingClientRect();
        if (r.bottom > 0 && r.top < innerHeight) out.push(n.textContent.trim().slice(0, 60));
      }
      return out; }""")
    check(not seen, f"no first name on screen (seen: {seen})")


def traps_found(env, tx: dict) -> list[str]:
    """What the run caught, in plain words, from the envelope's own fields."""
    r = env.data["riepilogo"]
    out = []
    for year, y in r["redditi_da_cu"].items():
        if y["completo"] and len(y["cu_considerate"]) > 1:
            out.append(tx["trap_sum"].format(y=year, n=len(y["cu_considerate"]), v=tx["money"](y["lavoro_dipendente"])))
        if y["cu_escluse"] and "issued earlier" in y["cu_escluse"][0]["motivo"]:
            out.append(tx["trap_fix"])
    for d in r["non_letti"]:
        out.append(tx["trap_scan"].format(y=d["anno"]))
    for d in r["730_non_presentati"]:
        out.append(tx["trap_draft"].format(m=d["modello"]))
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--lang", choices=sorted(TEXT), default="it")
    ap.add_argument("out", nargs="?")
    args = ap.parse_args()
    tx = TEXT[args.lang]
    out = Path(args.out or ROOT.parent / f"pa-bridge-demo-{args.lang}.webm").resolve()
    srv = start_portal("manual")
    base = os.environ["PF_BASE_URL"]
    result: dict = {}
    job = threading.Thread(target=lambda: result.update(env=run_connector(
        DocumentiHttpConnector(consent_timeout_s=90, poll_s=0.3), pdfs.LUCIA)))

    with tempfile.TemporaryDirectory() as tmp, sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None)
        ctx = browser.new_context(viewport={"width": W, "height": H}, record_video_dir=tmp,
                                  record_video_size={"width": W, "height": H})
        page = ctx.new_page()

        # the problem
        items = "".join(f"<div><b>{i}</b>{html.escape(t)}</div>" for i, t in enumerate(tx["problem_items"], 1))
        page.set_content(doc(f"<div class='center'><div class='step big'>{tx['problem_step']}</div>"
                             f"<h1>{tx['problem_h1']}</h1><div class='items'>{items}</div></div>"))
        page.evaluate("document.fonts.ready.then(() => 0)")
        time.sleep(1.4)
        reveal(page, ".items div", 1.3)
        time.sleep(2.6)

        # the idea
        page.set_content(doc(f"<div class='center'><div class='step big'>{tx['idea_step']}</div>"
                             f"<h1>{tx['idea_h1']}</h1><p class='lead'>{html.escape(tx['idea_lead'])}</p></div>"))
        page.evaluate("document.fonts.ready.then(() => 0)")
        time.sleep(5.5)

        # terminal + phone
        page.set_content(doc(
            "<div class='stage'><div class='term'><div class='bar'><i></i><i></i><i></i></div><div id='out'></div></div>"
            f"<div class='side' id='side'><div class='phone'><iframe src='{base}/idp/app?cf={pdfs.LUCIA}'></iframe></div></div></div>"))
        page.evaluate("document.fonts.ready.then(() => 0)")
        caption(page, "1", tx["cap1"])
        time.sleep(1.0)
        term_add(page, tx["cmd"], "p", 1.0)
        job.start()
        while not srv.state.counters["spid_requests"]:
            time.sleep(0.05)
        term_add(page, tx["narr_sent"], "dim")
        term_add(page, tx["narr_wait"], "dim", 1.2)
        caption(page, "2", tx["cap2"])
        btn = page.frame_locator("iframe").locator("#approva")
        deadline = time.monotonic() + 20
        while not btn.count() and time.monotonic() < deadline:  # the phone page shows new requests on reload
            page.locator("iframe").evaluate("f => { f.src = f.src; }")
            time.sleep(1.0)
        btn.wait_for(timeout=5000)
        time.sleep(1.2)
        box = btn.bounding_box()
        cursor_to(page, box["x"] + box["width"] / 2, box["y"] + box["height"] / 2, 2.0)
        cursor_click(page)
        btn.click()
        t_click = time.monotonic()
        job.join(90)
        took = time.monotonic() - t_click
        time.sleep(0.8)

        env = result.get("env")
        check(env is not None and env.status == "ok", f"connector status ok (got {getattr(env, 'status', None)})")
        n_spid = srv.state.counters["spid_requests"]
        check(n_spid == 1, f"one SPID request sent (got {n_spid})")
        docs = env.data["documenti"]
        check(len(docs) == 6, f"six documents downloaded (got {len(docs)})")
        y25 = env.data["riepilogo"]["redditi_da_cu"]["2025"]
        check(y25["lavoro_dipendente"] == 37610.0 and len(y25["cu_considerate"]) == 2,
              f"2025 income 37,610 from two CU (got {y25['lavoro_dipendente']}, {len(y25['cu_considerate'])} CU)")
        lines = tx["summary"](env, n_spid)
        if args.lang != "en":
            left = [w for w in env.warnings if any(w in ln for ln in lines)]
            check(not left, f"every warning printed in the chosen language (left in English: {left})")
        traps = traps_found(env, tx)
        check(len(traps) == 4, f"four traps caught in this run (got {len(traps)})")
        print(f"  connector finished {took:.1f} s after the approval")

        # what the lender gets: the summary, printed the way the demo prints it
        caption(page, "3", tx["cap3"].format(t=tx["secs"](took)))
        page.evaluate("document.getElementById('out').innerHTML = ''")
        term_add(page, tx["cmd"], "p", 0.2)
        term_add(page, tx["approved"], "ok", 0.5)
        for line in lines:
            term_add(page, line, "", 0.22)
        time.sleep(3.0)

        # what it caught on its own
        rows = "".join(f"<div><b>✓</b><span>{html.escape(t)}</span></div>" for t in traps)
        page.evaluate("h => { const s = document.getElementById('side'); s.style.width = '400px'; s.innerHTML = h; }",
                      f"<div class='traps'><h3>{html.escape(tx['traps_title'])}</h3>{rows}</div>")
        page.evaluate("document.getElementById('pb-cursor')?.remove()")
        caption(page, "4", tx["cap4"])
        time.sleep(0.8)
        reveal(page, ".traps div", 1.6)
        time.sleep(4.0)

        # the CU read box by box
        if shutil.which("pdftoppm"):
            with tempfile.TemporaryDirectory() as t2:
                pdf = Path(t2) / "cu.pdf"
                pdf.write_bytes(pdfs.render(pdfs.LUCIA, "cu-2026-beta-2"))
                subprocess.run(["pdftoppm", "-r", "130", "-f", "2", "-l", "2", "-x", "0", "-y", "88", "-W", "1075",
                                "-H", "270", "-png", str(pdf), str(Path(t2) / "p")], check=True)
                png = next(Path(t2).glob("p*.png")).read_bytes()
            d = next(x for x in docs if x["id"] == "cu-2026-beta-2")
            check(d["tempo_determinato"] == 23410.0 and d["tempo_indeterminato"] is None,
                  "fixed-term income read from point 2")
            keys = ("tempo_indeterminato", "tempo_determinato", "giorni_lavoro_dipendente", "data_inizio")
            js = ", ".join((f"<mark>{k}: {html.escape(json.dumps(d[k]))}</mark>" if k == "tempo_determinato"
                            else f"<b>{k}</b>: {html.escape(json.dumps(d[k]))}") for k in keys)
            page.set_content(doc(
                f"<div class='center' style='padding:0 110px 80px'><div class='step'>{html.escape(tx['cu_step'])}</div>"
                f"<img class='cu' src='data:image/png;base64,{base64.b64encode(png).decode()}'>"
                f"<div class='json'>{{{js}}}</div></div>"))
            caption(page, "5", tx["cap5"])
            page.evaluate("document.fonts.ready.then(() => 0)")
            time.sleep(7.0)

        # the casebook
        main_lang, other = tx["page_lang"], tx["page_other"]
        page.goto((ROOT / "docs" / "casebook.html").as_uri() + f"?lang={main_lang}")
        page.evaluate("document.fonts.ready.then(() => 0)")
        n_cases = page.locator("article.case").count()
        check(n_cases == 38, f"casebook shows 38 cases (got {n_cases})")
        caption(page, "6", tx["cap6"], CAP_CSS)
        time.sleep(3.0)
        heads = {}
        for lang in (other, main_lang):
            b = page.locator(f".lang [data-l='{lang}']").bounding_box()
            cursor_to(page, b["x"] + b["width"] / 2, b["y"] + b["height"] / 2, 1.1)
            cursor_click(page)
            page.locator(f".lang [data-l='{lang}']").click()
            heads[lang] = page.locator(f"h1 .{lang}").inner_text()
            time.sleep(1.6)
        check(all(heads[k].startswith(HEADLINE[k]) for k in heads), "headline changes with the language")
        cursor_to(page, 1240, 560, 0.2)
        page.evaluate("document.getElementById('c08').scrollIntoView({behavior: 'smooth', block: 'start'})")
        time.sleep(5.0)
        no_names(page)
        page.evaluate("window.scrollBy({top: 280, behavior: 'smooth'})")
        time.sleep(4.0)
        no_names(page)

        # why it matters
        page.set_content(doc(
            f"<div class='center'><div class='step big'>{tx['why_step']}</div><h1>{tx['why_h1']}</h1>"
            f"<p class='lead'>{html.escape(tx['why_lead'])}</p>"
            "<p class='links'>github.com/ambradan/pa-bridge<br>ambradan.github.io/pa-bridge</p></div>"))
        page.evaluate("document.fonts.ready.then(() => 0)")
        time.sleep(6.5)

        video = page.video
        ctx.close()
        browser.close()
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(video.path(), out)
    srv.shutdown()
    print(out, f"{out.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
