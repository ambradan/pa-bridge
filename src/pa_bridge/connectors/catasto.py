"""Agenzia delle Entrate cadastral map: which parcel is at this point.

Real public INSPIRE WMS, no auth. Learned by probing it, not from docs:

  * EPSG:4326 is rejected ("InvalidFormat"); EPSG:4258 works, and with WMS
    1.3.0 the BBOX axis order is lat,lon.
  * Only the text/html GetFeatureInfo carries attributes; GML returns a
    bounding box and nothing else. So this is HTML scraping.
  * The HTML template ships commented-out rows with placeholders like
    [BEGINLIFESPANVERSION]. An HTML parser that skips comments ignores them;
    a regex over the raw text doesn't.
  * A miss is a 200 whose body is literally "Content-Type: text/html".

What a miss MEANS is the part that matters to a lender, so a miss is followed
by one query on the sheet layer (CP.CadastralZoning):
  * sheet present, no parcel  -> the point is on a street/square/water inside a
    mapped sheet. Typical for a geocoded address: geocoders snap to the street.
  * no sheet either           -> AdE has no map here at all. In Trentino-Alto
    Adige that's because land is in the Libro fondiario (tavolare), not because
    the property doesn't exist.

Pass "lat,lon~20" to look for parcels within 20 m when the point misses. That
costs 8 extra requests to a public service, so it's opt-in, and the answer is
AMBIGUOUS with candidates, never a guessed "ok".
"""

from __future__ import annotations

import math
import re
from html.parser import HTMLParser
from typing import Any

import httpx

from .. import comuni
from ..envelope import Ambiguous, InvalidInput, NotFound, Provenance, SchemaDrift, SourceUnavailable
from ..http import make_client, request
from .base import Connector

URL = "https://wms.cartografia.agenziaentrate.gov.it/inspire/wms/ows01.php"
PARCEL, SHEET = "CP.CadastralParcel", "CP.CadastralZoning"
HALF_SIDE_DEG = 0.0003
PIXELS = 101
MAX_RADIUS_M = 50

# IT.AGE.PLA.<comune><sezione|_><foglio 4><allegato><sviluppo>.<particella>
#   E651_001100.48     Lodi Vecchio, no sezione, foglio 11, particella 48
#   M320B0016A0.56     Valsamoggia sezione B (ex comune), foglio 16, allegato A
#   E098A001800..962   Gorizia, particella ".962" = particella edificiale (tavolare)
_REFUSED = re.compile(r"^ERRX-\d+$")
_REF = re.compile(r"^(?P<comune>[A-Z]\d{3})(?P<sezione>[A-Z0-9_])(?P<foglio>\d{4})(?P<allegato>[0-9A-Z])(?P<sviluppo>[0-9A-Z])\.(?P<particella>.+)$")
_REQUIRED = ("NationalCadastralReference", "InspireId localId")
_SUBJECT = re.compile(r"^\s*(?P<lat>-?\d+(?:\.\d+)?)\s*,\s*(?P<lon>-?\d+(?:\.\d+)?)\s*(?:~\s*(?P<r>\d+))?\s*$")


