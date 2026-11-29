"""Every distinct messy value in the real source files must clean successfully.

This is the safety net behind the example-based tests: if a spelling exists in
the data that the rules don't cover, it shows up here (listed in full), not
as a surprise reject count in Stage 5. Expected exceptions are counted exactly.
"""

from __future__ import annotations

import csv
from collections import Counter
from functools import lru_cache

import pytest

from pipeline.config import PROJECT_ROOT
from pipeline.transform import CleaningError
from pipeline.transform.aliases import load_aliases
from pipeline.transform.campaigns import parse_lead_campaign, parse_month, parse_sheet_campaign
from pipeline.transform.currency import parse_spend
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

DATA = PROJECT_ROOT / "data" / "raw"


@lru_cache
def rows(name: str) -> list[dict[str, str]]:
    path = DATA / f"{name}.csv"
    if not path.exists():
        pytest.skip(f"{path} not present")
    with path.open(encoding="utf-8", newline="") as fh:
        return list(csv.DictReader(fh))


def failures(values, fn) -> list[str]:
    bad = []
    for v in sorted(set(values)):
        try:
            fn(v)
        except CleaningError as e:
            bad.append(f"{v!r}: {e}")
    return bad


def test_every_program_value_maps():
    aliases = load_aliases()
    values = [r["program_interest"] for r in rows("leads")] + [r["program"] for r in rows("applications")]
    values += [r["program"] for r in rows("program_fees")]
    assert failures(values, aliases.program) == []


def test_every_lead_source_maps():
    assert failures([r["source"] for r in rows("leads")], load_aliases().channel) == []


def test_every_status_type_and_currency_maps():
    assert failures([r["status"] for r in rows("applications")], normalise_status) == []
    assert failures([r["type"] for r in rows("payments")], normalise_payment_type) == []
    assert failures([r["currency"] for r in rows("payments")], normalise_currency) == []


def test_every_email_and_phone_normalises():
    emails = [r["email"] for r in rows("leads")] + [r["email"] for r in rows("applications")]
    emails += [r["student_email"] for r in rows("payments")]
    assert failures(emails, normalise_email) == []
    assert failures([r["phone"] for r in rows("leads")], normalise_phone) == []


def test_every_date_parses():
    dates = [r["created_date"] for r in rows("leads")]
    dates += [r[c] for r in rows("applications") for c in ("applied_date", "decision_date")]
    dates += [r["payment_date"] for r in rows("payments")]
    dates += [r["start_date"] for r in rows("intakes")] + [r["effective_from"] for r in rows("program_fees")]
    assert failures(dates, parse_date) == []
    assert failures([r["updated_at"] for r in rows("leads")], parse_timestamp) == []
    assert failures([r["month"] for r in rows("campaigns")], parse_month) == []


def test_every_amount_and_spend_parses():
    assert failures([r["amount"] for r in rows("payments")], parse_amount) == []
    sheet = [(r["spend"], r["currency"]) for r in rows("campaigns")]
    assert failures(sheet, lambda pair: parse_spend(*pair)) == []


def test_every_lead_campaign_parses_and_matches_the_marketing_sheet():
    aliases = load_aliases()
    sheet_names = {
        parse_sheet_campaign(r["campaign"], r["channel"], aliases).campaign_name for r in rows("campaigns")
    }

    kinds: Counter[str] = Counter()
    bad, not_in_sheet, channel_mismatch = [], set(), []
    for r in rows("leads"):
        try:
            ref = parse_lead_campaign(r["campaign"], r["source"], parse_date(r["created_date"]), aliases)
        except CleaningError as e:
            bad.append(f"{r['lead_id']} {r['campaign']!r}: {e}")
            continue
        kinds[
            ref.channel_type if ref.month else ("none" if ref.campaign_name.startswith("No ") else "offline")
        ] += 1
        if ref.month is not None:
            if ref.campaign_name not in sheet_names:
                not_in_sheet.add(ref.campaign_name)
            if ref.channel != aliases.channel(r["source"]).name:
                channel_mismatch.append(r["lead_id"])

    assert bad == []
    assert not_in_sheet == set()  # every paid campaign joins to spend
    assert channel_mismatch == []  # profiling found campaign channel == source channel for 100% of leads
    # Counts from design-time profiling (independent code): 10,995 paid, 2,949 offline, 6,056 blank/N/A.
    assert kinds == {"paid": 10995, "offline": 2949, "none": 6056}


def test_sheet_has_25_campaigns_and_15_missing_months():
    aliases = load_aliases()
    present = {
        (parse_sheet_campaign(r["campaign"], r["channel"], aliases).campaign_name, parse_month(r["month"]))
        for r in rows("campaigns")
    }
    campaigns = {c for c, _ in present}
    months = {m for _, m in present}
    assert (len(campaigns), len(months), len(present)) == (25, 12, 285)
    assert len(campaigns) * len(months) - len(present) == 15  # assumption C-1: left missing
