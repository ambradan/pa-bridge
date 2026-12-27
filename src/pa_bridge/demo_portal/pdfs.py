"""Fake tax documents (CU, 730) as real PDF files, for the demo portal.

Every page of the 730 says it is a fac-simile with invented data. The CU is the
official 2026 form from the Agenzia delle Entrate (data/ade/PROVENIENZA.md) with
invented people and amounts printed into it; the 730 is still a simplified
imitation: same section names and the same traps, not the same boxes.

The traps a PDF reader has to survive are built in on purpose:

  * the content stream writes every value first and every label after, so the
    text order is not the reading order (it often isn't in generated PDFs);
  * two CU for the same year from two employers, one of them a fixed-term
    contract (point 2, not point 1), and a later CU from the same employer that
    corrects an earlier one without saying so;
  * a 730 precompilato that was never sent, next to a filed one;
  * a joint 730 (congiunto) where the borrower may be the spouse column;
  * a credit written as a negative amount;
  * a scanned CU with no text layer at all.

The writer is hand-rolled (about forty lines); pypdf only merges it onto the official CU.
"""

from __future__ import annotations

import io
from dataclasses import dataclass, field
from functools import lru_cache
from importlib.resources import files

from pypdf import PdfReader, PdfWriter

from ..validators import piva_check_digit

LUCIA = "NRELCU90H52F205X"  # Lucia Neri, born 12/06/1990 in Milano (invented)
MARCO = "NREMRC88C04L219R"  # Marco Neri, born 04/03/1988 in Torino (invented), Lucia's spouse

FACSIMILE = "FAC-SIMILE DIMOSTRATIVO - DATI INVENTATI"
LABEL_X, COL1_X, COL2_X = 50, 330, 460


def _piva(first10: str) -> str:
    return first10 + str(piva_check_digit(first10))


ALFA = {"codice_fiscale": _piva("0412345678"), "denominazione": "Alfa Logistica S.r.l. (DEMO)"}
BETA = {"codice_fiscale": _piva("0598765432"), "denominazione": "Beta Servizi S.p.A. (DEMO)"}


# --------------------------------------------------------------------------- writer


@dataclass
class Page:
    texts: list[tuple[float, float, str, bool]] = field(default_factory=list)  # x, y, text, bold
    image: bool = False

    def text(self, x: float, y: float, s: str, bold: bool = False) -> None:
        self.texts.append((x, y, s, bold))


def _esc(s: str) -> bytes:
    return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)").encode("cp1252")


