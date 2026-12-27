"""Belfiore codes -> comune, and which land registry actually holds ownership.

Data: ISTAT "Elenco comuni italiani" (CC BY 4.0), snapshot of 2026-12-27,
reduced to code/name/province/region in data/comuni_istat.csv.

The registry question matters for mortgages. In most of Italy ownership is in
the Agenzia delle Entrate catasto. In the territories that were Austro-Hungarian
it is in the Libro fondiario (sistema tavolare), kept by the Province autonome
of Trento and Bolzano or by the Region Friuli Venezia Giulia. In Trentino-Alto
Adige the AdE map has nothing at all; in Trieste, Gorizia and a few comuni
elsewhere it HAS parcels, so a lookup "works" and still points at the wrong
registry for ownership.
"""

from __future__ import annotations

import csv
from dataclasses import dataclass
from functools import lru_cache
from importlib.resources import files


@dataclass(frozen=True)
class Comune:
    belfiore: str
    nome: str
    provincia: str
    regione: str


# Whole provinces under the tavolare system.
TAVOLARE_PROVINCE = {"BZ", "TN", "TS", "GO"}
# Single comuni outside those provinces. NOT exhaustive: several comuni in the
# province of Udine are (partly) tavolare and aren't listed here. An unlisted
# comune gets registry "catasto", which is the common case, not a guarantee.
TAVOLARE_COMUNI = {
    "A266",  # Cortina d'Ampezzo (BL)
    "E622",  # Livinallongo del Col di Lana (BL)
    "C872",  # Colle Santa Lucia (BL)
    "E800",  # Magasa (BS)
    "L468",  # Valvestino (BS)
    "G406",  # Pedemonte (VI)
    "L057",  # Tarvisio (UD)
    "E847",  # Malborghetto Valbruna (UD)
}

# Rough box around Trentino-Alto Adige, used only when the AdE map returns
# nothing at all for a point (no parcel AND no sheet).
_TAA_BOX = (45.67, 10.38, 47.10, 12.48)  # lat_min, lon_min, lat_max, lon_max


@lru_cache(maxsize=1)
def _table() -> dict[str, Comune]:
    path = files("pa_bridge.data").joinpath("comuni_istat.csv")
    with path.open(encoding="utf-8", newline="") as f:
        return {r["belfiore"]: Comune(r["belfiore"], r["comune"], r["provincia"], r["regione"]) for r in csv.DictReader(f)}


def lookup(belfiore: str) -> Comune | None:
    return _table().get(belfiore.upper())


def registry_for(belfiore: str) -> str:
    c = lookup(belfiore)
    if belfiore.upper() in TAVOLARE_COMUNI or (c and c.provincia in TAVOLARE_PROVINCE):
        return "tavolare"
    return "catasto" if c else "unknown"


def in_trentino_alto_adige_box(lat: float, lon: float) -> bool:
    a, b, c, d = _TAA_BOX
    return a <= lat <= c and b <= lon <= d
