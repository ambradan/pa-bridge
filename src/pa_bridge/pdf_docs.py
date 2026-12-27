"""Read CU and 730 PDFs into JSON a lender can't misread.

The text order inside a PDF is whatever the generator wrote, not the order a
person reads. So nothing here works on `extract_text()` output: every fragment
is placed by its coordinates, grouped into lines by height, and a value belongs
to the label on its own line, in the column it sits in.

The CU is read on the official 2026 form (modello sintetico, the employee's
copy). A filled CU is the blank form plus data, so the blank form from the
Agenzia delle Entrate (data/ade/) is the reference: whatever on the page is not
on the blank form is data, and each piece belongs to the numbered box it sits
in. A page that doesn't match the blank form is a different layout, and an
error, never a guess.

What it refuses to guess:
  * a PDF with no text layer (a scan) is "not read", never zero income;
  * a 730 without a protocollo telematico was never filed (it's the
    precompilato proposal), whatever numbers it shows;
  * in a joint 730 it reads the column whose codice fiscale is the subject's,
    which is not always the first one;
  * a document whose codice fiscale isn't the subject's is rejected;
  * two CU from the same employer for the same year: the employee's copy has
    no "this replaces" box, so the later date wins, and the same date is
    "can't tell", not a sum.
"""

from __future__ import annotations

import io
import re
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files
from typing import Any

from pypdf import PdfReader, mult
from pypdf.errors import PdfReadError

LINE_TOLERANCE = 2.5  # points: fragments this close in height are on the same line
VALUE_X = 300  # left of this is a label, right of it a value
COLUMN_SPLIT = 400  # in a two-column 730: dichiarante left of this, coniuge right


class DocumentError(ValueError):
    """The PDF can't be turned into data. `reason` says why, for the envelope."""

    def __init__(self, message: str, reason: str):
        super().__init__(message)
        self.reason = reason


@dataclass
class Line:
    y: float
    label: str
    values: list[tuple[float, str]]  # (x, text), left to right

    def value(self, column: int = 0) -> str | None:
        return self.values[column][1] if len(self.values) > column else None


def lines(data: bytes) -> list[Line]:
    """Every text fragment, placed by position, top to bottom (first page only)."""
    try:
        reader = PdfReader(io.BytesIO(data))
        page = reader.pages[0]
    except (PdfReadError, IndexError, ValueError) as e:
        raise DocumentError(f"not a readable PDF: {e}", reason="not_a_pdf") from e
    frags: list[tuple[float, float, str]] = []

    def visit(text, cm, tm, _font, _size):
        if text.strip():
            m = mult(tm, cm)
            frags.append((m[4], m[5], text.strip()))

    page.extract_text(visitor_text=visit)
    frags.sort(key=lambda f: (-f[1], f[0]))
    out: list[Line] = []
    for x, y, text in frags:
        if out and abs(out[-1].y - y) <= LINE_TOLERANCE:
            line = out[-1]
        else:
            line = Line(y=y, label="", values=[])
            out.append(line)
        if x < VALUE_X:
            line.label = f"{line.label} {text}".strip()
        else:
            line.values.append((x, text))
    for line in out:
        line.values.sort()
    return out


@dataclass(frozen=True)
class Frag:
    x: float
    y: float
    text: str


def page_fragments(data: bytes) -> list[list[Frag]]:
    """Every text fragment of every page, with its position."""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = list(reader.pages)
    except (PdfReadError, ValueError) as e:
        raise DocumentError(f"not a readable PDF: {e}", reason="not_a_pdf") from e
    out: list[list[Frag]] = []
    for page in pages:
        frags: list[Frag] = []

        def visit(text, cm, tm, _font, _size, frags=frags):
            if text.strip():
                m = mult(tm, cm)
                frags.append(Frag(round(m[4], 1), round(m[5], 1), text.strip()))

        page.extract_text(visitor_text=visit)
        out.append(frags)
    return out


