"""Local checks on Italian identifiers.

Rejecting a mistyped partita IVA or codice fiscale here costs nothing; sending
it costs a request against a rate-limited public system and returns an answer
that looks like "not found", which is a different fact.
"""

from __future__ import annotations

import re

from .envelope import InvalidInput

_PIVA_RE = re.compile(r"^\d{11}$")
_CF_RE = re.compile(r"^[A-Z]{6}[0-9LMNPQRSTUV]{2}[A-EHLMPRST][0-9LMNPQRSTUV]{2}[A-Z][0-9LMNPQRSTUV]{3}[A-Z]$")

_CF_ODD = {
    **dict(zip("0123456789", [1, 0, 5, 7, 9, 13, 15, 17, 19, 21])),
    **dict(
        zip(
            "ABCDEFGHIJKLMNOPQRSTUVWXYZ",
            [1, 0, 5, 7, 9, 13, 15, 17, 19, 21, 2, 4, 18, 20, 11, 3, 6, 8, 12, 14, 16, 10, 22, 25, 24, 23],
        )
    ),
}
_CF_EVEN = {**{str(i): i for i in range(10)}, **{c: i for i, c in enumerate("ABCDEFGHIJKLMNOPQRSTUVWXYZ")}}


def normalize_piva(value: str) -> str:
    v = re.sub(r"[\s.\-]", "", value or "").upper()
    if v.startswith("IT"):
        v = v[2:]
    if not _PIVA_RE.match(v):
        raise InvalidInput(f"partita IVA must be 11 digits, got {value!r}")
    if piva_check_digit(v[:10]) != int(v[10]):
        raise InvalidInput(f"partita IVA {v} fails the check digit")
    return v


def piva_check_digit(first10: str) -> int:
    total = 0
    for i, ch in enumerate(first10):
        n = int(ch)
        if i % 2 == 1:  # 2nd, 4th, ... digit (1-based even positions)
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (10 - total % 10) % 10


def normalize_cf(value: str) -> str:
    v = re.sub(r"\s", "", value or "").upper()
    if not _CF_RE.match(v):
        raise InvalidInput(f"codice fiscale has the wrong shape: {value!r}")
    if cf_check_char(v[:15]) != v[15]:
        raise InvalidInput(f"codice fiscale {v} fails the check character")
    return v


def cf_check_char(first15: str) -> str:
    total = 0
    for i, ch in enumerate(first15):
        total += _CF_ODD[ch] if i % 2 == 0 else _CF_EVEN[ch]
    return chr(ord("A") + total % 26)


# ---- what a codice fiscale says, and what it doesn't -------------------------
#
# Omocodia: when two people would get the same code, the Agenzia assigns the
# second one a variant where digits are replaced by letters, right to left
# (0=L 1=M 2=N 3=P 4=Q 5=R 6=S 7=T 8=U 9=V). Three consequences:
#   * a validator with \d at those positions rejects real, valid codes;
#   * a decoder must map the letters back before reading the birth date;
#   * the "base" form is NOT the same person. It's the other homonym.
#     Canonicalising omocodes for matching merges two different people.
#
# The code doesn't carry the century, and a code assigned with wrong data stays
# the person's valid code. So decoded data is a hint, never a fact.

_OMO = dict(zip("LMNPQRSTUV", "0123456789"))
_MONTHS = dict(zip("ABCDEHLMPRST", range(1, 13)))
_OMO_POSITIONS = (14, 13, 12, 10, 9, 7, 6)  # the order the Agenzia substitutes in
MAX_AGE = 110


def cf_decode(value: str, today=None) -> dict:
    from datetime import date

    from . import comuni

    cf = normalize_cf(value)
    today = today or date.today()
    chars = list(cf)
    substituted = [p for p in _OMO_POSITIONS if chars[p] in _OMO]
    for p in substituted:
        chars[p] = _OMO[chars[p]]
    yy, month, day_code, place = int("".join(chars[6:8])), _MONTHS[chars[8]], int("".join(chars[9:11])), "".join(chars[11:15])
    sex = "F" if day_code > 40 else "M"
    day = day_code - 40 if day_code > 40 else day_code
    warnings: list[str] = []

    candidates = []
    for century in (1900, 2000):
        try:
            d = date(century + yy, month, day)
        except ValueError:
            continue
        age = today.year - d.year - ((today.month, today.day) < (d.month, d.day))
        if 0 <= age <= MAX_AGE:
            candidates.append((d, age))
    if not candidates:
        warnings.append("birth date in the code is not a real date; codes assigned with errors stay valid, so don't infer it")
    elif len(candidates) > 1:
        warnings.append("the code doesn't carry the century: birth year is ambiguous")
    if any(age < 18 for _, age in candidates):
        warnings.append("holder may be a minor")

    if place.startswith("Z"):
        birthplace = {"code": place, "foreign": True, "comune": None}
    else:
        c = comuni.lookup(place)
        birthplace = {"code": place, "foreign": False, "comune": c.nome if c else None, "provincia": c.provincia if c else None}
        if c is None:
            warnings.append(f"birthplace {place} is not a current comune (merged or abolished comune?)")

    return {
        "codice_fiscale": cf,
        "omocodia_level": len(substituted),
        "sex": sex,
        "birth_date": candidates[0][0].isoformat() if len(candidates) == 1 else None,
        "birth_date_candidates": [d.isoformat() for d, _ in candidates],
        "birthplace": birthplace,
        "warnings": warnings,
    }


def omocode_variant(cf: str, level: int = 1) -> str:
    """The code the Agenzia would assign to the `level`-th homonym. Useful in tests."""
    chars = list(normalize_cf(cf)[:15])
    rev = {v: k for k, v in _OMO.items()}
    for p in _OMO_POSITIONS[:level]:
        chars[p] = rev[chars[p]]
    base = "".join(chars)
    return base + cf_check_char(base)
