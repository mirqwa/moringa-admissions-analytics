# ruff: noqa: E501  (the fixture reads best as one source row per line)
"""Stage 5: raw -> staging rules, on a small hand-built fixture.

The fixture has one example of every problem in the real data (and a few the
data does not have yet), so each test can say exactly which row ends up where.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from pipeline.schemas import StagingValidationError, validate_staging
from pipeline.transform.aliases import load_aliases
from pipeline.transform.currency import FxRates
from pipeline.transform.identity import person_hash
from pipeline.transform.staging import (
    Context,
    ReconciliationError,
    Rejects,
    attribute_intake,
    build_staging,
    reconcile,
)

KEY = "unit-test-key"
AS_OF = date(2026, 11, 20)


def numbered(rows: list[dict]) -> list[dict]:
    return [{**r, "_row_num": i} for i, r in enumerate(rows, start=1)]


def lead(lead_id, email="", phone="0700000001", created="2026-04-01", updated="2026-04-02 10:00:00", **kw):
    return {
        "lead_id": lead_id,
        "email": email,
        "phone": phone,
        "full_name": kw.get("name", "Test Person"),
        "program_interest": kw.get("program", "Data Science"),
        "campaign": kw.get("campaign", "facebook-data-science-2026-04"),
        "source": kw.get("source", "Facebook"),
        "created_date": created,
        "updated_at": updated,
    }


def app(app_id, lead_id="", email="", status="Enrolled", applied="2026-04-10", decided="2026-04-20", **kw):
    return {
        "application_id": app_id,
        "lead_id": lead_id,
        "email": email,
        "program": kw.get("program", "Data Science"),
        "intake": kw.get("intake", "2026-05"),
        "status": status,
        "applied_date": applied,
        "decision_date": decided,
    }


def pay(txn, app_id, amount="50000", currency="KES", ptype="payment", email="", paid="2026-04-25"):
    return {
        "transaction_id": txn,
        "student_email": email,
        "application_id": app_id,
        "amount": amount,
        "currency": currency,
        "payment_date": paid,
        "type": ptype,
    }


def fixture() -> dict[str, list[dict]]:
    return {
        "intakes": numbered(
            [{"intake": "2026-03", "start_date": "2026-03-09"}, {"intake": "2026-05", "start_date": "2026-05-11"}]
        ),
        "program_fees": numbered(
            [
                {"program": "Software Engineering", "effective_from": "2025-01-01", "fee_kes": "200000"},
                {"program": "Full-Stack Software Engineering", "effective_from": "2026-03-01", "fee_kes": "210000"},
                {"program": "Data Science", "effective_from": "2025-01-01", "fee_kes": "200000"},
            ]
        ),
        "leads": numbered(
            [
                lead("L-1", "Rose@Mail.example", "0700000001", created="2026-04-01", updated="2026-04-01 09:00:00"),
                lead("L-2", "rose+ads@mail.example", "0700000001", created="2026-04-05", updated="2026-04-09 09:00:00",
                     name="ROSE LATEST", program="SE", campaign="", source="Organic"),  # repeat lead, latest
                lead("L-3", "", "+254 700 000001", created="2026-04-07"),  # no email, Rose's phone -> Rose
                lead("L-4", "", "0711111111", created="2026-04-02", campaign="Open Day Westlands", source="Events"),
                lead("L-5", "ann@mail.example", "0722222222", program="Astrology"),  # unmapped program
                lead("L-6", "", "", created="2026-04-02"),  # no identity at all
                lead("L-7", "bob@mail.example", "0733333333", campaign="Summer Promo"),  # unknown campaign
                lead("L-8", "not-an-email", "0744444444", created="2026-04-03"),  # bad email: flagged, phone used
                lead("L-9", "erased@mail.example", "0755555555"),  # asked to be erased
            ]
        ),
        "applications": numbered(
            [
                app("APP-1", "L-2", "rose@mail.example"),  # via lead (Rose)
                app("APP-2", "", "new.person@mail.example", status="Applied", decided=""),  # no lead: new person
                app("APP-3", "L-404", "Carol@Mail.example", status="REJECTED"),  # unknown lead id, kept
                app("APP-4", "L-4", "", applied="2027-04-10", decided="2026-04-20"),  # future date: fixed
                app("APP-5", "L-8", "", status="Accepted"),  # invalid status
                app("APP-6", "L-8", "", intake="2030-01"),  # unknown intake
                app("APP-7", "L-8", "", status="rejected", decided=""),  # decided but no decision date
                app("APP-8", "L-9", "erased@mail.example"),  # erased person
                app("APP-9", "", "", status="withdrawn"),  # no lead, no email
            ]
        ),
        "payments": numbered(
            [
                pay("T-1", "APP-1", "387.60", "usd", "Payment", "ROSE@MAIL.EXAMPLE"),
                pay("T-1", "APP-1", "387.60", "USD", "payment", "rose+web@mail.example"),  # exact copy -> merged
                pay("T-2", "APP-1", "-10000", "KES", "refund"),
                pay("T-3", "APP-1", "1000"),
                pay("T-3", "APP-1", "2000"),  # same id, different amount -> both quarantined
                pay("T-4", "", "50000", email="nobody@mail.example"),  # unknown student
                pay("T-5", "", "50000", email="new.person@mail.example"),  # no app id, email matches APP-2
                pay("T-6", "APP-1", "10000", ptype="refund"),  # refund with positive amount
                pay("T-7", "APP-8", "50000"),  # erased person's payment
                pay("", "APP-1", "1"),  # no transaction id
            ]
        ),
        "campaigns": numbered(
            [
                {"campaign": "Facebook - Data Science", "channel": "Facebook", "month": "2026-04",
                 "spend": "Ksh 50,500", "currency": ""},
                {"campaign": "Facebook - Data Science", "channel": "Facebook", "month": "2026-05",
                 "spend": "$300", "currency": "USD"},
                {"campaign": "Facebook - Data Science", "channel": "Facebook", "month": "2026-06",
                 "spend": "$300", "currency": "KES"},  # symbol and column disagree
            ]
        ),
    }  # fmt: skip


@pytest.fixture(scope="module")
def result():
    ctx = Context(
        AS_OF,
        load_aliases(),
        FxRates.load(),
        KEY,
        suppressed_hashes=frozenset({person_hash("erased@mail.example", KEY)}),
    )
    return build_staging(fixture(), ctx)


def rows_by(result, table, key):
    return {r[key]: r for r in result.tables[table]}


def reasons(result, source):
    return {(r.row_num, r.reason_code, r.action) for r in result.rejects.items if r.source == source}


# --------------------------------------------------------------------------- reconciliation


def test_every_raw_row_is_accounted_for(result):
    assert result.reconciliation["payments"] == {
        "raw": 10, "staged": 3, "merged": 1, "quarantined": 5, "suppressed": 1,
    }  # fmt: skip
    for counts in result.reconciliation.values():
        assert (
            counts["raw"]
            == counts["staged"] + counts["merged"] + counts["quarantined"] + counts["suppressed"]
        )


def test_reconciliation_detects_lost_rows():
    raw = {
        s: numbered([{}])
        for s in ("intakes", "program_fees", "leads", "applications", "payments", "campaigns")
    }
    staged = dict.fromkeys(raw, 1) | {"leads": 0}  # one lead silently lost
    with pytest.raises(ReconciliationError, match="leads"):
        reconcile(raw, staged, {}, Rejects())


# --------------------------------------------------------------------------- reference data


def test_program_versions_close_at_the_next_version(result):
    se = sorted(
        (r for r in result.tables["programs"] if r["program_code"] == "SE"), key=lambda r: r["valid_from"]
    )
    assert [(r["program_name"], r["valid_from"], r["valid_to"]) for r in se] == [
        ("Software Engineering", date(2025, 1, 1), date(2026, 3, 1)),
        ("Full-Stack Software Engineering", date(2026, 3, 1), date(9999, 12, 31)),
    ]


@pytest.mark.parametrize(
    ("created", "expected"),
    [
        (date(2026, 2, 23), "2026-03"),  # exactly 14 days before 9 Mar
        (date(2026, 2, 24), "2026-05"),  # 13 days before: too late for March
        (date(2026, 4, 27), "2026-05"),
        (date(2026, 4, 28), None),  # nothing starts late enough in the fixture
    ],
)
def test_intake_attribution_14_day_rule(result, created, expected):
    assert attribute_intake(created, result.tables["intakes"]) == expected


# --------------------------------------------------------------------------- leads and people


def test_repeat_leads_and_phone_fallback_make_one_person(result):
    leads = rows_by(result, "leads", "lead_id")
    rose = person_hash("rose@mail.example", KEY)
    assert {lid for lid, r in leads.items() if r["person_hash"] == rose} == {"L-1", "L-2", "L-3"}
    assert [lid for lid in ("L-1", "L-2", "L-3") if leads[lid]["is_first_touch"]] == [
        "L-1"
    ]  # earliest created
    assert [lid for lid in ("L-1", "L-2", "L-3") if leads[lid]["is_latest"]] == ["L-2"]  # latest update
    assert {(2, "DUPLICATE_LEAD", "flagged"), (3, "DUPLICATE_LEAD", "flagged")} <= reasons(result, "leads")


def test_person_details_come_from_latest_record_and_first_lead(result):
    rose = rows_by(result, "persons", "person_hash")[person_hash("rose@mail.example", KEY)]
    assert rose == {
        "person_hash": person_hash("rose@mail.example", KEY),
        "identity_basis": "email",
        "email": "rose@mail.example",
        "phone": "+254700000001",
        "full_name": "ROSE LATEST",
        "first_lead_date": date(2026, 4, 1),
        "latest_program_code": "SE",
    }


def test_bad_email_is_flagged_and_phone_identifies_the_person(result):
    leads = rows_by(result, "leads", "lead_id")
    assert leads["L-8"]["person_hash"] == person_hash("phone:+254744444444", KEY)
    assert (8, "BAD_EMAIL", "flagged") in reasons(result, "leads")


def test_lead_quarantine_reasons(result):
    assert {(5, "UNMAPPED_PROGRAM", "quarantined"), (6, "MISSING_IDENTITY", "quarantined"),
            (7, "UNMAPPED_CAMPAIGN", "quarantined")} <= reasons(result, "leads")  # fmt: skip
    assert not {"L-5", "L-6", "L-7"} & set(rows_by(result, "leads", "lead_id"))


def test_campaigns_resolved(result):
    leads = rows_by(result, "leads", "lead_id")
    assert leads["L-1"]["campaign_name"] == "Facebook - Data Science"
    assert leads["L-2"]["campaign_name"] == "No campaign - Organic"
    assert leads["L-4"]["campaign_name"] == "Open Day Westlands"
    assert {c["campaign_name"] for c in result.tables["campaigns"]} == {
        "Facebook - Data Science", "No campaign - Organic", "Open Day Westlands",
    }  # fmt: skip


# --------------------------------------------------------------------------- applications


def test_application_person_resolution(result):
    apps = rows_by(result, "applications", "application_id")
    assert apps["APP-1"]["person_hash"] == person_hash("rose@mail.example", KEY)
    assert apps["APP-1"]["has_matching_lead"] is True
    # Unknown lead id: kept, flagged as no matching lead, person from the email.
    assert (apps["APP-3"]["has_matching_lead"], apps["APP-3"]["lead_id"]) == (False, "L-404")
    assert apps["APP-3"]["person_hash"] == person_hash("carol@mail.example", KEY)
    # No lead at all: a new person who exists only through the application.
    new = rows_by(result, "persons", "person_hash")[apps["APP-2"]["person_hash"]]
    assert (new["email"], new["first_lead_date"]) == ("new.person@mail.example", None)


def test_future_application_date_is_nulled_not_dropped(result):
    apps = rows_by(result, "applications", "application_id")
    assert apps["APP-4"]["applied_date"] is None and apps["APP-4"]["status"] == "enrolled"
    assert (4, "FUTURE_DATE", "fixed") in reasons(result, "applications")


def test_application_quarantine_reasons(result):
    assert {
        (5, "INVALID_STATUS", "quarantined"),
        (6, "UNKNOWN_INTAKE", "quarantined"),
        (7, "INCONSISTENT_DATES", "quarantined"),
        (9, "MISSING_IDENTITY", "quarantined"),
    } <= reasons(result, "applications")


# --------------------------------------------------------------------------- payments


def test_payments(result):
    pays = rows_by(result, "payments", "transaction_id")
    assert set(pays) == {"T-1", "T-2", "T-5"}
    t1 = pays["T-1"]
    assert (t1["currency"], t1["fx_rate"], t1["amount_kes"]) == ("USD", Decimal("129"), Decimal("50000.40"))
    assert pays["T-2"]["amount_kes"] == Decimal("-10000.00")
    assert pays["T-5"]["application_id"] == "APP-2"  # resolved through the email
    assert {
        (2, "DUPLICATE_TXN", "merged"),
        (4, "CONFLICTING_TXN", "quarantined"),
        (5, "CONFLICTING_TXN", "quarantined"),
        (6, "UNKNOWN_STUDENT", "quarantined"),
        (8, "BAD_AMOUNT", "quarantined"),
        (10, "MISSING_KEY", "quarantined"),
    } <= reasons(result, "payments")


# --------------------------------------------------------------------------- erasure


def test_erased_person_is_dropped_everywhere_without_a_trace(result):
    erased = person_hash("erased@mail.example", KEY)
    assert all(
        r["person_hash"] != erased for t in ("leads", "applications", "persons") for r in result.tables[t]
    )
    assert "T-7" not in rows_by(result, "payments", "transaction_id")
    # No reject rows either: rejects keep raw records, which would keep the data we were asked to delete.
    assert not [r for r in result.rejects.items if "erased" in str(r.raw)]
    assert (
        result.reconciliation["leads"]["suppressed"],
        result.reconciliation["applications"]["suppressed"],
    ) == (1, 1)


# --------------------------------------------------------------------------- spend


def test_spend(result):
    spend = {r["month"]: r for r in result.tables["campaign_spend"]}
    assert spend[date(2026, 4, 1)]["spend_kes"] == Decimal("50500.00")
    assert spend[date(2026, 5, 1)]["spend_kes"] == Decimal("38700.00")  # $300 x 129
    assert (3, "BAD_CURRENCY", "quarantined") in reasons(result, "campaigns")


# --------------------------------------------------------------------------- pandera


def test_clean_fixture_passes_validation(result):
    validate_staging(result.tables)


@pytest.mark.parametrize(
    ("table", "breakage", "message"),
    [
        ("payments", lambda r: r.update(amount_kes=Decimal("1.00")), "conversion"),
        ("payments", lambda r: r.update(payment_type="refund"), "refunds negative"),
        ("applications", lambda r: r.update(status="Enrolled"), "status"),
        ("leads", lambda r: r.update(is_first_touch=not r["is_first_touch"]), "is_first_touch"),
        ("persons", lambda r: r.update(person_hash="alice@example"), "person_hash"),
    ],
)
def test_broken_staging_data_fails_validation(result, table, breakage, message):
    tables = {t: [dict(r) for r in rows] for t, rows in result.tables.items()}
    breakage(tables[table][0])
    with pytest.raises(StagingValidationError, match=message):
        validate_staging(tables)