class CatastoConnector(Connector):
    name = "catasto"
    source_id = "it.agenziaentrate.catasto.wms"

    def __init__(self, client: httpx.Client | None = None):
        self.client = client

    def subject(self, raw: str) -> dict[str, Any]:
        m = _SUBJECT.match(raw or "")
        if not m:
            raise InvalidInput(f"expected 'lat,lon' or 'lat,lon~radius_m' in decimal degrees, got {raw!r}")
        lat, lon = float(m["lat"]), float(m["lon"])
        if not (35.0 <= lat <= 47.5 and 6.0 <= lon <= 19.0):
            raise InvalidInput(f"{lat},{lon} is outside Italy")
        radius = int(m["r"]) if m["r"] else 0
        if radius > MAX_RADIUS_M:
            raise InvalidInput(f"search radius {radius} m is above {MAX_RADIUS_M} m; a wider search isn't a match any more")
        return {"type": "coordinates", "lat": round(lat, 6), "lon": round(lon, 6), "crs": "EPSG:4258", "search_radius_m": radius}

    def fetch(self, subject: dict[str, Any], prov: Provenance) -> tuple[dict[str, Any], list[str]]:
        lat, lon = subject["lat"], subject["lon"]
        client = self.client or make_client()
        try:
            html = self._query(client, lat, lon, PARCEL, prov)
            prov.record_raw(html)
            try:
                return parse(html)
            except NotFound:
                pass
            sheet = self._query(client, lat, lon, SHEET, prov)
            if not _TableRows.extract(sheet):
                _require_miss(sheet)
                raise _outside_coverage(lat, lon)
            if subject["search_radius_m"]:
                candidates = self._ring(client, lat, lon, subject["search_radius_m"], prov)
                if candidates:
                    raise Ambiguous(
                        f"no parcel exactly at the point; {len(candidates)} within {subject['search_radius_m']} m",
                        reason="nearby_candidates",
                        details={"candidates": candidates},
                    )
            raise NotFound(
                "the point is inside a mapped sheet but on no parcel: street, square or water. "
                "Geocoded addresses usually land on the street; retry with 'lat,lon~20' to list nearby parcels.",
                reason="no_parcel_at_point",
            )
        finally:
            if self.client is None:
                client.close()

    def _query(self, client: httpx.Client, lat: float, lon: float, layer: str, prov: Provenance) -> str:
        d = HALF_SIDE_DEG
        params = {
            "SERVICE": "WMS", "VERSION": "1.3.0", "REQUEST": "GetFeatureInfo",
            "LAYERS": layer, "QUERY_LAYERS": layer, "STYLES": "", "CRS": "EPSG:4258",
            "BBOX": f"{lat - d:.6f},{lon - d:.6f},{lat + d:.6f},{lon + d:.6f}",
            "WIDTH": PIXELS, "HEIGHT": PIXELS, "I": PIXELS // 2, "J": PIXELS // 2,
            "INFO_FORMAT": "text/html", "FORMAT": "image/png", "FEATURE_COUNT": 1,
        }
        resp = request(client, "GET", URL, params=params, prov=prov)
        if layer == PARCEL and prov.url is None:
            prov.url = str(resp.request.url)
        if resp.status_code != 200:
            # retries already spent on 502-504; any other status is the service failing, never "no parcel"
            raise SourceUnavailable(f"WMS answered HTTP {resp.status_code}", reason=f"http_{resp.status_code}")
        if "ServiceException" in resp.text:
            code, detail = _exception_parts(resp.text)
            text = f"{code}: {detail[:120]}" if detail else code
            if _REFUSED.match(detail):
                # Observed 27 Dec 2026: after a burst of ~50 requests the WMS answered the
                # same, previously accepted request with a bare "ERRX-2", HTTP 200, and kept
                # doing so while polled every 5 minutes. A malformed request gets "Richiesta ... non valida" instead.
                # So this is the service refusing us, not a format change: back off, don't page.
                raise SourceUnavailable(
                    f"WMS refused a well-formed request ({text}); seen after request bursts. Back off and retry later.",
                    reason="wms_refused",
                )
            raise SchemaDrift(f"WMS rejected the request: {text}")
        return resp.text

    def _ring(self, client, lat, lon, radius_m, prov) -> list[dict[str, Any]]:
        dlat = radius_m / 111_320
        dlon = radius_m / (111_320 * math.cos(math.radians(lat)))
        found: dict[str, dict[str, Any]] = {}
        for k in range(8):
            a = k * math.pi / 4
            plat, plon = lat + dlat * math.sin(a), lon + dlon * math.cos(a)
            try:
                data, _ = parse(self._query(client, plat, plon, PARCEL, prov))
            except NotFound:
                continue
            ref = data["national_cadastral_reference"]
            if ref not in found:
                found[ref] = data | {"probe": {"lat": round(plat, 6), "lon": round(plon, 6), "distance_m": radius_m}}
        return list(found.values())


def _outside_coverage(lat: float, lon: float) -> NotFound:
    if comuni.in_trentino_alto_adige_box(lat, lon):
        return NotFound(
            "the AdE cadastral map has nothing here, and the point is in Trentino-Alto Adige: land is in the "
            "Libro fondiario (sistema tavolare) of the Provincia autonoma, not in the AdE catasto. "
            "The property may well exist.",
            reason="outside_ade_coverage_tavolare",
        )
    return NotFound("the AdE cadastral map has no sheet here (sea, lake, or not mapped)", reason="outside_ade_coverage")


