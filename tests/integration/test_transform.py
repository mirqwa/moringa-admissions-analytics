"""Stage 5 gate: the transform on the REAL data reproduces the golden numbers."""

from __future__ import annotations

from decimal import Decimal

import psycopg
import pytest

from pipeline.migrate import migrate
from pipeline.runs import start_run
from pipeline.transform.identity import person_hash
from pipeline.transform.run import TransformError, run_transform
from tests.conftest import AS_OF, pipeline_database
from tests.conftest import HMAC_KEY as KEY


@pytest.fixture(scope="module")
def loaded(settings, admin_conninfo):
    """One database for the module: migrated, extracted and transformed once (it takes a few seconds)."""
    with pipeline_database(settings, admin_conninfo, load=False) as (conn, run_id, result, _):
        yield conn, run_id, result


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


def test_golden_staging_counts(loaded):
    conn, _, _ = loaded
    counts = {
        t: one(conn, f"SELECT count(*) FROM staging.{t}")
        for t in (
            "intakes",
            "programs",
            "persons",
            "campaigns",
            "leads",
            "applications",
            "payments",
            "campaign_spend",
        )
    }
    assert counts == {
        "intakes": 7,
        "programs": 5,
        "persons": 18640,  # 18,400 from leads + 240 who applied without a lead
        "campaigns": 34,  # 25 paid + 6 offline + 3 "No campaign - <channel>"
        "leads": 20000,
        "applications": 6000,
        "payments": 8526,
        "campaign_spend": 285,
    }


def test_golden_rejects(loaded):
    conn, run_id, _ = loaded
    rows = dict(
        conn.execute(
            "SELECT reason_code, count(*) FROM ops.rejects WHERE run_id = %s GROUP BY 1", (run_id,)
        ).fetchall()
    )
    assert rows == {"DUPLICATE_TXN": 284, "UNKNOWN_STUDENT": 180, "FUTURE_DATE": 20, "DUPLICATE_LEAD": 1600}


def test_payments_reconcile_8990_equals_8526_plus_284_plus_180(loaded):
    _, _, result = loaded
    assert result.reconciliation["payments"] == {
        "raw": 8990,
        "staged": 8526,
        "merged": 284,
        "quarantined": 180,
        "suppressed": 0,
    }


def test_step_log_has_reconciliation_per_source(loaded):
    conn, run_id, _ = loaded
    details = one(
        conn, "SELECT details FROM ops.step_log WHERE run_id = %s AND step = 'transform.payments'", run_id
    )
    assert (details["raw"], details["staged"], details["merged"], details["quarantined"]) == (
        8990,
        8526,
        284,
        180,
    )


def test_golden_money(loaded):
    conn, _, _ = loaded
    assert one(conn, "SELECT sum(amount_kes) FROM staging.payments") == Decimal("503103698.44")
    assert one(conn, "SELECT sum(amount_kes) FROM staging.payments WHERE payment_type = 'refund'") == Decimal(
        "-22574113.93"
    )
    assert one(conn, "SELECT count(*) FROM staging.payments WHERE payment_type = 'refund'") == 359
    # Corrected golden number: design-time profiling misread 'KSh. 39,000' as 0.39 KES (42 rows).
    assert one(conn, "SELECT sum(spend_kes) FROM staging.campaign_spend") == Decimal("8890330.00")
    may = one(
        conn,
        """SELECT sum(p.amount_kes) FROM staging.payments p
           JOIN staging.applications a USING (application_id) WHERE a.intake_code = '2026-05'""",
    )
    # Golden table: 107,154,655 (+/-1, from float profiling). Exact decimal value:
    assert may == Decimal("107154654.87")


def test_golden_statuses_and_people(loaded):
    conn, _, _ = loaded
    statuses = dict(conn.execute("SELECT status, count(*) FROM staging.applications GROUP BY 1").fetchall())
    assert statuses == {
        "enrolled": 2704,
        "admitted": 1112,
        "rejected": 1676,
        "withdrawn": 359,
        "applied": 149,
    }
    assert one(conn, "SELECT count(*) FROM staging.leads WHERE is_first_touch") == 18400
    assert one(conn, "SELECT count(*) FROM staging.applications WHERE NOT has_matching_lead") == 240
    assert one(conn, "SELECT count(*) FROM staging.applications WHERE applied_date IS NULL") == 20
    # 62 email-less leads joined emailed people through their phone; the rest are phone-only people.
    assert one(conn, "SELECT count(*) FROM staging.persons WHERE identity_basis = 'phone'") == 400 - 62 - 2


