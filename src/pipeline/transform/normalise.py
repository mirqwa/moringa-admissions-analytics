"""Field-level normalisation: emails, phones, dates, statuses, codes, amounts.

Blank input means "no value" and returns None. Non-blank input that cannot be
understood raises CleaningError. Callers decide whether a None is acceptable.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from pipeline.transform.errors import CleaningError

# ---------------------------------------------------------------------------
# Email
# ---------------------------------------------------------------------------

# Deliberately simple: one "@", no spaces, a dot in the domain. Full RFC 5322
# validation is not the goal; catching obvious junk is.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def normalise_email(raw: str | None) -> str | None:
    """Trim, lower-case and remove a "+tag" from the local part.

    'ULE.KIMANI7+web@Mailbox.Example ' -> 'ule.kimani7@mailbox.example'.
    Plus-addressed mail reaches the same inbox, and the source data contains
    the same payment written both ways (transaction T-88122).
    """
    if raw is None or not raw.strip():
        return None
    email = raw.strip().lower()
    if not _EMAIL_RE.match(email):
        raise CleaningError("BAD_EMAIL", f"not a valid email address: {raw!r}")
    local, domain = email.split("@")
    local = local.split("+", 1)[0]
    if not local:
        raise CleaningError("BAD_EMAIL", f"empty local part after removing +tag: {raw!r}")
    return f"{local}@{domain}"


# ---------------------------------------------------------------------------
# Phone
# ---------------------------------------------------------------------------

# Kenyan subscriber numbers: 9 digits starting 7 (e.g. 0712...) or 1 (e.g. 0110...).
_KE_SUBSCRIBER_RE = re.compile(r"^[17]\d{8}$")


def normalise_phone(raw: str | None) -> str | None:
    """Return a Kenyan number in E.164 form, '+254XXXXXXXXX'.

    Accepts every format in the data: '+254 700 637171', '254773740024',
    '0109 428 614', '0703-676-050', '0772448513', '+254712345678'.
    """
    if raw is None or not raw.strip():
        return None
    digits = re.sub(r"\D", "", raw)
    if digits.startswith("254"):
        digits = digits[3:]
    elif digits.startswith("0"):
        digits = digits[1:]
    if not _KE_SUBSCRIBER_RE.match(digits):
        raise CleaningError("BAD_PHONE", f"not a Kenyan mobile number: {raw!r}")
    return f"+254{digits}"


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------

_ISO_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_NUMERIC_RE = re.compile(r"^(\d{1,2})([/-])(\d{1,2})\2(\d{4})$")
_TEXT_MONTH_RE = re.compile(r"^(\d{1,2}) ([A-Za-z]+) (\d{4})$")
_MONTHS = {
    name: i
    for i, names in enumerate(
        [
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ],
        start=1,
    )
    for name in names
}


def month_number(name: str) -> int:
    """'Dec' / 'december' / 'DEC' -> 12."""
    try:
        return _MONTHS[name.strip().lower()]
    except KeyError:
        raise CleaningError("BAD_DATE", f"unknown month name: {name!r}") from None


def _make_date(year: int, month: int, day: int, raw: str) -> date:
    try:
        return date(year, month, day)
    except ValueError:
        raise CleaningError("BAD_DATE", f"impossible date: {raw!r}") from None


def parse_date(raw: str | None) -> date | None:
    """Parse the four date formats found in the sources. README_data rules:

    - ISO 'YYYY-MM-DD'.
    - Numeric 'A/B/YYYY' or 'A-B-YYYY' is day-first. The only exception is a
      second number above 12, which can only be a day, so the value is
      month-first ('12-13-2025' = 13 Dec). Ambiguous values ('01/12/2025')
      are read day-first (1 Dec), as README_data specifies.
    - 'D Mon YYYY' / 'D Month YYYY' ('1 Dec 2025').
    """
    if raw is None or not raw.strip():
        return None
    s = raw.strip()

    if m := _ISO_RE.match(s):
        return _make_date(int(m[1]), int(m[2]), int(m[3]), raw)

    if m := _NUMERIC_RE.match(s):
        first, second, year = int(m[1]), int(m[3]), int(m[4])
        if second > 12 and first <= 12:
            month, day = first, second  # MM-DD-YYYY
        else:
            day, month = first, second  # DD-MM-YYYY (also when ambiguous)
        return _make_date(year, month, day, raw)

    if m := _TEXT_MONTH_RE.match(s):
        return _make_date(int(m[3]), month_number(m[2]), int(m[1]), raw)

    raise CleaningError("BAD_DATE", f"unrecognised date format: {raw!r}")


def parse_timestamp(raw: str | None) -> datetime | None:
    """'2025-12-03 20:02:52' -> datetime. The source has one timestamp format."""
    if raw is None or not raw.strip():
        return None
    try:
        return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise CleaningError("BAD_DATE", f"unrecognised timestamp: {raw!r}") from None


# ---------------------------------------------------------------------------
# Controlled vocabularies
# ---------------------------------------------------------------------------

APPLICATION_STATUSES = frozenset({"applied", "admitted", "enrolled", "rejected", "withdrawn"})
PAYMENT_TYPES = frozenset({"payment", "refund"})
CURRENCIES = frozenset({"KES", "USD"})


def normalise_status(raw: str | None) -> str:
    """' Enrolled ', 'ENROLLED', 'enrolled' -> 'enrolled'."""
    value = (raw or "").strip().lower()
    if value not in APPLICATION_STATUSES:
        raise CleaningError("INVALID_STATUS", f"unknown application status: {raw!r}")
    return value


def normalise_payment_type(raw: str | None) -> str:
    """'Payment', 'REFUND' -> 'payment', 'refund'."""
    value = (raw or "").strip().lower()
    if value not in PAYMENT_TYPES:
        raise CleaningError("INVALID_STATUS", f"unknown payment type: {raw!r}")
    return value


def normalise_currency(raw: str | None) -> str:
    """'kes', ' USD' -> 'KES', 'USD'."""
    value = (raw or "").strip().upper()
    if value not in CURRENCIES:
        raise CleaningError("BAD_CURRENCY", f"unsupported currency: {raw!r}")
    return value


def parse_amount(raw: str | None) -> Decimal:
    """'387.60' -> Decimal('387.60'); '-50000' -> Decimal('-50000'). Never float."""
    s = (raw or "").strip().replace(",", "")
    if not re.fullmatch(r"-?\d+(\.\d+)?", s):
        raise CleaningError("BAD_AMOUNT", f"not a number: {raw!r}")
    try:
        return Decimal(s)
    except InvalidOperation:  # pragma: no cover - regex already guarantees a valid Decimal
        raise CleaningError("BAD_AMOUNT", f"not a number: {raw!r}") from None
