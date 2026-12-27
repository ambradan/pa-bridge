"""CU and 730 PDFs: the numbers are right only if the document is read the way it means."""

import io

import pytest
from pypdf import PdfReader

from pa_bridge import pdf_docs
from pa_bridge.connectors import run_connector
from pa_bridge.connectors.documenti_http import DocumentiHttpConnector
from pa_bridge.demo_portal import pdfs
from pa_bridge.envelope import Status


@pytest.fixture
def lucia(portal):
    env = run_connector(DocumentiHttpConnector(poll_s=0.05), pdfs.LUCIA)
    assert env.status is Status.OK, env.error
    return env


def doc(env, doc_id):
    return next(d for d in env.data["documenti"] if d["id"] == doc_id)


def test_two_employers_same_year_are_summed(lucia):
    y = lucia.data["riepilogo"]["redditi_da_cu"]["2025"]
    assert y["lavoro_dipendente"] == 37610.0  # 14.200 (Alfa) + 23.410 (Beta, corrected)
    assert y["cu_considerate"] == ["cu-2026-alfa", "cu-2026-beta-2"]
    assert any("2 employers" in w for w in lucia.warnings)


def test_corrected_cu_is_not_counted_twice(lucia):
    y = lucia.data["riepilogo"]["redditi_da_cu"]["2025"]
    assert [e["id"] for e in y["cu_escluse"]] == ["cu-2026-beta"]
    assert "issued earlier (2026-03-10)" in y["cu_escluse"][0]["motivo"]
    old, new = doc(lucia, "cu-2026-beta"), doc(lucia, "cu-2026-beta-2")
    assert old["sostituto"] == new["sostituto"] and new["data_rilascio"] == "2026-04-02"
    # calibration: summing every CU of the year would give the wrong figure this test guards against
    every = sum(d["lavoro_dipendente"] for d in lucia.data["documenti"] if d["tipo"] == "CU" and d.get("anno_imposta") == 2025)
    assert every == 60560.0 != y["lavoro_dipendente"]


def test_days_of_employment_are_reported_per_cu_and_flagged_when_partial(lucia):
    assert doc(lucia, "cu-2026-alfa")["giorni_lavoro_dipendente"] == 120
    assert lucia.data["riepilogo"]["redditi_da_cu"]["2025"]["giorni_lavoro_dipendente"] == 365
    only_alfa = [doc(lucia, "cu-2026-alfa")]
    _, warnings = pdf_docs.summarize(only_alfa)
    assert any("120 days" in w and "part of the year" in w for w in warnings)


def test_precompilato_never_sent_is_not_a_tax_return(lucia):
    r = lucia.data["riepilogo"]
    assert [d["id"] for d in r["730_non_presentati"]] == ["730-2026"]
    assert [d["id"] for d in r["dichiarazioni_730_presentate"]] == ["730-2025"]
    assert doc(lucia, "730-2026")["presentato"] is False and doc(lucia, "730-2026")["protocollo"] is None
    assert doc(lucia, "730-2026")["reddito_complessivo"] == 37610.0  # calibration: it does show numbers


def test_joint_return_reads_the_subjects_column(portal):
    env = run_connector(DocumentiHttpConnector(poll_s=0.05), pdfs.MARCO)
    assert env.status is Status.OK, env.error
    d = env.data["documenti"][0]
    assert d["congiunta"] and d["ruolo"] == "coniuge"
    assert (d["reddito_complessivo"], d["imposta_netta"]) == (21300.0, 3410.0)  # not Lucia's 36.900 / 7.950


def test_negative_result_is_a_credit_not_tax_due(lucia):
    assert doc(lucia, "730-2025")["esito"] == {"tipo": "credito", "importo": 412.0}
    assert pdf_docs.money("-412,00") == -412.0 and pdf_docs.money("1.234,56") == 1234.56


def test_joint_return_spouse_owes_while_declarant_gets_a_refund(portal):
    env = run_connector(DocumentiHttpConnector(poll_s=0.05), pdfs.MARCO)
    assert env.data["documenti"][0]["esito"] == {"tipo": "debito", "importo": 120.0}


