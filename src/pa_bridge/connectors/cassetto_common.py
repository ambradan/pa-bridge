"""What both cassetto connectors share: input, the SPID outcomes, and the output contract.

The browser connector and the HTTP connector read the same portal two ways.
They must return byte-identical `data`, and the test suite checks that they do.
"""

from __future__ import annotations

import os
import re
from typing import Any

from ..envelope import AuthFailed, SchemaDrift
from ..validators import normalize_cf

FIELDS = ("anno", "modello", "tipo", "reddito_complessivo", "imposta_netta", "data_presentazione", "protocollo")
_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MODEL_YEAR = re.compile(r"(\d{4})")
_MISSING = {"", "\u2014", "-", "--", "n.d.", "nd"}


def base_url() -> str:
    return os.environ.get("PF_BASE_URL", "http://127.0.0.1:8765").rstrip("/")


# How the connectors answer the SPID step. These are the customer's decisions, so
# none of them is retried automatically: every new attempt is a new notification
# on the customer's phone.
CONSENT_REASONS = {
    "consent_denied": "the customer refused the SPID request on their phone",
    "consent_expired": "the SPID request expired before the customer answered",
    "consent_timeout": "no answer from the customer while we waited",
    "spid_level_insufficient": "the customer's SPID is level 1; this source needs level 2",
}


def consent_failure(reason: str, extra: str = "") -> AuthFailed:
    return AuthFailed(
        f"{CONSENT_REASONS[reason]}{extra}",
        reason=reason,
        details={"retry": "only on a new request from the customer; never resend automatically"},
    )


def subject(raw: str) -> dict[str, Any]:
    return {"type": "codice_fiscale", "value": normalize_cf(raw)}


def normalize_rows(rows: list[dict[str, Any]], expected_total: int | None) -> tuple[dict[str, Any], list[str]]:
    """Turn the portal's rows into something a credit model can't misread.

    * The portal's `anno` is the MODEL year: 730/2026 carries 2025 income.
      Output says `anno_imposta` and `anno_modello`, never a bare `anno`.
    * An integrativa replaces the earlier return for the same tax year. Summing
      every row counts that year twice; taking the first row takes the wrong one.
      `per_anno_imposta` holds only the effective return per year.
    * "\u2014" / null means "not there", not 0.00. They stay null.
    """
    warnings: list[str] = []
    out = []
    for i, row in enumerate(rows):
        missing = [f for f in FIELDS if f not in row]
        if missing:
            extra = sorted(set(row) - set(FIELDS))
            raise SchemaDrift(f"row {i}: missing {missing}; unexpected {extra}")
        try:
            anno_modello = int(row["anno"])
            item = {
                "anno_imposta": anno_modello - 1,
                "anno_modello": anno_modello,
                "modello": str(row["modello"]),
                "tipo": str(row["tipo"]).lower(),
                "reddito_complessivo": _money(row["reddito_complessivo"]),
                "imposta_netta": _money(row["imposta_netta"]),
                "data_presentazione": str(row["data_presentazione"]),
                "protocollo": str(row["protocollo"]),
            }
        except (TypeError, ValueError) as e:
            raise SchemaDrift(f"row {i}: value has an unexpected format: {e}") from e
        if not _DATE.match(item["data_presentazione"]):
            raise SchemaDrift(f"row {i}: data_presentazione {item['data_presentazione']!r} is not ISO")
        m = _MODEL_YEAR.search(item["modello"])
        if not m or int(m.group(1)) != anno_modello:
            # if this fires, the portal changed what `anno` means and every year above is off by one
            raise SchemaDrift(f"row {i}: model {item['modello']!r} doesn't match anno {anno_modello}")
        if int(item["data_presentazione"][:4]) < anno_modello:
            raise SchemaDrift(f"row {i}: filed in {item['data_presentazione'][:4]}, before its model year {anno_modello}")
        if item["reddito_complessivo"] is None:
            warnings.append(f"{item['anno_imposta']}: reddito complessivo not shown by the portal")
        out.append(item)

    if expected_total is not None and expected_total != len(out):
        raise SchemaDrift(f"portal announced {expected_total} declarations, read {len(out)}")

    by_year: dict[int, list[dict[str, Any]]] = {}
    for item in out:
        by_year.setdefault(item["anno_imposta"], []).append(item)
    effective: dict[str, dict[str, Any]] = {}
    for year, items in by_year.items():
        items.sort(key=lambda r: (r["data_presentazione"], r["protocollo"]))
        latest = items[-1]
        for it in items:
            it["effective"] = it is latest
            it["superseded_by"] = None if it is latest else latest["protocollo"]
        if len(items) > 1:
            warnings.append(
                f"{year}: {len(items)} returns filed ({', '.join(r['tipo'] for r in items)}); "
                f"the {latest['tipo']} of {latest['data_presentazione']} is the effective one"
            )
        effective[str(year)] = {k: latest[k] for k in ("reddito_complessivo", "imposta_netta", "modello", "tipo", "protocollo")}
        if latest["imposta_netta"] is None:
            warnings.append(f"{year}: no imposta netta on the return (incapienza?); null, not 0")

    out.sort(key=lambda r: (r["anno_imposta"], r["data_presentazione"]), reverse=True)
    return {
        "dichiarazioni": out,
        "per_anno_imposta": dict(sorted(effective.items(), reverse=True)),
        "count": len(out),
        "currency": "EUR",
    }, warnings


def _money(v: Any) -> float | None:
    """Accept 45123.4 from JSON, '45.123,40' from an Italian-locale DOM, and null/'\u2014' as missing."""
    if v is None:
        return None
    if isinstance(v, bool):
        raise ValueError(f"boolean where an amount was expected: {v!r}")
    if isinstance(v, (int, float)):
        return round(float(v), 2)
    s = str(v).strip().replace("\u00a0", "").replace("\u20ac", "").strip()
    if s.lower() in _MISSING:
        return None
    if re.fullmatch(r"-?\d{1,3}(\.\d{3})*(,\d+)?|-?\d+(,\d+)?", s):
        s = s.replace(".", "").replace(",", ".")
    return round(float(s), 2)
