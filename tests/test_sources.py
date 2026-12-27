"""VIES and catasto parsers against responses recorded from the real services."""

import json

import httpx
import pytest

from pa_bridge.connectors import run_connector
from pa_bridge.connectors import catasto, vies
from pa_bridge.envelope import NotFound, SchemaDrift, SourceUnavailable, Status


# ---- VIES -----------------------------------------------------------------

def test_vies_valid_recorded(fixture_text):
    data, warnings = vies.parse(json.loads(fixture_text("vies_valid.json")))
    assert data["name"] == "TIM S.P.A."
    assert data["address"] == {
        "raw": "VIA GAETANO NEGRI 1 \n20123 MILANO MI",
        "street": "VIA GAETANO NEGRI 1",
        "cap": "20123",
        "city": "MILANO",
        "province": "MI",
    }
    assert warnings == []


def test_vies_invalid_is_not_found(fixture_text):
    with pytest.raises(NotFound):
        vies.parse(json.loads(fixture_text("vies_invalid.json")))


def test_not_in_vies_is_not_inexistent(fixture_text):
    # Recorded: Intesa Sanpaolo S.p.A.'s own codice fiscale. A real bank, "invalid" for VIES,
    # because it is inside a Gruppo IVA. The message must not read as "doesn't exist".
    with pytest.raises(NotFound) as ei:
        vies.parse(json.loads(fixture_text("vies_group_member_cf.json")))
    assert "does NOT mean" in str(ei.value)


@pytest.mark.parametrize("fx,name", [("vies_group_prefix.json", "GRUPPO IVA INTESA SANPAOLO"), ("vies_group_suffix.json", "MEDIOBANCA GRUPPO IVA")])
def test_vat_group_is_flagged(fixture_text, fx, name):
    data, warnings = vies.parse(json.loads(fixture_text(fx)))
    assert data["name"] == name and data["vat_group"] is True
    assert any("Gruppo IVA" in w for w in warnings)


def test_plain_company_is_not_a_vat_group(fixture_text):
    data, _ = vies.parse(json.loads(fixture_text("vies_valid.json")))
    assert data["vat_group"] is False


def test_vies_node_down_is_unavailable_not_invalid(fixture_text):
    # VIES answers 200 when the Italian node is down. Treating that as "invalid
    # number" would tell a bank a real company doesn't exist.
    body = json.loads(fixture_text("vies_invalid.json")) | {"userError": "MS_UNAVAILABLE"}
    with pytest.raises(SourceUnavailable):
        vies.parse(body)


def test_vies_drift():
    with pytest.raises(SchemaDrift):
        vies.parse({"valid": True, "name": "X"})


def test_vies_odd_address_keeps_raw_and_warns(fixture_text):
    body = json.loads(fixture_text("vies_valid.json")) | {"address": "VIA ROMA 1\nSOMEWHERE"}
    data, warnings = vies.parse(body)
    assert data["address"]["raw"] == "VIA ROMA 1\nSOMEWHERE" and data["address"]["cap"] is None
    assert warnings


def test_vies_end_to_end_with_transport(fixture_text):
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return httpx.Response(200, text=fixture_text("vies_valid.json"))

    env = run_connector(vies.ViesConnector(httpx.Client(transport=httpx.MockTransport(handler))), "IT00488410010")
    assert env.status is Status.OK
    assert calls == ["/taxation_customs/vies/rest-api/ms/IT/vat/00488410010"]
    assert env.provenance.raw_sha256 and env.provenance.requests_sent == 1


def test_vies_bad_checksum_sends_nothing():
    def handler(req):
        raise AssertionError("no request should be sent")

    env = run_connector(vies.ViesConnector(httpx.Client(transport=httpx.MockTransport(handler))), "00488410011")
    assert env.status is Status.INVALID_INPUT and env.provenance.requests_sent == 0


# ---- catasto --------------------------------------------------------------

def test_catasto_parcel_recorded(fixture_text):
    data, warnings = catasto.parse(fixture_text("catasto_parcel.html"))
    assert data["national_cadastral_reference"] == "E651_001100.48"
    assert (data["comune_code"], data["foglio"], data["particella"]) == ("E651", 11, "48")
    assert warnings == []