def test_scanned_cu_is_unread_and_its_year_unknown_not_zero(lucia):
    r = lucia.data["riepilogo"]
    assert [d["id"] for d in r["non_letti"]] == ["cu-2025-scan"]
    y = r["redditi_da_cu"]["2024"]
    assert y["completo"] is False and y["lavoro_dipendente"] is None


def test_unread_cu_makes_a_year_with_other_cu_unknown_too():
    readable = pdf_docs.parse(pdfs.render(pdfs.LUCIA, "cu-2026-alfa"), pdfs.LUCIA) | {"id": "a", "anno": 2025}
    scan = pdf_docs.parse(pdfs.render(pdfs.LUCIA, "cu-2025-scan"), pdfs.LUCIA) | {"id": "s", "anno": 2025}
    summary, _ = pdf_docs.summarize([readable, scan])
    assert summary["redditi_da_cu"]["2025"]["lavoro_dipendente"] is None  # not 14.200: one CU is missing


def test_text_order_is_not_reading_order():
    data = pdfs.render(pdfs.LUCIA, "cu-2026-beta-2")
    naive = PdfReader(io.BytesIO(data)).pages[1].extract_text().splitlines()
    label = next(i for i, line in enumerate(naive) if "tempo determinato" in line)
    value = next(i for i, line in enumerate(naive) if "23.410,00" in line)
    # calibration: in plain text the amounts come after the whole form, with nothing saying which box
    assert value - label > 200
    d = pdf_docs.parse(data, pdfs.LUCIA)
    assert (d["tempo_determinato"], d["tempo_indeterminato"], d["pensione"]) == (23410.0, None, None)


def test_document_of_someone_else_is_rejected():
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs.render(pdfs.LUCIA, "cu-2026-alfa"), pdfs.MARCO)
    assert e.value.reason == "other_person"


def test_unknown_document_and_changed_layout_are_errors_not_empty_data():
    page = pdfs.Page()
    page.text(50, 800, "ESTRATTO CONTO PREVIDENZIALE")
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs.write_pdf([page]), pdfs.LUCIA)
    assert e.value.reason == "unknown_document"
    page = pdfs.Page()  # a CU, re-typeset by someone: not the official form
    page.text(50, 800, "CERTIFICAZIONE UNICA 2026")
    page.text(50, 784, "Redditi 2025")
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(pdfs.write_pdf([page, page]), pdfs.LUCIA)
    assert e.value.reason == "layout_changed" and "labels of the 2026 form" in str(e.value)


def test_not_a_pdf_is_an_error():
    with pytest.raises(pdf_docs.DocumentError) as e:
        pdf_docs.parse(b"<html>manutenzione</html>", pdfs.LUCIA)
    assert e.value.reason == "not_a_pdf"


def test_every_pdf_is_hashed_and_downloaded_once(portal, lucia):
    assert portal.counters["pdf_downloads"] == 6
    for d in lucia.data["documenti"]:
        import hashlib

        assert d["sha256"] == hashlib.sha256(pdfs.render(pdfs.LUCIA, d["id"])).hexdigest()


def test_maintenance_during_documents_is_unavailable(portal):
    portal.maintenance = True
    env = run_connector(DocumentiHttpConnector(poll_s=0.05), pdfs.LUCIA)
    assert env.status is Status.SOURCE_UNAVAILABLE and env.reason == "maintenance"


def test_empty_cell_in_first_column_does_not_shift_the_spouse():
    j = dict(pdfs.JOINT_730, persone=[dict(pdfs.JOINT_730["persone"][0], imposta_netta=None), pdfs.JOINT_730["persone"][1]])
    data = pdfs._730(j)
    assert pdf_docs.parse(data, pdfs.LUCIA)["imposta_netta"] is None
    assert pdf_docs.parse(data, pdfs.MARCO)["imposta_netta"] == 3410.0
