"""Stage 6 gate: the warehouse load is correct, idempotent, incremental, SCD2-aware and atomic."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from pipeline.extract import DeliveryPolicy, extract_source
from pipeline.load import LOAD_STEPS, LoadError, load_campaigns, load_intakes, load_warehouse
from pipeline.runs import start_run
from pipeline.transform.run import run_transform
from tests.conftest import AS_OF, HMAC_KEY, pipeline_database

WAREHOUSE_TABLES = (
    "dw.dim_intake",
    "dw.dim_program",
    "dw.dim_campaign",
    "dw.dim_person",
    "pii.person_contact",
    "dw.fact_lead",
    "dw.fact_application",
    "dw.fact_payment",
    "dw.fact_campaign_spend",
)


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


def checksum(conn, table: str) -> str:
    """Fingerprint of every column of every row, including lineage columns."""
    return one(conn, f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {table} t")


def checksums(conn) -> dict[str, str]:
    return {t: checksum(conn, t) for t in WAREHOUSE_TABLES}


def full_run(conn, triggered_by="test"):
    run_id = start_run(conn, AS_OF, triggered_by)
    run_transform(conn, run_id, AS_OF, HMAC_KEY)
    return {r.table: r for r in load_warehouse(conn, run_id)}


@pytest.fixture(scope="module")
def warehouse(settings, admin_conninfo):
    """Real data extracted, transformed and loaded once for the read-only golden tests."""
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, _, _, _):
        yield conn


@pytest.fixture
def fresh_warehouse(settings, admin_conninfo):
    """A private loaded warehouse for tests that change data."""
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, _, _, _):
        yield conn


# =============================================================================
# Golden numbers
# =============================================================================


def test_golden_row_counts(warehouse):
    counts = {t: one(warehouse, f"SELECT count(*) FROM {t}") for t in WAREHOUSE_TABLES}
    assert counts == {
        "dw.dim_intake": 7,
        "dw.dim_program": 5,
        "dw.dim_campaign": 35,  # 34 from the data + the fixed 'Unknown' member
        "dw.dim_person": 18640,
        "pii.person_contact": 18640,
        "dw.fact_lead": 20000,
        "dw.fact_application": 6000,
        "dw.fact_payment": 8526,
        "dw.fact_campaign_spend": 285,
    }


def test_golden_funnel_and_statuses(warehouse):
    assert one(warehouse, "SELECT count(*) FROM dw.fact_lead WHERE is_first_touch") == 18400
    statuses = dict(
        warehouse.execute("SELECT status, count(*) FROM dw.fact_application GROUP BY 1").fetchall()
    )
    assert statuses == {
        "enrolled": 2704,
        "admitted": 1112,
        "rejected": 1676,
        "withdrawn": 359,
        "applied": 149,
    }
    assert one(warehouse, "SELECT count(*) FROM dw.fact_application WHERE is_admitted") == 4175
    paid = """SELECT count(DISTINCT application_id) FROM dw.fact_payment WHERE payment_type = 'payment'"""
    assert one(warehouse, paid) == 3063


def test_golden_money(warehouse):
    assert one(warehouse, "SELECT sum(amount_kes) FROM dw.fact_payment") == Decimal("503103698.44")
    refunds = "SELECT count(*), sum(amount_kes) FROM dw.fact_payment WHERE payment_type = 'refund'"
    assert warehouse.execute(refunds).fetchone() == (359, Decimal("-22574113.93"))
    may = """SELECT sum(p.amount_kes) FROM dw.fact_payment p JOIN dw.dim_intake i USING (intake_key)
             WHERE i.intake_code = '2026-05'"""
    assert one(warehouse, may) == Decimal("107154654.87")
    assert one(warehouse, "SELECT sum(spend_kes) FROM dw.fact_campaign_spend") == Decimal("8890330.00")


def test_program_history_and_fee_by_intake_start(warehouse):
    history = warehouse.execute(
        """SELECT program_name, fee_kes, valid_from, valid_to, is_current FROM dw.dim_program
           WHERE program_code = 'SE' ORDER BY valid_from"""
    ).fetchall()
    assert history == [
        ("Software Engineering", Decimal("200000.00"), date(2025, 1, 1), date(2026, 3, 1), False),
        ("Full-Stack Software Engineering", Decimal("210000.00"), date(2026, 3, 1), date(9999, 12, 31), True),
    ]
    # Applications use the version valid on the intake START date, whatever name the form used:
    fees = dict(
        warehouse.execute(
            """SELECT i.intake_code, min(p.fee_kes) FROM dw.fact_application a
               JOIN dw.dim_program p USING (program_key) JOIN dw.dim_intake i USING (intake_key)
               WHERE p.program_code = 'SE' AND i.intake_code IN ('2026-01', '2026-03')
               GROUP BY 1 HAVING min(p.fee_kes) = max(p.fee_kes)"""
        ).fetchall()
    )
    assert fees == {"2026-01": Decimal("200000.00"), "2026-03": Decimal("210000.00")}


def test_unknown_lead_applications_kept_and_people_pseudonymous(warehouse):
    assert one(warehouse, "SELECT count(*) FROM dw.fact_application WHERE NOT has_matching_lead") == 240
    assert one(warehouse, "SELECT count(*) FROM dw.fact_application WHERE applied_date_key IS NULL") == 20
    columns = {r[0] for r in warehouse.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = 'dw'"
    )}  # fmt: skip
    assert not {"email", "phone", "full_name"} & columns


# =============================================================================
# Idempotency
# =============================================================================


def test_second_run_changes_nothing(fresh_warehouse):
    before = checksums(fresh_warehouse)
    counts = full_run(fresh_warehouse)

    assert all(c.inserted == 0 and c.updated == 0 for c in counts.values())
    assert checksums(fresh_warehouse) == before  # including _run_id and _updated_at


# =============================================================================
# Incremental (delta file) load
# =============================================================================

LEADS_HEADER = "lead_id,email,phone,full_name,program_interest,campaign,source,created_date,updated_at\n"


def test_delta_file_updates_one_lead_and_inserts_one(fresh_warehouse, tmp_path):
    conn = fresh_warehouse
    # A person with a single lead record, so changing it cannot move first-touch/latest flags.
    lead_id, email, phone = conn.execute(
        """SELECT f.lead_id, c.email, c.phone FROM dw.fact_lead f JOIN pii.person_contact c USING (person_key)
           WHERE c.email IS NOT NULL AND f.person_key IN (
               SELECT person_key FROM dw.fact_lead GROUP BY 1 HAVING count(*) = 1)
           ORDER BY f.lead_id LIMIT 1"""
    ).fetchone()
    untouched = {t: checksum(conn, t) for t in ("dw.fact_application", "dw.fact_payment", "dw.dim_program")}
    leads_before = one(conn, "SELECT count(*) FROM dw.fact_lead")

    delta = tmp_path / "leads.csv"
    delta.write_text(
        LEADS_HEADER
        # changed: new program interest and a later update time
        + f"{lead_id},{email},{phone},Changed Person,Cybersecurity,,Organic,2025-12-01,2026-11-19 10:00:00\n"
        # new: a brand-new person
        + "L-99999,brand.new@mailbox.example,0799000000,New Person,Data Science,"
        + "facebook-data-science-2026-11,Facebook,2026-11-10,2026-11-10 12:00:00\n"
    )
    run_id = start_run(conn, AS_OF, "test")
    extract_source(conn, run_id, "leads", delta, DeliveryPolicy(delta=frozenset({"leads"})))
    run_transform(conn, run_id, AS_OF, HMAC_KEY)
    counts = {r.table: r for r in load_warehouse(conn, run_id)}

    assert (counts["fact_lead"].inserted, counts["fact_lead"].updated) == (1, 1)
    assert (counts["dim_person"].inserted, counts["dim_person"].updated) == (
        1,
        1,
    )  # new person; latest program
    assert one(conn, "SELECT count(*) FROM dw.fact_lead") == leads_before + 1
    changed = conn.execute(
        """SELECT p.program_code, f._run_id FROM dw.fact_lead f JOIN dw.dim_program p USING (program_key)
           WHERE f.lead_id = %s""",
        (lead_id,),
    ).fetchone()
    assert changed == ("CYB", run_id)
    # Everything else is exactly as before (the other 19,999 leads come from the older file version).
    assert {t: checksum(conn, t) for t in untouched} == untouched
    assert one(conn, "SELECT count(*) FROM dw.fact_lead WHERE _run_id = %s", run_id) == 2


# =============================================================================
# SCD Type 2
# =============================================================================


def test_new_fee_closes_old_version_and_reprices_later_intakes(fresh_warehouse, tmp_path):
    conn = fresh_warehouse
    fees = tmp_path / "program_fees.csv"
    fees.write_text("program,effective_from,fee_kes\nData Science,2026-09-01,220000\n")  # delta: one new fee
    run_id = start_run(conn, AS_OF, "test")
    extract_source(conn, run_id, "program_fees", fees, DeliveryPolicy(delta=frozenset({"program_fees"})))
    run_transform(conn, run_id, AS_OF, HMAC_KEY)
    load_warehouse(conn, run_id)

    history = conn.execute(
        """SELECT fee_kes, valid_from, valid_to, is_current FROM dw.dim_program
           WHERE program_code = 'DS' ORDER BY valid_from"""
    ).fetchall()
    assert history == [
        (Decimal("200000.00"), date(2025, 1, 1), date(2026, 9, 1), False),  # closed, not overwritten
        (Decimal("220000.00"), date(2026, 9, 1), date(9999, 12, 31), True),
    ]
    by_intake = dict(
        conn.execute(
            """SELECT i.intake_code, max(p.fee_kes) FROM dw.fact_application a
               JOIN dw.dim_program p USING (program_key) JOIN dw.dim_intake i USING (intake_key)
               WHERE p.program_code = 'DS' GROUP BY 1"""
        ).fetchall()
    )
    assert by_intake["2026-07"] == Decimal("200000.00")  # started before 1 Sep: old fee
    assert by_intake["2026-09"] == Decimal("220000.00")  # starts 14 Sep: new fee


# =============================================================================
# Atomicity and safety
# =============================================================================


def test_failure_half_way_rolls_back_everything(fresh_warehouse):
    conn = fresh_warehouse
    conn.execute("UPDATE staging.intakes SET start_date = start_date + 1 WHERE intake_code = '2027-01'")
    conn.execute("UPDATE staging.campaigns SET channel = 'Organic' WHERE campaign_name = 'Referral Program'")
    before = checksums(conn)

    def boom(conn, run_id):
        raise RuntimeError("simulated crash after two tables were written")

    with pytest.raises(RuntimeError, match="simulated crash"):
        load_warehouse(conn, start_run(conn, AS_OF, "test"), steps=[load_intakes, load_campaigns, boom])

    assert checksums(conn) == before


def test_unresolvable_key_stops_the_load_with_a_clear_message(fresh_warehouse):
    conn = fresh_warehouse
    # A lead pointing at a campaign that exists nowhere: an inner join would silently drop it.
    conn.execute(
        "UPDATE staging.leads SET campaign_name = 'Never Existed' WHERE lead_id = "
        "(SELECT min(lead_id) FROM staging.leads)"
    )
    before = checksums(conn)

    with pytest.raises(LoadError, match="1 row.*resolved_leads: campaign not found"):
        load_warehouse(conn, start_run(conn, AS_OF, "test"), steps=LOAD_STEPS)

    assert checksums(conn) == before


def test_step_log_records_inserted_updated_unchanged(fresh_warehouse):
    conn = fresh_warehouse
    run_id = start_run(conn, AS_OF, "test")
    run_transform(conn, run_id, AS_OF, HMAC_KEY)
    load_warehouse(conn, run_id)
    details = one(
        conn, "SELECT details FROM ops.step_log WHERE run_id = %s AND step = 'load.fact_lead'", run_id
    )
    assert details == {"inserted": 0, "updated": 0, "unchanged": 20000}
