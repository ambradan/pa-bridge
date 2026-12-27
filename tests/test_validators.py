import pytest

from pa_bridge.envelope import InvalidInput
from pa_bridge.validators import normalize_cf, normalize_piva

# Calibration: real, publicly listed numbers / the textbook CF example.
VALID_PIVA = ["00488410010", "IT 00488410010", "00905811006"]
VALID_CF = ["RSSMRA85T10A562S"]


@pytest.mark.parametrize("v", VALID_PIVA)
def test_valid_piva(v):
    assert len(normalize_piva(v)) == 11


@pytest.mark.parametrize("v", VALID_CF)
def test_valid_cf(v):
    assert normalize_cf(v.lower()) == v


def test_every_single_digit_typo_in_piva_is_caught():
    base = "00488410010"
    caught = 0
    for i in range(11):
        for d in "0123456789":
            if d == base[i]:
                continue
            with pytest.raises(InvalidInput):
                normalize_piva(base[:i] + d + base[i + 1 :])
            caught += 1
    assert caught == 11 * 9


def test_every_single_char_typo_in_cf_check_is_caught():
    base = "RSSMRA85T10A562S"
    for c in "ABCDEFGHIJKLMNOPQRTUVWXYZ":
        with pytest.raises(InvalidInput):
            normalize_cf(base[:15] + c)


@pytest.mark.parametrize("v", ["", "123", "0048841001A", "RSSMRA85T10A562", "RSSMRA85Z10A562S"])
def test_shape_errors(v):
    with pytest.raises(InvalidInput):
        try:
            normalize_piva(v)
        except InvalidInput:
            normalize_cf(v)


# ---- what a codice fiscale says ------------------------------------------
from datetime import date

from pa_bridge.validators import cf_check_char, cf_decode, omocode_variant

TODAY = date(2026, 12, 27)


def _cf(first15):
    return first15 + cf_check_char(first15)


def test_omocode_is_valid_and_decodes_to_the_same_birth_data():
    for level in range(1, 8):
        v = omocode_variant("RSSMRA85T10A562S", level)
        d = cf_decode(v, TODAY)
        assert d["omocodia_level"] == level
        assert d["birth_date"] == "1985-12-10" and d["birthplace"]["comune"] == "San Giuliano Terme"


def test_omocode_is_a_different_person_not_a_typo():
    # Same decoded data, different code: never collapse them into one identity.
    a, b = "RSSMRA85T10A562S", omocode_variant("RSSMRA85T10A562S", 1)
    assert a != b and normalize_cf(b) == b


def test_century_is_ambiguous_and_minor_is_flagged():
    d = cf_decode(_cf("BNCLRA20A41H501"), TODAY)
    assert d["birth_date"] is None and d["birth_date_candidates"] == ["1920-01-01", "2020-01-01"]
    assert d["sex"] == "F" and any("minor" in w for w in d["warnings"])


def test_impossible_date_is_not_turned_into_a_date():
    d = cf_decode(_cf("BNCLRA85B71Z404"), TODAY)  # 31 February
    assert d["birth_date"] is None and d["birth_date_candidates"] == []
    assert d["birthplace"]["foreign"] is True


def test_unknown_birthplace_warns():
    d = cf_decode(_cf("RSSMRA85T10Z99"[:11] + "A000"), TODAY)
    assert d["birthplace"]["comune"] is None and d["warnings"]
