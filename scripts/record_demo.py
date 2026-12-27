"""Record docs/demo.gif: the demo run for real, the SPID approval clicked on the simulated phone.

    PW_CHANNEL=chrome uv run --extra browser --with pillow python scripts/record_demo.py

Nothing in the GIF is mocked up: the connector runs against the local portal,
Playwright clicks "Autorizza" on the phone page, and the last frames are the
connector's own output. Needs `pdftoppm` (poppler) for the CU frame.
"""

from __future__ import annotations

import base64
import html
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from PIL import Image
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from pa_bridge.connectors import run_connector  # noqa: E402
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector  # noqa: E402
from pa_bridge.demo import start_portal, summary  # noqa: E402
from pa_bridge.demo_portal import pdfs  # noqa: E402

W, H = 960, 560
CSS = """body{margin:0;width:960px;height:560px;font:16px/1.45 system-ui,sans-serif;background:#f4f1ea;color:#1b2430;
display:flex;align-items:center;justify-content:center} .card{width:880px} h1{font-size:30px;margin:0 0 8px}
.step{font-size:14px;letter-spacing:.06em;text-transform:uppercase;color:#7a5c2e;margin-bottom:6px} .cap{font-size:20px;margin:0 0 16px}
pre{background:#14181f;color:#e6e1d6;border-radius:10px;padding:16px 18px;font:12.5px/1.5 ui-monospace,monospace;margin:0;white-space:pre-wrap}
.row{display:flex;gap:28px;align-items:center} .phone{width:300px;height:420px;border:10px solid #1b2430;border-radius:34px;background:#fff;overflow:hidden}
iframe{width:100%;height:100%;border:0} .note{color:#555;font-size:15px} code{background:#e8e2d5;padding:2px 6px;border-radius:5px}
img.cu{width:880px;border:1px solid #cfc6b4;border-radius:6px}"""


def card(body: str) -> str:
    return f"<!doctype html><html><head><meta charset='utf-8'><style>{CSS}</style></head><body><div class='card'>{body}</div></body></html>"


def main() -> None:
    srv = start_portal("manual")
    base = os.environ["PF_BASE_URL"]
    result: dict = {}
    job = threading.Thread(target=lambda: result.update(env=run_connector(
        DocumentiHttpConnector(consent_timeout_s=60, poll_s=0.3), pdfs.LUCIA)))
    frames: list[tuple[bytes, int]] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(channel=os.environ.get("PW_CHANNEL") or None)
        page = browser.new_page(viewport={"width": W, "height": H})

        def shot(ms: int) -> None:
            frames.append((page.screenshot(), ms))

        page.set_content(card("<div class='step'>pa-bridge</div><h1>Italian tax documents → JSON,<br>with the customer's SPID consent</h1>"
                              "<p class='cap'>One command: <code>uv run python -m pa_bridge.demo</code></p>"
                              "<p class='note'>Local demo portal, invented people and amounts. The CU is the official 2026 form "
                              "of the Agenzia delle Entrate with that data printed in.</p>"))
        shot(3000)

        job.start()
        while not srv.state.counters["spid_requests"]:
            time.sleep(0.05)
        phone = (f"<div class='row'><div class='phone'><iframe src='{base}/idp/app?cf={pdfs.LUCIA}'></iframe></div>"
                 "<div><div class='step'>1 · consent</div><p class='cap'>{text}</p><p class='note'>{note}</p></div></div>")
        page.set_content(card(phone.format(text="The lender asks for Lucia's documents. A SPID request reaches her phone.",
                                           note="Sent once. A retry would be a second notification, so the login request is never retried.")))
        page.frame_locator("iframe").locator("#approva").wait_for()
        shot(3200)
        page.frame_locator("iframe").locator("#approva").click()
        page.set_content(card(phone.format(text="She approves. pa-bridge was only polling the request's status meanwhile.",
                                           note="Refused, expired, unanswered, SPID level 1: four different outcomes, none retried.")))
        page.frame_locator("iframe").locator("body").wait_for()
        shot(2600)

        job.join(60)
        env = result["env"]
        if env.status != "ok":
            raise SystemExit(f"the demo run failed, no GIF written: {env.status} {env.reason} {env.error}")
        lines = summary(env, srv.state.counters["spid_requests"])
        page.set_content(card("<div class='step'>2 · what the lender gets</div>"
                              f"<pre>{html.escape(chr(10).join(lines[:11]))}</pre>"))
        shot(5200)

        if shutil.which("pdftoppm"):
            with tempfile.TemporaryDirectory() as tmp:
                pdf = Path(tmp) / "cu.pdf"
                pdf.write_bytes(pdfs.render(pdfs.LUCIA, "cu-2026-beta-2"))
                subprocess.run(["pdftoppm", "-r", "130", "-f", "2", "-l", "2", "-x", "0", "-y", "88", "-W", "1075",
                                "-H", "270", "-png", str(pdf), str(Path(tmp) / "p")], check=True)
                png = next(Path(tmp).glob("p*.png")).read_bytes()
            d = next(x for x in env.data["documenti"] if x["id"] == "cu-2026-beta-2")
            pick = {k: d[k] for k in ("tempo_indeterminato", "tempo_determinato", "giorni_lavoro_dipendente",
                                      "data_inizio", "ritenute_irpef", "data_rilascio")}
            page.set_content(card("<div class='step'>3 · read by box, not by text order</div>"
                                  f"<img class='cu' src='data:image/png;base64,{base64.b64encode(png).decode()}'>"
                                  f"<pre style='margin-top:12px'>{html.escape(json.dumps(pick, ensure_ascii=False))}</pre>"
                                  "<p class='note'>Fixed-term income is point 2, not point 1. The blank official form is "
                                  "subtracted from the page; what's left is data, in the box it sits in.</p>"))
            shot(5200)
        page.set_content(card("<div class='step'>pa-bridge</div><h1>38 cases like these, run by the code</h1>"
                              "<p class='cap'>docs/casebook.html · Italian / English / Español</p>"
                              "<p class='note'>Two CU in one year, a correction that doesn't say so, a 730 never sent, "
                              "a joint return, a scanned CU, two jobs for the same customer…</p>"))
        shot(3200)
        browser.close()
    srv.shutdown()

    images = [Image.open(io.BytesIO(b)).convert("RGB") for b, _ in frames]
    pal = [im.quantize(colors=128, method=Image.Quantize.MEDIANCUT) for im in images]
    out = ROOT / "docs" / "demo.gif"
    pal[0].save(out, save_all=True, append_images=pal[1:], duration=[ms for _, ms in frames], loop=0, optimize=True)
    print(out, f"{out.stat().st_size // 1024} KB", f"{len(frames)} frames", f"{sum(ms for _, ms in frames) / 1000:.1f} s")


if __name__ == "__main__":
    main()