def test_catasto_ignores_commented_template_rows(fixture_text):
    html = fixture_text("catasto_parcel.html")
    assert "[BEGINLIFESPANVERSION]" in html  # calibration: the trap is really in the recording
    data, _ = catasto.parse(html)
    assert all("[" not in str(v) for v in data.values())


def test_catasto_empty_is_not_found(fixture_text):
    # Real quirk: on a miss the body is literally the CGI header "Content-Type: text/html".
    with pytest.raises(NotFound):
        catasto.parse(fixture_text("catasto_empty.html"))


def test_catasto_table_without_reference_is_drift(fixture_text):
    html = fixture_text("catasto_parcel.html").replace("NationalCadastralReference", "NatRef")
    with pytest.raises(SchemaDrift):
        catasto.parse(html)


def test_catasto_unknown_reference_layout_warns(fixture_text):
    html = fixture_text("catasto_parcel.html").replace("E651_001100.48</td>", "XYZ-48</td>")
    data, warnings = catasto.parse(html)
    assert data["national_cadastral_reference"] == "XYZ-48" and data["foglio"] is None and warnings


def test_catasto_service_exception_is_drift(fixture_text):
    def handler(req):
        return httpx.Response(200, text=fixture_text("catasto_exception.xml"))

    env = run_connector(catasto.CatastoConnector(httpx.Client(transport=httpx.MockTransport(handler))), "45.3,9.45")
    assert env.status is Status.SCHEMA_DRIFT and "InvalidFormat" in env.error


def test_catasto_sends_lat_lon_order_and_4258(fixture_text):
    seen = {}

    def handler(req):
        seen.update(dict(req.url.params))
        return httpx.Response(200, text=fixture_text("catasto_parcel.html"))

    run_connector(catasto.CatastoConnector(httpx.Client(transport=httpx.MockTransport(handler))), "45.3, 9.45")
    assert seen["CRS"] == "EPSG:4258"
    assert seen["BBOX"].startswith("45.2997")  # latitude first under WMS 1.3.0


# ---- live (opt-in) --------------------------------------------------------

@pytest.mark.live
def test_live_vies():
    env = run_connector(vies.ViesConnector(), "00488410010")
    assert env.status is Status.OK and env.data["name"]


@pytest.mark.live
def test_live_catasto():
    env = run_connector(catasto.CatastoConnector(), "45.3000,9.4500")
    assert env.status is Status.OK and env.data["comune_code"] == "E651"


# ---- catasto: what a parcel reference means ---------------------------------
# References below were read live from the AdE WMS on 27 Dec 2026 (see README).
# They are grafted into the recorded Lodi Vecchio response, so the HTML shape is
# real and only the reference string changes.

def _parcel_with(fixture_text, ref):
    html = fixture_text("catasto_parcel.html")
    assert "E651_001100.48</td>" in html  # calibration: the graft point exists
    return html.replace("E651_001100.48</td>", f"{ref}</td>")


def test_ordinary_catasto_parcel_has_no_registry_warning(fixture_text):
    data, warnings = catasto.parse(fixture_text("catasto_parcel.html"))
    assert data["registry"] == "catasto" and data["comune"] == "Lodi Vecchio" and data["particella_tipo"] is None
    assert warnings == []


@pytest.mark.parametrize("ref,comune,sezione,particella,tipo", [
    ("L424A001700.2873/1", "Trieste", "A", "2873/1", "fondiaria"),
    ("E098A001800..962", "Gorizia", "A", ".962", "edificiale"),
    ("A266_006900.8969/2", "Cortina d'Ampezzo", None, "8969/2", "fondiaria"),
])
def test_tavolare_parcel_points_to_the_libro_fondiario(fixture_text, ref, comune, sezione, particella, tipo):
    data, warnings = catasto.parse(_parcel_with(fixture_text, ref))
    assert (data["comune"], data["sezione"], data["particella"]) == (comune, sezione, particella)
    assert data["registry"] == "tavolare" and data["particella_tipo"] == tipo
    assert any("Libro fondiario" in w for w in warnings)


def test_cortina_is_tavolare_although_veneto(fixture_text):
    # A province-level rule (BZ/TN/TS/GO) misses it: Cortina is in Belluno.
    data, _ = catasto.parse(_parcel_with(fixture_text, "A266_006900.8969/2"))
    assert data["provincia"] == "BL" and data["registry"] == "tavolare"


