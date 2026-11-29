"""Spend parsing, KES conversion, identity resolution and pseudonymisation."""

from datetime import date
from decimal import Decimal

import pytest

from pipeline.transform import CleaningError
from pipeline.transform.currency import FxRate, FxRates, Money, parse_spend, to_kes_amount
from pipeline.transform.identity import person_hash, resolve_identities

# --------------------------------------------------------------------------- spend text


@pytest.mark.parametrize(
    ("text", "col", "amount", "currency"),
    [
        ("Ksh 50,500", "", "50500", "KES"),
        ("KSh. 39,000", "", "39000", "KES"),
        ("KES 53,000", "KES", "53000", "KES"),
        ("45000", "KES", "45000", "KES"),  # bare number: currency column decides
        ("$387", "", "387", "USD"),
        ("$387", "USD", "387", "USD"),
        ("USD 300", "USD", "300", "USD"),
    ],
)
def test_spend_formats(text, col, amount, currency):
    assert parse_spend(text, col) == Money(Decimal(amount), currency)


@pytest.mark.parametrize(
    ("text", "col", "code"),
    [
        ("45000", "", "BAD_CURRENCY"),  # no symbol, no column
        ("$387", "KES", "BAD_CURRENCY"),  # symbol and column disagree
        ("€300", "", "BAD_AMOUNT"),  # unknown symbol
        ("GBP 300", "", "BAD_CURRENCY"),
        ("Ksh fifty", "", "BAD_AMOUNT"),
        ("", "KES", "BAD_AMOUNT"),
    ],
)
def test_bad_spend_is_rejected(text, col, code):
    with pytest.raises(CleaningError) as e:
        parse_spend(text, col)
    assert e.value.reason_code == code


# --------------------------------------------------------------------------- FX


def test_usd_converts_at_129_from_config():
    fx = FxRates.load()
    assert fx.to_kes(Money(Decimal("387.60"), "USD"), date(2025, 12, 18)) == (
        Decimal("129"),
        Decimal("50000.40"),
    )
    assert fx.to_kes(Money(Decimal("-50000"), "KES"), date(2026, 6, 1)) == (
        Decimal("1"),
        Decimal("-50000.00"),
    )


def test_rounding_matches_postgres_round_half_away_from_zero():
    assert to_kes_amount(Decimal("0.005"), Decimal("1")) == Decimal("0.01")
    assert to_kes_amount(Decimal("-0.005"), Decimal("1")) == Decimal("-0.01")


def test_missing_or_overlapping_rate_is_an_error():
    fx = FxRates(
        [
            FxRate("USD", Decimal("129"), date(2026, 1, 1), date(2026, 6, 30)),
            FxRate("USD", Decimal("130"), date(2026, 6, 1), date(2026, 12, 31)),
        ]
    )
    with pytest.raises(CleaningError, match="no USD rate"):
        fx.rate("USD", date(2025, 12, 1))
    with pytest.raises(CleaningError, match="more than one"):
        fx.rate("USD", date(2026, 6, 15))
    assert fx.rate("USD", date(2026, 7, 1)) == Decimal("130")  # dated rates work without code changes


# --------------------------------------------------------------------------- identity


def test_identity_resolution_rules():
    result = resolve_identities(
        [
            ("L1", "rose@x.example", "+254700000001"),
            ("L2", "rose@x.example", "+254700000001"),  # repeat lead: same person
            ("L3", None, "+254700000001"),  # no email, phone known for Rose -> Rose
            ("L4", None, "+254700000099"),  # no email, unknown phone -> phone-based person
            ("L5", "ann@x.example", "+254700000002"),
            ("L6", "bob@x.example", "+254700000002"),  # shares Ann's phone: still a different person
            ("L7", None, "+254700000002"),  # phone shared by two emails -> do not guess
            ("L8", None, None),  # nothing to identify
        ]
    )
    keys = {k: (v.key, v.basis) for k, v in result.identities.items()}
    assert keys == {
        "L1": ("rose@x.example", "email"),
        "L2": ("rose@x.example", "email"),
        "L3": ("rose@x.example", "email"),
        "L4": ("phone:+254700000099", "phone"),
        "L5": ("ann@x.example", "email"),
        "L6": ("bob@x.example", "email"),
        "L7": ("phone:+254700000002", "phone"),
    }
    assert result.errors["L8"].reason_code == "MISSING_IDENTITY"


def test_person_hash_is_keyed_deterministic_and_not_a_plain_hash():
    import hashlib

    h1 = person_hash("rose@x.example", "secret-1")
    assert h1 == person_hash("rose@x.example", "secret-1")  # deterministic -> joins work
    assert h1 != person_hash("rose@x.example", "secret-2")  # depends on the secret key
    assert h1 != hashlib.sha256(b"rose@x.example").hexdigest()  # not reversible by dictionary
    assert len(h1) == 64 and all(c in "0123456789abcdef" for c in h1)  # fits dim_person CHECK
    with pytest.raises(ValueError):
        person_hash("rose@x.example", "")