def write_pdf(pages: list[Page], *, scramble: bool = True) -> bytes:
    """Minimal valid PDF 1.4. With `scramble`, values are written before labels."""
    objs: list[bytes] = [b"", b""]  # 1 catalog, 2 pages: filled at the end
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>")
    objs.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>")
    kids = []
    for page in pages:
        items = list(page.texts)
        if scramble:  # right-hand column (values) first, bottom-up; then the rest
            items = sorted((t for t in items if t[0] >= COL1_X), key=lambda t: t[1]) + [t for t in items if t[0] < COL1_X]
        stream = b"".join(
            b"BT /%s 9 Tf %.1f %.1f Td (%s) Tj ET\n" % (b"F2" if bold else b"F1", x, y, _esc(s)) for x, y, s, bold in items
        )
        res = b"/Font << /F1 3 0 R /F2 4 0 R >>"
        if page.image:  # a "scan": one grey bitmap, no text operators at all
            pixels = bytes((200 + (i * 7) % 50) for i in range(64 * 64))
            objs.append(b"<< /Type /XObject /Subtype /Image /Width 64 /Height 64 /ColorSpace /DeviceGray "
                        b"/BitsPerComponent 8 /Length %d >>\nstream\n" % len(pixels) + pixels + b"\nendstream")
            res += b" /XObject << /Im1 %d 0 R >>" % len(objs)
            stream = b"q 495 0 0 742 50 50 cm /Im1 Do Q\n"
        objs.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"endstream")
        content = len(objs)
        objs.append(b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << %s >> /Contents %d 0 R >>" % (res, content))
        kids.append(len(objs))
    objs[0] = b"<< /Type /Catalog /Pages 2 0 R >>"
    objs[1] = b"<< /Type /Pages /Kids [%s] /Count %d >>" % (b" ".join(b"%d 0 R" % k for k in kids), len(kids))
    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for i, body in enumerate(objs, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % i + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    return bytes(out)


# --------------------------------------------------------------------------- documents


def _it(v: float | None) -> str:
    if v is None:
        return ""
    s = f"{abs(v):,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return ("-" if v < 0 else "") + s


class _Lines:
    def __init__(self, page: Page, top: float = 800):
        self.page, self.y = page, top

    def row(self, label: str, *values: str, bold: bool = False) -> None:
        if label:
            self.page.text(LABEL_X, self.y, label, bold)
        for x, v in zip((COL1_X, COL2_X), values):
            if v:
                self.page.text(x, self.y, v, bold)
        self.y -= 16

    def gap(self) -> None:
        self.y -= 8


# The CU is the official 2026 form (modello sintetico, the copy the employee gets), with the
# data printed into its boxes the way payroll software does. Coordinates below are this
# generator's "print layout" for that form; the reader does not use them.
CU_TEMPLATE = files("pa_bridge.data") / "ade" / "CU_modelloSINTETICO_2026.pdf"
_P1 = {"sostituto_cf": (132, 696.0), "denominazione": (276, 696.0), "percipiente_cf": (132, 624.0),
       "cognome": (276, 624.0), "nome": (449, 624.0), "anno": (484, 763.5)}
_DATA = ((124, 366.0), (147, 366.0), (170, 366.0))  # giorno, mese, anno under "DATA"
# page 2: (right edge, baseline) of the amount boxes, right-aligned like a payroll print
_P2_AMOUNTS = {"indeterminato": (224, 738.0), "determinato": (334, 738.0), "pensione": (444, 738.0),
               "altri_assimilati": (558, 738.0), "franchi": (224, 654.0), "ritenute": (203, 619.0)}
_P2_DAYS = (272, 696.0)  # point 6
_P2_DATES = {"data_inizio": (338, 691.5), "data_cessazione": (424.5, 691.5)}  # points 8 and 9


def _width(s: str) -> float:  # Helvetica 9pt: digits 0.556 em, '.' and ',' 0.278 em
    return sum(2.5 if c in ".," else 5.0 for c in s)


def _cu(d: dict) -> bytes:
    p1, p2 = Page(), Page()
    for key, (x, y) in _P1.items():
        v = {"sostituto_cf": d["sostituto"]["codice_fiscale"], "denominazione": d["sostituto"]["denominazione"],
             "percipiente_cf": d["percipiente"], "cognome": d["cognome"], "nome": d["nome"],
             "anno": str(d["anno_imposta"])}[key]
        p1.text(x, y, v)
    for (x, y), part in zip(_DATA, d["data_rilascio"].split("/")):
        p1.text(x, y, part)
    p2.text(128, 806.5, d["percipiente"])
    p2.text(530, 806.5, "1")
    for key, (right, y) in _P2_AMOUNTS.items():
        if d.get(key) is not None:
            v = _it(d[key])
            p2.text(right - _width(v), y, v)
    if d.get("giorni"):
        p2.text(_P2_DAYS[0] - _width(str(d["giorni"])), _P2_DAYS[1], str(d["giorni"]))
    for key, (x, y) in _P2_DATES.items():
        if d.get(key):
            for i, part in enumerate(d[key].split("/")):
                p2.text(x + (0, 23, 46)[i], y, part)
    overlay = PdfReader(io.BytesIO(write_pdf([p1, p2], scramble=False)))
    w = PdfWriter(clone_from=io.BytesIO(CU_TEMPLATE.read_bytes()))
    for i in (0, 1):
        w.pages[i].merge_page(overlay.pages[i])  # appended after the form: values come last in the text
    out = io.BytesIO()
    w.write(out)
    return out.getvalue()


def _730(d: dict) -> bytes:
    p = Page()
    w = _Lines(p)
    w.row(f"MODELLO 730/{d['anno_imposta'] + 1}", bold=True)
    w.row(f"Redditi {d['anno_imposta']}")
    w.row(FACSIMILE)
    if not d.get("protocollo"):
        w.row("730 PRECOMPILATO - PROPOSTA NON ANCORA INVIATA", bold=True)
    w.gap()
    people = d["persone"]
    w.row("Tipo di dichiarazione", "Congiunta" if len(people) == 2 else "Singola")
    w.row("Protocollo telematico", d.get("protocollo") or "-")
    w.row("Data di presentazione", d.get("data_presentazione") or "-")
    w.gap()
    w.row("PROSPETTO DI LIQUIDAZIONE", *(["DICHIARANTE", "CONIUGE"][: len(people)]), bold=True)
    w.row("Codice fiscale", *(x["cf"] for x in people))
    w.row("Reddito complessivo", *(_it(x["reddito_complessivo"]) for x in people))
    w.row("Imposta netta", *(_it(x["imposta_netta"]) for x in people))
    w.row("Risultato della liquidazione (negativo = credito)", *(_it(x["risultato"]) for x in people))
    return write_pdf([p])


CU_ALFA = {"anno_imposta": 2025, "sostituto": ALFA, "percipiente": LUCIA, "cognome": "NERI", "nome": "LUCIA",
           "data_rilascio": "12/03/2026", "indeterminato": 14200.0, "giorni": 120, "ritenute": 2130.0,
           "data_cessazione": "30/04/2025"}
# Beta: fixed-term contract, so the income is in point 2, not point 1
CU_BETA = {"anno_imposta": 2025, "sostituto": BETA, "percipiente": LUCIA, "cognome": "NERI", "nome": "LUCIA",
           "data_rilascio": "10/03/2026", "determinato": 22950.0, "giorni": 245, "ritenute": 4890.0,
           "data_inizio": "01/05/2025"}
# Beta's correction: same employer, same year, later date. The employee's copy has no box saying
# "this replaces that one": only the employer, the year and the date tell.
CU_BETA_FIX = CU_BETA | {"data_rilascio": "02/04/2026", "determinato": 23410.0, "ritenute": 4990.0}
DRAFT_730 = {"anno_imposta": 2025, "persone": [
    {"cf": LUCIA, "reddito_complessivo": 37610.0, "imposta_netta": 6120.0, "risultato": -230.0}]}
JOINT_730 = {"anno_imposta": 2024, "protocollo": "25061812345678-000041", "data_presentazione": "18/06/2025", "persone": [
    {"cf": LUCIA, "reddito_complessivo": 36900.0, "imposta_netta": 7950.0, "risultato": -412.0},
    {"cf": MARCO, "reddito_complessivo": 21300.0, "imposta_netta": 3410.0, "risultato": 120.0}]}

# what the portal's document list shows: titles and years as the portal writes them
_DOCS = [
    ("cu-2026-alfa", "CU", 2025, "Certificazione Unica 2026 - Alfa Logistica", lambda: _cu(CU_ALFA)),
    ("cu-2026-beta", "CU", 2025, "Certificazione Unica 2026 - Beta Servizi", lambda: _cu(CU_BETA)),
    ("cu-2026-beta-2", "CU", 2025, "Certificazione Unica 2026 - Beta Servizi", lambda: _cu(CU_BETA_FIX)),
    ("730-2026", "730", 2025, "Modello 730/2026 (precompilato)", lambda: _730(DRAFT_730)),
    ("730-2025", "730", 2024, "Modello 730/2025", lambda: _730(JOINT_730)),
    ("cu-2025-scan", "CU", 2024, "Certificazione Unica 2025 (copia scansionata)", lambda: write_pdf([Page(image=True)])),
]
_OWNERS = {LUCIA: [d[0] for d in _DOCS], MARCO: ["730-2025"]}


def documents(cf: str) -> list[dict]:
    ids = _OWNERS.get(cf, [])
    return [{"id": i, "tipo": t, "anno": a, "titolo": title} for i, t, a, title, _ in _DOCS if i in ids]


def render(cf: str, doc_id: str) -> bytes | None:
    if doc_id not in _OWNERS.get(cf, []):
        return None
    return _render(doc_id)


@lru_cache(maxsize=None)
def _render(doc_id: str) -> bytes:
    return next(make() for i, *_, make in _DOCS if i == doc_id)