def parse(data: bytes, subject_cf: str) -> dict[str, Any]:
    pages = page_fragments(data)
    first = {f.text for f in pages[0]} if pages else set()
    if not any(pages):
        return {"tipo": None, "leggibile": False,
                "motivo": "no text layer (a scanned copy): needs OCR or a person; its amounts are unknown, not zero"}
    if {"CERTIFICAZIONE", "UNICA"} <= first or any(t.startswith("CERTIFICAZIONE UNICA") for t in first):
        return _parse_cu_ade(pages, subject_cf)
    ls = lines(data)
    head = ls[0].label
    if head.startswith("MODELLO 730"):
        return _parse_730(ls, subject_cf)
    raise DocumentError(f"unknown document: first line is {head!r}", reason="unknown_document")


# --------------------------------------------------------------------------- CU (official form)

CU_FORM = files("pa_bridge.data") / "ade" / "CU_modelloSINTETICO_2026.pdf"
CU_FORM_YEAR = 2026
FORM_MATCH = 0.95  # share of the blank form's fragments that must be on the page, in place
POS = 1.0  # points: a fragment within this of a blank-form fragment with the same text is the form's

# field -> (page, box number, box number's y on the blank form). The box spans from its number
# to the next number on the same row; values sit a few points above or below the number.
CU_BOXES = {
    "sostituto_cf": (0, "1", 698.8), "sostituto_nome": (0, "2", 698.8),
    "percipiente_cf": (0, "1", 626.8), "percipiente_cognome": (0, "2", 626.8), "percipiente_nome": (0, "3", 626.8),
    "indeterminato": (1, "1", 740.8), "determinato": (1, "2", 740.8), "pensione": (1, "3", 740.8),
    "altri_assimilati": (1, "4", 740.8), "assegni_coniuge": (1, "5", 698.8),
    "giorni_dipendente": (1, "6", 698.9), "giorni_pensione": (1, "7", 699.0),
    "data_inizio": (1, "8", 698.8), "data_cessazione": (1, "9", 698.8),
    "ritenute_irpef": (1, "21", 621.6),
}
BOX_BELOW, BOX_ABOVE = 8.0, 9.0
# unnumbered boxes, as (page, x0, x1, y0, y1)
CU_AREAS = {"anno": (0, 440, 580, 755, 775), "data": (0, 110, 205, 356, 377), "cf_pagina_2": (1, 100, 330, 800, 815)}
_BOX_NUMBER = re.compile(r"\d{1,3}")


@lru_cache(maxsize=1)
def _blank_form() -> list[list[Frag]]:
    return page_fragments(CU_FORM.read_bytes())


def _on_form(f: Frag, by_text: dict[str, list[Frag]]) -> bool:
    return any(abs(t.x - f.x) <= POS and abs(t.y - f.y) <= POS for t in by_text.get(f.text, ()))


def _index(page: list[Frag]) -> dict[str, list[Frag]]:
    out: dict[str, list[Frag]] = {}
    for f in page:
        out.setdefault(f.text, []).append(f)
    return out


def _boxes(form_page: list[Frag]) -> list[tuple[Frag, float]]:
    """Every numbered box on a blank page, with its right edge (the next number on the row)."""
    nums = [f for f in form_page if _BOX_NUMBER.fullmatch(f.text)]
    out = []
    for n in nums:
        right = min((m.x for m in nums if abs(m.y - n.y) <= 1.5 and m.x > n.x + 3), default=580.0)
        out.append((n, right))
    return out


def _box_of(f: Frag, boxes: list[tuple[Frag, float]]) -> Frag | None:
    inside = [n for n, right in boxes if n.x - 2 <= f.x < right - 2 and n.y - BOX_BELOW <= f.y <= n.y + BOX_ABOVE]
    return max(inside, key=lambda n: (n.x, n.y)) if inside else None


