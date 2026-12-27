"""The CU on the official 2026 form (Agenzia delle Entrate), as payroll software prints it.

The demo portal prints invented data into the real form; the reader finds it by
subtracting the blank form. These tests try to break that: values printed a bit
off, a box the reader doesn't know, a page from another person, a different form.
"""

import hashlib
import io
import re

import pytest
from pypdf import PdfReader, PdfWriter

from pa_bridge import pdf_docs
from pa_bridge.demo_portal import pdfs

FORM_SHA256 = "a7af6b6e2c65a4746eb50dd345b1000efae29c246d5833117adbc0370ea544e1"


def test_the_form_is_the_one_published_by_the_agenzia():
    form = pdfs.CU_TEMPLATE.read_bytes()
    assert hashlib.sha256(form).hexdigest() == FORM_SHA256
    provenance = (pdfs.CU_TEMPLATE.parent / "PROVENIENZA.md").read_text()
    assert FORM_SHA256 in provenance and "15 gennaio 2026" in provenance and "agenziaentrate.gov.it" in provenance


def test_fixed_term_income_is_in_point_2_not_point_1():
    d = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA_FIX), pdfs.LUCIA)
    assert (d["tempo_indeterminato"], d["tempo_determinato"], d["lavoro_dipendente"]) == (None, 23410.0, 23410.0)
    both = pdf_docs.parse(pdfs._cu(pdfs.CU_ALFA | {"determinato": 1000.0}), pdfs.LUCIA)
    assert both["lavoro_dipendente"] == 15200.0  # 14.200 open-ended + 1.000 fixed-term, same employer


def test_every_field_lands_in_its_box():
    d = pdf_docs.parse(pdfs._cu(pdfs.CU_ALFA), pdfs.LUCIA)
    assert d["anno_imposta"] == 2025 and d["data_rilascio"] == "2026-03-12"
    assert d["sostituto"] == {"codice_fiscale": pdfs.ALFA["codice_fiscale"], "denominazione": pdfs.ALFA["denominazione"]}
    assert d["percipiente"] == {"codice_fiscale": pdfs.LUCIA, "cognome": "NERI", "nome": "LUCIA"}
    assert (d["giorni_lavoro_dipendente"], d["data_cessazione"], d["ritenute_irpef"]) == (120, "2025-04-30", 2130.0)
    assert d["punti_non_letti"] == []


@pytest.mark.parametrize("dx,dy", [(-3, 0), (0, -2.5), (0, 2.5), (-30, 0)])
def test_values_printed_a_little_off_are_still_read(monkeypatch, dx, dy):
    # payroll programs don't agree to the point: shifted, or left-aligned instead of right-aligned
    shifted = {k: (r + dx, y + dy) for k, (r, y) in pdfs._P2_AMOUNTS.items()}
    monkeypatch.setattr(pdfs, "_P2_AMOUNTS", shifted)
    d = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA_FIX), pdfs.LUCIA)
    assert (d["tempo_determinato"], d["ritenute_irpef"]) == (23410.0, 4990.0)


def test_a_filled_box_the_reader_does_not_know_is_reported_not_dropped():
    d = pdf_docs.parse(pdfs._cu(pdfs.CU_ALFA | {"franchi": 3100.0}), pdfs.LUCIA)
    assert d["punti_non_letti"] == ["page 2, point 12"]  # income paid in Swiss francs (Campione d'Italia)
    _, warnings = pdf_docs.summarize([d | {"id": "x", "anno": 2025}])
    assert any("boxes not read here (page 2, point 12)" in w for w in warnings)


def test_same_employer_same_date_is_unknown_not_a_sum():
    a = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA), pdfs.LUCIA) | {"id": "a", "anno": 2025}
    b = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA_FIX | {"data_rilascio": "10/03/2026"}), pdfs.LUCIA) | {"id": "b", "anno": 2025}
    summary, warnings = pdf_docs.summarize([a, b])
    y = summary["redditi_da_cu"]["2025"]
    assert y["lavoro_dipendente"] is None and y["completo"] is False and len(y["cu_escluse"]) == 2
    assert any("same date" in w for w in warnings)


def test_page_two_of_someone_else_is_inconsistent():
    lucia = PdfReader(io.BytesIO(pdfs._cu(pdfs.CU_ALFA)))
    other = PdfReader(io.BytesIO(pdfs._cu(pdfs.CU_ALFA | {"percipiente": pdfs.MARCO})))
    w = PdfWriter()
    w.add_page(lucia.pages[0])
    w.add_page(other.pages[1])
    out = io.BytesIO()
    w.write(out)
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(out.getvalue(), pdfs.LUCIA)
    assert e.value.reason == "inconsistent"


def test_a_cu_on_another_years_form_is_not_guessed():
    # the 2026 form, with the year in the header changed: a stand-in for next year's layout
    w = PdfWriter(clone_from=io.BytesIO(pdfs._cu(pdfs.CU_ALFA)))
    page = w.pages[0]
    content = page.get_contents()
    data = content.get_data()
    assert data.count(b"2026") >= 1  # calibration: the header year is in the stream
    content.set_data(data.replace(b"2026", b"2027"))
    page.replace_contents(content)
    out = io.BytesIO()
    w.write(out)
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(out.getvalue(), pdfs.LUCIA)
    assert e.value.reason == "layout_changed"


def test_wrong_year_in_the_box_is_inconsistent():
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs._cu(pdfs.CU_ALFA | {"anno_imposta": 2024}), pdfs.LUCIA)
    assert e.value.reason == "inconsistent"


def test_blank_form_reads_as_nothing_filled_not_as_zero():
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs.CU_TEMPLATE.read_bytes(), pdfs.LUCIA)
    assert e.value.reason == "other_person" and "None" in str(e.value)
    assert re.search(r"CU is for None", str(e.value))


def test_the_later_cu_wins_whatever_order_the_portal_lists_them_in():
    old = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA), pdfs.LUCIA) | {"id": "old", "anno": 2025}
    new = pdf_docs.parse(pdfs._cu(pdfs.CU_BETA_FIX), pdfs.LUCIA) | {"id": "new", "anno": 2025}
    for docs in ([old, new], [new, old]):
        y = pdf_docs.summarize(docs)[0]["redditi_da_cu"]["2025"]
        assert (y["cu_considerate"], y["lavoro_dipendente"]) == (["new"], 23410.0)
