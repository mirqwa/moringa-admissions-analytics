"""Money: parse spend text and convert any currency to KES.

All amounts are Decimal, never float, so totals reconcile to the cent.
"""

from __future__ import annotations

import csv
import re
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path

from pipeline.config import PROJECT_ROOT
from pipeline.transform.errors import CleaningError
from pipeline.transform.normalise import CURRENCIES

FX_RATES_FILE = PROJECT_ROOT / "config" / "fx_rates.csv"
CENT = Decimal("0.01")

# Currency markers written in front of spend amounts in campaigns.csv.
_SYMBOLS = {"$": "USD", "usd": "USD", "kes": "KES", "ksh": "KES", "ksh.": "KES"}
_SPEND_RE = re.compile(r"^(?P<symbol>\$|[A-Za-z.]+)?\s*(?P<number>[\d,]+(?:\.\d+)?)$")


@dataclass(frozen=True)
class Money:
    amount: Decimal
    currency: str


def parse_spend(text: str | None, currency_col: str | None) -> Money:
    """'Ksh 50,500' -> 50500 KES; 'KSh. 39,000' -> KES; '$387' / 'USD 300' -> USD.

    The symbol decides the currency; the currency column (blank on 197 of 285
    rows) is used only when there is no symbol. If both exist they must agree.
    """
    s = (text or "").strip()
    m = _SPEND_RE.match(s)
    if not m:
        raise CleaningError("BAD_AMOUNT", f"unrecognised spend: {text!r}")

    symbol = m["symbol"]
    from_symbol = _SYMBOLS.get(symbol.lower()) if symbol else None
    if symbol and from_symbol is None:
        raise CleaningError("BAD_CURRENCY", f"unknown currency marker {symbol!r} in {text!r}")

    col = (currency_col or "").strip().upper() or None
    if col is not None and col not in CURRENCIES:
        raise CleaningError("BAD_CURRENCY", f"unsupported currency column value: {currency_col!r}")
    if from_symbol and col and from_symbol != col:
        raise CleaningError("BAD_CURRENCY", f"{text!r} is {from_symbol} but currency column says {col}")

    currency = from_symbol or col
    if currency is None:
        raise CleaningError("BAD_CURRENCY", f"no currency for spend {text!r}")
    return Money(Decimal(m["number"].replace(",", "")), currency)


def to_kes_amount(amount: Decimal, rate: Decimal) -> Decimal:
    """Round to the cent, halves away from zero, exactly like PostgreSQL's round(numeric, 2)
    (the warehouse re-checks this with a CHECK constraint)."""
    return (amount * rate).quantize(CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class FxRate:
    currency: str
    rate_to_kes: Decimal
    valid_from: date
    valid_to: date  # inclusive in the CSV, for readability


class FxRates:
    """Exchange rates from config/fx_rates.csv (static: 1 USD = 129 KES, README_data).

    Rates have validity dates, so dated rates can be added later without code changes.
    """

    def __init__(self, rates: list[FxRate]) -> None:
        self._rates = rates

    @classmethod
    def load(cls, path: Path = FX_RATES_FILE) -> FxRates:
        with path.open(encoding="utf-8", newline="") as fh:
            rows = list(csv.DictReader(fh))
        return cls(
            [
                FxRate(
                    r["currency"].strip().upper(),
                    Decimal(r["rate_to_kes"]),
                    date.fromisoformat(r["valid_from"]),
                    date.fromisoformat(r["valid_to"]),
                )
                for r in rows
            ]
        )

    def rate(self, currency: str, on: date) -> Decimal:
        matches = [r for r in self._rates if r.currency == currency and r.valid_from <= on <= r.valid_to]
        if len(matches) != 1:
            problem = "no" if not matches else "more than one"
            raise CleaningError("BAD_CURRENCY", f"{problem} {currency} rate valid on {on}")
        return matches[0].rate_to_kes

    def to_kes(self, money: Money, on: date) -> tuple[Decimal, Decimal]:
        """Return (rate used, amount in KES)."""
        rate = self.rate(money.currency, on)
        return rate, to_kes_amount(money.amount, rate)
