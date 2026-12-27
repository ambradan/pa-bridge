"""EU VIES: is this partita IVA active, and who holds it.

Real public endpoint, no auth. VIES is a front for each member state's own
system, so "the Italian node is down" is a normal answer and comes back as a
200 with `userError` set, not as an HTTP error. That case must not look like
"invalid VAT number" to the bank.
"""

from __future__ import annotations

import re
from typing import Any

import httpx

from ..envelope import NotFound, Provenance, SchemaDrift, SourceUnavailable
from ..http import make_client, request
from ..validators import normalize_piva
from .base import Connector

URL = "https://ec.europa.eu/taxation_customs/vies/rest-api/ms/IT/vat/{piva}"

# userError values that mean "the member state could not answer", not "the number is bad"
_UNAVAILABLE = {"MS_UNAVAILABLE", "MS_MAX_CONCURRENT_REQ", "SERVICE_UNAVAILABLE", "TIMEOUT", "GLOBAL_MAX_CONCURRENT_REQ"}
_VAT_GROUP = re.compile(r"\bGRUPPO\s+IVA\b")
_ADDRESS_TAIL = re.compile(r"^(?P<cap>\d{5})\s+(?P<city>.+?)\s+(?P<prov>[A-Z]{2})$")


class ViesConnector(Connector):
    name = "vies"
    source_id = "eu.vies.it"

    def __init__(self, client: httpx.Client | None = None):
        self.client = client

    def subject(self, raw: str) -> dict[str, Any]:
        return {"type": "partita_iva", "value": normalize_piva(raw)}

    def fetch(self, subject: dict[str, Any], prov: Provenance) -> tuple[dict[str, Any], list[str]]:
        url = URL.format(piva=subject["value"])
        prov.url = url
        client = self.client or make_client()
        try:
            resp = request(client, "GET", url, prov=prov)
        finally:
            if self.client is None:
                client.close()
        prov.record_raw(resp.content)
        if resp.status_code >= 400:
            raise SourceUnavailable(f"VIES answered HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError as e:
            raise SchemaDrift(f"VIES did not return JSON: {e}") from e
        return parse(body)


def parse(body: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    for key in ("isValid", "userError"):
        if key not in body:
            raise SchemaDrift(f"VIES response has no {key!r}; keys={sorted(body)}")
    user_error = body["userError"]
    if user_error in _UNAVAILABLE:
        raise SourceUnavailable(f"VIES: Italian node unavailable ({user_error})")
    if not body["isValid"]:
        # Italian operators join VIES on request (art. 35 DPR 633/72). "Not in
        # VIES" is not "doesn't exist" and not "ceased": forfettari and purely
        # domestic businesses are routinely absent, and so is a company that
        # joined a Gruppo IVA (its own number stops being valid).
        raise NotFound(
            f"not registered in VIES ({user_error}). This does NOT mean the partita IVA doesn't exist "
            "or has ceased: VIES enrolment is optional for Italian operators, and members of a Gruppo IVA "
            "lose their own number. Ask Agenzia delle Entrate's register for existence/cessation."
        )

    warnings: list[str] = []
    name = _clean(body.get("name"))
    raw_address = body.get("address") or ""
    lines = [ln.strip() for ln in raw_address.splitlines() if ln.strip()]
    address: dict[str, Any] = {"raw": raw_address.strip() or None, "street": None, "cap": None, "city": None, "province": None}
    if lines:
        address["street"] = lines[0]
        m = _ADDRESS_TAIL.match(lines[-1]) if len(lines) > 1 else None
        if m:
            address.update(cap=m["cap"], city=m["city"], province=m["prov"])
        else:
            warnings.append("address: could not split CAP/city/province, kept raw")
    if name is None:
        warnings.append("name: VIES withheld the holder name")
    vat_group = bool(name and _VAT_GROUP.search(name.upper()))
    if vat_group:
        # Since 2019 a group of companies can share one partita IVA. VIES then
        # names the group, not the company the bank is lending to; matching the
        # borrower's name against it fails, or worse, "succeeds" on the parent.
        warnings.append(
            "this partita IVA belongs to a Gruppo IVA: the name is the group's, not the member company's. "
            "Identify the borrower by its own codice fiscale."
        )
    return (
        {
            "partita_iva": body.get("vatNumber"),
            "active": True,
            "name": name,
            "vat_group": vat_group,
            "address": address,
            "checked_at": body.get("requestDate"),
        },
        warnings,
    )


def _clean(v: Any) -> str | None:
    if not isinstance(v, str):
        return None
    v = v.strip()
    return None if v in {"", "---"} else v