def _parse_cu_ade(pages: list[list[Frag]], subject_cf: str) -> dict[str, Any]:
    form = _blank_form()
    head = " ".join(f.text for f in pages[0] if f.y > 755)
    if str(CU_FORM_YEAR) not in re.findall(r"\b20\d\d\b", head) or len(pages) < 2:
        raise DocumentError(f"a CU, but not on the {CU_FORM_YEAR} form: only that layout is known here", reason="layout_changed")
    on_page = [_index(p) for p in pages]
    on_form = [_index(p) for p in form]
    for i in (0, 1):
        found = sum(_on_form(t, on_page[i]) for t in form[i])
        if found < FORM_MATCH * len(form[i]):
            raise DocumentError(f"page {i + 1}: {found} of {len(form[i])} labels of the {CU_FORM_YEAR} form in place; "
                                "a different version or a re-typeset form", reason="layout_changed")
    data = [[f for f in page if not _on_form(f, on_form[i])] for i, page in enumerate(pages[:2])]
    boxes = [_boxes(form[0]), _boxes(form[1])]

    def box(field: str) -> str | None:
        page, number, y = CU_BOXES[field]
        target = next(n for n, _r in boxes[page] if n.text == number and abs(n.y - y) <= 0.5)
        got = sorted((f for f in data[page] if _box_of(f, boxes[page]) == target), key=lambda f: f.x)
        return " ".join(f.text for f in got) or None

    def area(name: str) -> str | None:
        page, x0, x1, y0, y1 = CU_AREAS[name]
        got = sorted((f for f in data[page] if x0 <= f.x < x1 and y0 <= f.y <= y1), key=lambda f: f.x)
        return " ".join(f.text for f in got) or None

    percipiente = box("percipiente_cf")
    who = {"codice_fiscale": percipiente, "cognome": box("percipiente_cognome"), "nome": box("percipiente_nome")}
    if percipiente != subject_cf:
        # never name the other person: this message reaches the lender in the envelope's warnings
        found = "no codice fiscale could be read" if percipiente is None else "the codice fiscale on it is someone else's"
        raise DocumentError(f"CU is not for the customer: {found}", reason="other_person")
    if area("cf_pagina_2") != percipiente:
        raise DocumentError("page 1 and page 2 carry different codici fiscali", reason="inconsistent")
    year = area("anno")
    if year is None or not year.isdigit():
        raise DocumentError(f"no tax year in the 'relativa all'anno' box ({year!r})", reason="layout_changed")
    if int(year) != CU_FORM_YEAR - 1:
        raise DocumentError(f"CU {CU_FORM_YEAR} form for the year {year}", reason="inconsistent")

    read = {box_id(k) for k in CU_BOXES}
    unread = sorted({f"page {p + 1}, point {n.text}" for p in (0, 1) for f in data[p]
                     if (n := _box_of(f, boxes[p])) is not None and (p, n.text, n.y) not in read}
                    | {f"page {p + 1}" for p in range(2, len(pages)) for f in pages[p]
                       if not _on_form(f, on_form[p] if p < len(on_form) else {})})
    indet, det = money(box("indeterminato")), money(box("determinato"))
    giorni = box("giorni_dipendente")
    return {
        "tipo": "CU",
        "leggibile": True,
        "modulo": f"CU {CU_FORM_YEAR}, modello sintetico (Agenzia delle Entrate)",
        "anno_imposta": int(year),
        "sostituto": {"codice_fiscale": box("sostituto_cf"), "denominazione": box("sostituto_nome")},
        "percipiente": who,
        "data_rilascio": _date_digits(area("data")),
        # points 1 and 2: open-ended and fixed-term contracts. Reading point 1 only misses the second.
        "lavoro_dipendente": None if indet is None and det is None else round((indet or 0) + (det or 0), 2),
        "tempo_indeterminato": indet,
        "tempo_determinato": det,
        "pensione": money(box("pensione")),
        "altri_redditi_assimilati": money(box("altri_assimilati")),
        "assegni_coniuge": money(box("assegni_coniuge")),
        "giorni_lavoro_dipendente": _days(giorni),
        "data_inizio": _date_digits(box("data_inizio")),
        "data_cessazione": _date_digits(box("data_cessazione")),
        "ritenute_irpef": money(box("ritenute_irpef")),
        "punti_non_letti": unread,  # filled boxes this reader doesn't interpret: say so, don't drop them
    }


def box_id(field: str) -> tuple[int, str, float]:
    page, number, y = CU_BOXES[field]
    form_y = next(n.y for n, _r in _boxes(_blank_form()[page]) if n.text == number and abs(n.y - y) <= 0.5)
    return page, number, form_y


def _date_digits(v: str | None) -> str | None:
    """'02 04 2026' as printed in the giorno / mese / anno cells -> '2026-04-02'."""
    if v is None:
        return None
    digits = re.sub(r"\D", "", v)
    if len(digits) != 8:
        raise DocumentError(f"date {v!r} is not giorno mese anno", reason="layout_changed")
    return f"{digits[4:]}-{digits[2:4]}-{digits[:2]}"


# --------------------------------------------------------------------------- 730