def test_reject_rows_keep_the_original_record(loaded):
    conn, run_id, _ = loaded
    raw, details, file = conn.execute(
        """SELECT raw_record, details, source_file FROM ops.rejects
           WHERE run_id = %s AND reason_code = 'DUPLICATE_TXN' ORDER BY source_row_num LIMIT 1""",
        (run_id,),
    ).fetchone()
    assert file == "payments.csv"
    assert raw["transaction_id"] == "T-80035" and "exact copy" in details["message"]


def test_no_contact_details_outside_staging_persons(loaded):
    conn, _, _ = loaded
    columns = conn.execute(
        """SELECT table_name, column_name FROM information_schema.columns
           WHERE table_schema = 'staging' AND column_name IN ('email', 'phone', 'full_name')"""
    ).fetchall()
    assert {t for t, _ in columns} == {"persons"}


def test_rerunning_the_transform_gives_the_same_staging(loaded):
    conn, _, _ = loaded
    snapshot = "SELECT md5(string_agg(t::text, '|' ORDER BY t::text)) FROM staging.{} t"
    tables = ("persons", "leads", "applications", "payments", "campaign_spend")
    before = {t: one(conn, snapshot.format(t)) for t in tables}
    run_transform(conn, start_run(conn, AS_OF, "test"), AS_OF, KEY)
    assert {t: one(conn, snapshot.format(t)) for t in tables} == before


def test_erasure_suppression_end_to_end(loaded):
    conn, _, _ = loaded
    email = one(conn, "SELECT email FROM staging.persons WHERE email IS NOT NULL ORDER BY email LIMIT 1")
    hashed = person_hash(email, KEY)
    conn.execute(
        "INSERT INTO ops.erasure_suppression (person_hash, request_ref, requested_at)"
        " VALUES (%s, 'REQ-T1', now())",
        (hashed,),
    )
    try:
        result = run_transform(conn, start_run(conn, AS_OF, "test"), AS_OF, KEY)
        assert one(conn, "SELECT count(*) FROM staging.persons WHERE person_hash = %s", hashed) == 0
        assert one(conn, "SELECT count(*) FROM staging.leads WHERE person_hash = %s", hashed) == 0
        assert sum(c["suppressed"] for c in result.reconciliation.values()) > 0
    finally:
        conn.execute("DELETE FROM ops.erasure_suppression WHERE request_ref = 'REQ-T1'")
        run_transform(conn, start_run(conn, AS_OF, "test"), AS_OF, KEY)  # restore for other tests


def test_transform_refuses_to_run_without_the_hmac_key(loaded):
    conn, _, _ = loaded
    with pytest.raises(TransformError, match="PII_HMAC_KEY"):
        run_transform(conn, start_run(conn, AS_OF, "test"), AS_OF, None)


def test_transform_without_raw_data_fails_clearly(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as conn:
        with pytest.raises(TransformError, match="run the extract step first"):
            run_transform(conn, start_run(conn, AS_OF, "test"), AS_OF, KEY)


def test_a_re_sent_older_file_becomes_current_again(empty_db, tmp_path):
    """Good file -> broken file -> the good file re-sent: the good values must win again,
    although extract does not re-load that version (its rows are already in raw)."""
    from pipeline.extract import extract_all, extract_source
    from pipeline.transform.run import current_raw
    from tests.conftest import DATA_DIR, SOURCES

    migrate(empty_db)
    good = DATA_DIR / "intakes.csv"
    broken = tmp_path / "intakes.csv"
    broken.write_text(good.read_text().replace("2026-01-12", "2026-01-13", 1))

    def january_start(conn):
        return next(r["start_date"] for r in current_raw(conn)["intakes"] if r["intake"] == "2026-01")

    with psycopg.connect(empty_db, autocommit=True) as conn:
        extract_all(conn, start_run(conn, AS_OF, "test"), DATA_DIR, SOURCES)
        assert january_start(conn) == "2026-01-12"
        extract_source(conn, start_run(conn, AS_OF, "test"), "intakes", broken)
        assert january_start(conn) == "2026-01-13"
        resent = extract_source(conn, start_run(conn, AS_OF, "test"), "intakes", good)
        assert resent.skipped  # not stored twice ...
        assert january_start(conn) == "2026-01-12"  # ... but current again