@pytest.mark.parametrize("ref,sezione,foglio,particella", [
    ("M320B0016A0.56", "B", 16, "56"),     # Bazzano
    ("M320C000900.232", "C", 9, "232"),    # Crespellano
    ("M320D002000.159", "D", 20, "159"),   # Monteveglio
])
def test_merged_comune_keeps_the_sezione(fixture_text, ref, sezione, foglio, particella):
    data, warnings = catasto.parse(_parcel_with(fixture_text, ref))
    assert data["comune"] == "Valsamoggia" and data["registry"] == "catasto"
    assert (data["sezione"], data["foglio"], data["particella"]) == (sezione, foglio, particella)
    assert any("NOT unique" in w for w in warnings)


# ---- catasto: what an empty answer means ------------------------------------
# The sheet (CadastralZoning) answer below is a minimal th/td table: the
# connector only asks whether a sheet exists. Replace with a recording.
_SHEET = "<table><tr><th>Label</th><td>1246</td></tr></table>"


def _wms(fixture_text, parcels_at=None):
    """Fake WMS: no parcel at the centre; a sheet if `sheet`; parcels at ring points."""
    calls = []

    def handler(req):
        p = dict(req.url.params)
        calls.append(p["LAYERS"])
        lat = sum(map(float, p["BBOX"].split(",")[0::2])) / 2
        if p["LAYERS"] == "CP.CadastralZoning":
            return httpx.Response(200, text=_SHEET if parcels_at is not None else fixture_text("catasto_empty.html"))
        if parcels_at and abs(lat - parcels_at[0]) > 1e-6:  # off-centre probe of the ring
            return httpx.Response(200, text=_parcel_with(fixture_text, parcels_at[1]))
        return httpx.Response(200, text=fixture_text("catasto_empty.html"))

    return httpx.Client(transport=httpx.MockTransport(handler)), calls


@pytest.mark.parametrize("subject,reason", [
    ("46.4983,11.3548", "outside_ade_coverage_tavolare"),  # Bolzano: real answer was empty on both layers
    ("43.0,10.0", "outside_ade_coverage"),                  # Tyrrhenian sea
])
def test_no_sheet_is_outside_coverage_not_missing_property(fixture_text, subject, reason):
    client, calls = _wms(fixture_text)
    env = run_connector(catasto.CatastoConnector(client), subject)
    assert env.status is Status.NOT_FOUND and env.reason == reason
    assert calls == ["CP.CadastralParcel", "CP.CadastralZoning"]


def test_street_point_is_no_parcel_and_suggests_a_radius(fixture_text):
    client, calls = _wms(fixture_text, parcels_at=(45.30351, "E651_001100.48"))
    env = run_connector(catasto.CatastoConnector(client), "45.30351,9.417")
    assert env.status is Status.NOT_FOUND and env.reason == "no_parcel_at_point" and "~20" in env.error
    assert len(calls) == 2  # no ring unless asked: it costs 8 requests


def test_radius_lists_candidates_instead_of_picking_one(fixture_text):
    client, calls = _wms(fixture_text, parcels_at=(45.30351, "E651_001100.48"))
    env = run_connector(catasto.CatastoConnector(client), "45.30351,9.417~12")
    assert env.status is Status.AMBIGUOUS and env.reason == "nearby_candidates"
    assert [c["national_cadastral_reference"] for c in env.details["candidates"]] == ["E651_001100.48"]
    assert len(calls) == 2 + 8 and env.data is None


def test_radius_is_capped():
    env = run_connector(catasto.CatastoConnector(httpx.Client(transport=httpx.MockTransport(lambda r: 1 / 0))), "45.3,9.4~500")
    assert env.status is Status.INVALID_INPUT and env.provenance.requests_sent == 0


def test_wms_refusing_a_good_request_is_unavailable_not_drift(fixture_text):
    # Recorded 27 Dec 2026, 13:01: the same request that returned a parcel in the morning.
    def handler(req):
        return httpx.Response(200, text=fixture_text("catasto_refused_errx.xml"))

    env = run_connector(catasto.CatastoConnector(httpx.Client(transport=httpx.MockTransport(handler))), "45.3,9.45")
    assert env.status is Status.SOURCE_UNAVAILABLE and env.reason == "wms_refused"