def _parse_730(ls: list[Line], subject_cf: str) -> dict[str, Any]:
    by_label = {line.label: line for line in ls if line.label}
    model = re.match(r"MODELLO (730/(\d{4}))", ls[0].label)
    if not model:
        raise DocumentError(f"730 header unreadable: {ls[0].label!r}", reason="layout_changed")
    year = _year(ls, r"Redditi (\d{4})")
    if year != int(model.group(2)) - 1:
        raise DocumentError(f"{model.group(1)} says 'Redditi {year}'", reason="inconsistent")

    def row(label: str) -> Line:
        line = by_label.get(label)
        if line is None:
            raise DocumentError(f"730 has no {label!r} row", reason="layout_changed")
        return line

    cfs = row("Codice fiscale").values
    column = next((i for i, (_x, cf) in enumerate(cfs) if cf == subject_cf), None)
    if column is None:
        raise DocumentError(f"730 is not for the customer: none of its {len(cfs)} codici fiscali match", reason="other_person")
    x = cfs[column][0]

    def cell(label: str) -> str | None:
        # pick by position, not by index: an empty cell in the first column must not shift the second
        for vx, v in row(label).values:
            if (vx < COLUMN_SPLIT) == (x < COLUMN_SPLIT):
                return v
        return None

    protocollo = _dash(row("Protocollo telematico").value())
    result = money(cell("Risultato della liquidazione (negativo = credito)"))
    return {
        "tipo": "730",
        "leggibile": True,
        "modello": model.group(1),
        "anno_imposta": year,
        # the precompilato proposal shows real-looking numbers but was never sent: no protocollo, not a return
        "presentato": protocollo is not None,
        "protocollo": protocollo,
        "data_presentazione": _date(_dash(row("Data di presentazione").value())),
        "congiunta": len(cfs) == 2,
        "ruolo": "dichiarante" if column == 0 else "coniuge",
        "reddito_complessivo": money(cell("Reddito complessivo")),
        "imposta_netta": money(cell("Imposta netta")),
        "esito": None if result is None else {
            "tipo": "credito" if result < 0 else "debito" if result > 0 else "nullo",
            "importo": abs(result),
        },
    }


# --------------------------------------------------------------------------- summary


def _days(raw: str | None) -> int | None:
    if not raw:
        return None
    if not raw.isdigit():
        raise DocumentError(f"days of employment box holds {raw!r}, not a number", reason="layout_changed")
    return int(raw)