def _require_miss(html: str) -> None:
    """A miss is one exact body: the WMS prints its own header line and nothing else.

    Anything else without a table (an error page, a maintenance notice, a login wall)
    is not evidence that the map is empty here.
    """
    if "<table" in html.lower():
        raise SchemaDrift("WMS returned a table with no th/td pairs")
    if html.strip() not in ("", "Content-Type: text/html"):
        raise SchemaDrift(f"WMS answered a page that is neither a parcel nor the empty reply: {html.strip()[:80]!r}")


def parse(html: str) -> tuple[dict[str, Any], list[str]]:
    rows = _TableRows.extract(html)
    if not rows:
        _require_miss(html)
        raise NotFound("no cadastral parcel at this point")
    missing = [k for k in _REQUIRED if k not in rows]
    if missing:
        raise SchemaDrift(f"parcel table is missing {missing}; got {sorted(rows)}")

    warnings: list[str] = []
    ref = rows["NationalCadastralReference"]
    data: dict[str, Any] = {
        "national_cadastral_reference": ref,
        "inspire_id": rows["InspireId localId"],
        "label": rows.get("Label"),
        "comune_code": None, "comune": None, "provincia": None,
        "sezione": None, "foglio": None, "allegato": None, "sviluppo": None,
        "particella": None, "particella_tipo": None,
        "registry": "unknown",
    }
    m = _REF.match(ref)
    if not m:
        warnings.append(f"reference {ref!r} has an unknown layout; kept raw only")
        return data, warnings

    sezione = None if m["sezione"] == "_" else m["sezione"]
    c = comuni.lookup(m["comune"])
    registry = comuni.registry_for(m["comune"])
    particella = m["particella"]
    data.update(
        comune_code=m["comune"], comune=c.nome if c else None, provincia=c.provincia if c else None,
        sezione=sezione, foglio=int(m["foglio"]), allegato=m["allegato"], sviluppo=m["sviluppo"],
        particella=particella, registry=registry,
    )
    if c is None:
        warnings.append(f"comune code {m['comune']} is not in the current ISTAT list (merged or abolished comune?)")
    if sezione:
        warnings.append(
            f"this comune has sezioni censuarie (sezione {sezione}); after a merger they are often the former comuni. "
            "comune + foglio + particella is NOT unique here: always carry the sezione."
        )
    if registry == "tavolare":
        data["particella_tipo"] = "edificiale" if particella.startswith(".") else "fondiaria"
        warnings.append(
            "tavolare territory: the AdE map is drawn, but ownership and mortgages are in the Libro fondiario, "
            "not in AdE visure. Particelle are numbered differently (.962 = edificiale, 2873/1 = split)."
        )
    return data, warnings


class _TableRows(HTMLParser):
    """Collect <th>label</th><td>value</td> pairs. Comments are skipped by HTMLParser."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: dict[str, str] = {}
        self._cell: str | None = None
        self._buf: list[str] = []
        self._pending_th: str | None = None
        self._th_colspan = False

    @classmethod
    def extract(cls, html: str) -> dict[str, str]:
        p = cls()
        p.feed(html)
        p.close()
        return p.rows

    def handle_starttag(self, tag, attrs):
        if tag in ("th", "td"):
            self._cell, self._buf = tag, []
            self._th_colspan = tag == "th" and any(k == "colspan" for k, _ in attrs)
        elif tag == "tr":
            self._pending_th = None

    def handle_endtag(self, tag):
        if tag != self._cell:
            return
        text = " ".join("".join(self._buf).split())
        if tag == "th" and not self._th_colspan:
            self._pending_th = text
        elif tag == "td" and self._pending_th:
            self.rows[self._pending_th] = text
            self._pending_th = None
        self._cell = None

    def handle_data(self, data):
        if self._cell:
            self._buf.append(data)


def _exception_parts(xml: str) -> tuple[str, str]:
    code = re.search(r'code="([^"]+)"', xml)
    text = re.search(r"<!\[CDATA\[(.*?)\]\]>", xml, re.S)
    return (code.group(1) if code else "unknown"), (text.group(1).strip() if text else "")
