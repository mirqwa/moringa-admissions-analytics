"""Field normalisation, tested with values copied from the source files."""

from datetime import date, datetime
from decimal import Decimal

import pytest

from pipeline.transform import CleaningError
from pipeline.transform.normalise import (
    normalise_currency,
    normalise_email,
    normalise_payment_type,
    normalise_phone,
    normalise_status,
    parse_amount,
    parse_date,
    parse_timestamp,
)


def reason(exc_info) -> str:
    return exc_info.value.reason_code


# --------------------------------------------------------------------------- email


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("rose.mwangi96@mailbox.example", "rose.mwangi96@mailbox.example"),
        ("Stella.kariuki7@Webmail.example", "stella.kariuki7@webmail.example"),
        ("HASSAN.MUGO1@WEBMAIL.EXAMPLE", "hassan.mugo1@webmail.example"),
        ("felix.karanja83@mailbox.example ", "felix.karanja83@mailbox.example"),  # trailing space
        ("edna.langat+ads@mailbox.example", "edna.langat@mailbox.example"),  # plus-addressing
        ("moses.juma4@students.uni-a.ac.example", "moses.juma4@students.uni-a.ac.example"),
    ],
)
def test_email_is_normalised(raw, expected):
    assert normalise_email(raw) == expected


def test_duplicate_payment_t88122_resolves_to_one_email():
    """The same payment appears as both of these in payments.csv."""
    assert normalise_email("ULE.KIMANI7@MAILBOX.EXAMPLE") == normalise_email(
        "ule.kimani7+web@mailbox.example"
    )


@pytest.mark.parametrize("raw", [None, "", "   "])
def test_blank_email_is_none(raw):
    assert normalise_email(raw) is None


@pytest.mark.parametrize("raw", ["not-an-email", "a@b", "two@@signs.example", "+tag@mailbox.example"])
def test_malformed_email_is_rejected(raw):
    with pytest.raises(CleaningError) as e:
        normalise_email(raw)
    assert reason(e) == "BAD_EMAIL"


# --------------------------------------------------------------------------- phone


@pytest.mark.parametrize(
    "raw",
    ["+254 700 637171", "254700637171", "0700637171", "0700 637 171", "0700-637-171", "+254700637171"],
)
def test_all_six_phone_formats_give_the_same_number(raw):
    assert normalise_phone(raw) == "+254700637171"


def test_safaricom_01_numbers_are_valid():
    assert normalise_phone("0109 428 614") == "+254109428614"  # from leads.csv L-00003


@pytest.mark.parametrize("raw", ["12345", "0800 123 456", "+1 212 555 0100", "07001234567"])
def test_invalid_phone_is_rejected(raw):
    with pytest.raises(CleaningError) as e:
        normalise_phone(raw)
    assert reason(e) == "BAD_PHONE"


def test_blank_phone_is_none():
    assert normalise_phone("  ") is None


# --------------------------------------------------------------------------- dates


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2025-12-01", date(2025, 12, 1)),  # ISO
        ("12-13-2025", date(2025, 12, 13)),  # MM-DD-YYYY: 13 cannot be a month
        ("20/12/2025", date(2025, 12, 20)),  # DD/MM/YYYY
        ("01/12/2025", date(2025, 12, 1)),  # ambiguous -> day-first (README_data)
        ("05-03-2026", date(2026, 3, 5)),  # ambiguous with dashes -> day-first
        ("1 Dec 2025", date(2025, 12, 1)),
        ("21 Dec 2025", date(2025, 12, 21)),
        ("4 September 2026", date(2026, 9, 4)),
        (" 2026-01-05 ", date(2026, 1, 5)),
    ],
)
def test_dates_in_every_source_format(raw, expected):
    assert parse_date(raw) == expected


@pytest.mark.parametrize(
    "raw", ["2026-02-30", "31/02/2026", "13-13-2026", "1 Foo 2026", "Dec 1 2025", "2026/01/05"]
)
def test_bad_dates_are_rejected_not_guessed(raw):
    with pytest.raises(CleaningError) as e:
        parse_date(raw)
    assert reason(e) == "BAD_DATE"


def test_blank_date_is_none():
    assert parse_date("") is None


def test_timestamp():
    assert parse_timestamp("2025-12-03 20:02:52") == datetime(2025, 12, 3, 20, 2, 52)
    with pytest.raises(CleaningError):
        parse_timestamp("03/12/2025 20:02")


# --------------------------------------------------------------------------- vocabularies


@pytest.mark.parametrize("raw", ["Enrolled", "ENROLLED", "enrolled", "Enrolled ", " enrolled"])
def test_status_variants(raw):
    assert normalise_status(raw) == "enrolled"


@pytest.mark.parametrize("raw", ["Accepted", "", None, "enroled"])
def test_unknown_status_is_rejected(raw):
    with pytest.raises(CleaningError) as e:
        normalise_status(raw)
    assert reason(e) == "INVALID_STATUS"


def test_payment_type_and_currency():
    assert normalise_payment_type("PAYMENT") == "payment"
    assert normalise_payment_type("Refund") == "refund"
    assert normalise_currency("kes") == "KES"
    assert normalise_currency(" usd") == "USD"
    with pytest.raises(CleaningError, match="BAD_CURRENCY"):
        normalise_currency("EUR")


# --------------------------------------------------------------------------- amounts


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("387.60", Decimal("387.60")),
        ("72000", Decimal("72000")),
        ("-50000", Decimal("-50000")),
        ("1,500", Decimal("1500")),
    ],
)
def test_amounts_are_exact_decimals(raw, expected):
    value = parse_amount(raw)
    assert value == expected and isinstance(value, Decimal)


@pytest.mark.parametrize("raw", ["", "abc", "12.3.4", "KES 100"])
def test_bad_amounts_are_rejected(raw):
    with pytest.raises(CleaningError) as e:
        parse_amount(raw)
    assert reason(e) == "BAD_AMOUNT"