def summarize(docs: list[dict[str, Any]]) -> tuple[dict[str, Any], list[str]]:
    """Per tax year: income from the CU that are still valid, and the filed 730s.

    `docs` are parse() results plus the portal's `id` and `anno` (the year the
    portal lists them under, which is all we know about a scanned one).
    """
    warnings: list[str] = []
    cu = [d for d in docs if d.get("tipo") == "CU"]
    years: dict[str, dict[str, Any]] = {}

    def year_of(y: Any) -> dict[str, Any]:
        return years.setdefault(str(y), {"lavoro_dipendente": 0.0, "giorni_lavoro_dipendente": 0,
                                         "cu_considerate": [], "cu_escluse": [], "completo": True})

    groups: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for d in cu:
        groups.setdefault((d["anno_imposta"], d["sostituto"]["codice_fiscale"]), []).append(d)
    for (year, employer), group in groups.items():
        y = year_of(year)
        group = sorted(group, key=lambda d: d["data_rilascio"] or "")
        latest = group[-1]
        if len(group) > 1 and (latest["data_rilascio"] is None or latest["data_rilascio"] == group[-2]["data_rilascio"]):
            # same employer, same year, same date: one corrects the other, but the copy doesn't say which
            y["completo"] = False
            y["cu_escluse"] += [{"id": d["id"], "motivo": "same employer, year and date as another CU: can't tell which is valid"}
                                for d in group]
            warnings.append(f"{year}: {len(group)} CU from {employer} with the same date; that year's income is unknown")
            continue
        for d in group[:-1]:
            y["cu_escluse"].append({"id": d["id"], "motivo": f"same employer and year, issued earlier ({d['data_rilascio']}): "
                                    f"the later one ({latest['data_rilascio']}) is taken as its correction"})
        y["cu_considerate"].append(latest["id"])
        y["lavoro_dipendente"] = round(y["lavoro_dipendente"] + (latest["lavoro_dipendente"] or 0.0), 2)
        y["giorni_lavoro_dipendente"] += latest["giorni_lavoro_dipendente"] or 0
        other = {k: latest[k] for k in ("pensione", "altri_redditi_assimilati") if latest.get(k)}
        if other:
            what = ", ".join(f"{k} {v:.2f}" for k, v in other.items())
            warnings.append(f"{year}: {latest['id']} also certifies {what}; lavoro_dipendente counts points 1 and 2 only")
        if latest["punti_non_letti"]:
            warnings.append(f"{year}: {latest['id']} has data in boxes not read here ({', '.join(latest['punti_non_letti'])})")
    for y in years.values():
        if not y["completo"]:
            y["lavoro_dipendente"] = y["giorni_lavoro_dipendente"] = None

    for d in docs:
        if d.get("leggibile") is False:
            y = year_of(d["anno"])
            y["completo"] = False
            y["lavoro_dipendente"] = None  # one CU unread: the total is unknown, not "the others"
            y["giorni_lavoro_dipendente"] = None
            warnings.append(f"{d['anno']}: {d['id']} has no text layer; that year's income is unknown, not partial")

    for year, y in years.items():
        n = len({_employer(cu, i) for i in y["cu_considerate"]})
        if n > 1:
            warnings.append(f"{year}: {n} employers; income is the sum of their CU")
        g = y["giorni_lavoro_dipendente"]
        if g and g < 365:
            warnings.append(f"{year}: {g} days of employment; the income covers part of the year")
        if g and g > 366:
            warnings.append(f"{year}: {g} days over all CU: jobs overlapped, days are not additive")
        if y["cu_escluse"]:
            warnings.append(f"{year}: {len(y['cu_escluse'])} CU left out ({y['cu_escluse'][0]['motivo']})")

    filed = [d for d in docs if d.get("tipo") == "730" and d["presentato"]]
    drafts = [d for d in docs if d.get("tipo") == "730" and not d["presentato"]]
    for d in drafts:
        warnings.append(f"{d['modello']}: precompilato never sent; not a tax return, its numbers are a proposal")
    for d in filed:
        if d["congiunta"]:
            warnings.append(f"{d['modello']}: joint return; figures are the {d['ruolo']}'s column only")
    return {
        "redditi_da_cu": dict(sorted(years.items(), reverse=True)),
        "dichiarazioni_730_presentate": [_brief(d) for d in filed],
        "730_non_presentati": [_brief(d) for d in drafts],
        "non_letti": [{"id": d["id"], "anno": d["anno"], "motivo": d["motivo"]} for d in docs if d.get("leggibile") is False],
    }, warnings


def _employer(cu: list[dict[str, Any]], doc_id: str) -> str:
    return next(d["sostituto"]["codice_fiscale"] for d in cu if d["id"] == doc_id)


def _brief(d: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "modello", "anno_imposta", "protocollo", "ruolo", "reddito_complessivo", "imposta_netta", "esito")
    return {k: d[k] for k in keys}


# --------------------------------------------------------------------------- values


def money(v: str | None) -> float | None:
    """'1.234,56' and '-412,00' -> float. The sign matters: negative is a credit."""
    if v is None or v.strip() in ("", "-"):
        return None
    s = v.strip().replace("€", "").replace(" ", "")
    if not re.fullmatch(r"-?\d{1,3}(\.\d{3})*,\d{2}", s):
        raise DocumentError(f"amount {v!r} is not in the Italian format", reason="layout_changed")
    return float(s.replace(".", "").replace(",", "."))


def _dash(v: str | None) -> str | None:
    return None if v is None or v.strip() in ("", "-") else v.strip()


def _date(v: str | None) -> str | None:
    if v is None:
        return None
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", v)
    if not m:
        raise DocumentError(f"date {v!r} is not dd/mm/yyyy", reason="layout_changed")
    return f"{m.group(3)}-{m.group(2)}-{m.group(1)}"


def _year(ls: list[Line], pattern: str) -> int:
    for line in ls[:4]:
        m = re.fullmatch(pattern, line.label)
        if m:
            return int(m.group(1))
    raise DocumentError("no 'Redditi YYYY' line near the top", reason="layout_changed")
