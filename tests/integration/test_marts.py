"""Stage 8 gate: the five Task 1.2 queries return the golden figures, and every mart,
rolled up, equals its query row by row."""

from __future__ import annotations

import uuid
from collections import defaultdict
from decimal import ROUND_HALF_UP, Decimal

import psycopg
import pytest
from psycopg.rows import dict_row

from pipeline.config import PROJECT_ROOT
from pipeline.migrate import migrate
from pipeline.publish import MARTS, refresh_marts
from tests.conftest import pipeline_database

QUERIES = PROJECT_ROOT / "sql" / "queries"


def run_query(conn, name: str) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute((QUERIES / name).read_text()).fetchall()


def rows(conn, query: str, *params) -> list[dict]:
    return conn.cursor(row_factory=dict_row).execute(query, params).fetchall()


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


def pct(numerator, denominator):
    """Same rounding as SQL round(100.0 * a / nullif(b, 0), 1)."""
    if not denominator:
        return None
    return (Decimal(100) * numerator / denominator).quantize(Decimal("0.1"), ROUND_HALF_UP)


@pytest.fixture(scope="module")
def dw(settings, admin_conninfo):
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, run_id, _, _):
        refresh_marts(conn, run_id)
        yield conn


# =============================================================================
# Q1 funnel
# =============================================================================


def test_q1_golden_funnel_totals(dw):
    q1 = run_query(dw, "q1_funnel.sql")
    totals = {k: sum(r[k] for r in q1) for k in ("leads", "applications", "admitted", "paid")}
    assert totals == {"leads": 18400, "applications": 6000, "admitted": 4175, "paid": 3063}
    assert len(q1) == 28  # 7 intakes x 4 programs
    assert {r["program_name"] for r in q1 if r["program_code"] == "SE"} == {"Full-Stack Software Engineering"}


def test_q1_step_conversions_divide_by_the_previous_stage(dw):
    for r in run_query(dw, "q1_funnel.sql"):
        assert r["lead_to_application_pct"] == pct(r["applications"], r["leads"])
        assert r["application_to_admitted_pct"] == pct(r["admitted"], r["applications"])
        assert r["admitted_to_paid_pct"] == pct(r["paid"], r["admitted"])


def test_mart_funnel_rolled_up_equals_q1(dw):
    rolled = defaultdict(lambda: defaultdict(int))
    for r in rows(dw, "SELECT * FROM mart.mart_funnel"):
        key = (r["intake_code"], r["program_code"])
        for k in ("leads", "applications", "admitted", "paid"):
            rolled[key][k] += r[k]
    stages = ("leads", "applications", "admitted", "paid")
    q1 = run_query(dw, "q1_funnel.sql")
    q1 = {(r["intake_code"], r["program_code"]): {k: r[k] for k in stages} for r in q1}
    assert {k: dict(v) for k, v in rolled.items()} == q1


def test_mart_funnel_channels(dw):
    query = "SELECT channel, sum(applications) FROM mart.mart_funnel GROUP BY 1"
    by_channel = dict(dw.execute(query).fetchall())
    assert by_channel["Unknown"] == 240  # applicants with no lead record
    assert one(dw, "SELECT sum(leads) FROM mart.mart_funnel WHERE channel = 'Unknown'") == 0


# =============================================================================
# Q2 marketing efficiency
# =============================================================================


def test_q2_spend_total_and_unpaid_channels_have_no_cost(dw):
    q2 = run_query(dw, "q2_marketing_efficiency.sql")
    assert sum(r["spend_kes"] or 0 for r in q2) == Decimal("8890330.00")
    assert sum(r["new_leads"] for r in q2) == 18400
    assert sum(r["campaigns_missing_spend"] or 0 for r in q2) == 15  # same as the data-quality warning
    unpaid = [r for r in q2 if r["channel"] in ("WhatsApp", "Referral", "Events", "Organic")]
    assert unpaid and all(
        r["spend_kes"] is None and r["cost_per_lead_kes"] is None and r["cost_per_lead_3m_avg_kes"] is None
        for r in unpaid
    )  # "no spend", never 0
    assert len(q2) == 9 * 12  # every channel has every month, so "last 3 rows" = "last 3 months"


def test_q2_rolling_average_by_hand(dw):
    q2 = {(r["channel"], r["month"].isoformat()): r for r in run_query(dw, "q2_marketing_efficiency.sql")}
    march = q2[("Facebook", "2026-03-01")]
    # Facebook Jan-Mar 2026: spend 206,000 + 132,500 + 208,500 = 547,000 KES;
    # new leads 331 + 288 + 332 = 951; 547,000 / 951 = 575.18 KES per lead.
    jan, feb = q2[("Facebook", "2026-01-01")], q2[("Facebook", "2026-02-01")]
    assert [m["spend_kes"] for m in (jan, feb, march)] == [Decimal(206000), Decimal(132500), Decimal(208500)]
    assert [m["new_leads"] for m in (jan, feb, march)] == [331, 288, 332]
    assert march["cost_per_lead_3m_avg_kes"] == Decimal("575.18")


def test_q2_rolling_average_everywhere(dw):
    q2 = run_query(dw, "q2_marketing_efficiency.sql")
    by_channel = defaultdict(list)
    for r in q2:
        by_channel[r["channel"]].append(r)
    for months in by_channel.values():
        for i, r in enumerate(months):
            window = months[max(0, i - 2) : i + 1]
            spend = [m["spend_kes"] for m in window]
            leads = sum(m["new_leads"] for m in window)
            expected = (
                None
                if any(s is None for s in spend) or leads == 0
                else (sum(spend) / leads).quantize(Decimal("0.01"), ROUND_HALF_UP)
            )
            # SQL sum() skips NULLs; a paid channel never has a NULL month here, an unpaid one is all NULL.
            assert r["cost_per_lead_3m_avg_kes"] == expected, (r["channel"], r["month"])


def test_mart_marketing_equals_q2(dw):
    mart = rows(dw, "SELECT * FROM mart.mart_marketing ORDER BY channel, month")
    for r in mart:
        del r["channel_type"]
    assert mart == run_query(dw, "q2_marketing_efficiency.sql")


# =============================================================================
# Q3 revenue
# =============================================================================


def test_q3_golden_revenue(dw):
    q3 = {r["intake_code"]: r for r in run_query(dw, "q3_revenue_vs_expected.sql")}
    assert q3["2026-05"]["collected_kes"] == Decimal("107154654.87")
    assert sum(r["collected_kes"] for r in q3.values()) == Decimal("503103698.44")
    assert sum(r["refunds_kes"] for r in q3.values()) == Decimal("-22574113.93")
    assert all(r["outstanding_kes"] >= 0 for r in q3.values())
    assert sum(r["enrolled"] for r in q3.values()) == 2704


def test_mart_revenue_rolled_up_equals_q3(dw):
    columns = ("enrolled", "payments_kes", "refunds_kes", "collected_kes", "expected_kes", "outstanding_kes")
    rolled = defaultdict(lambda: defaultdict(Decimal))
    for r in rows(dw, "SELECT * FROM mart.mart_revenue"):
        for c in columns:
            rolled[r["intake_code"]][c] += r[c]
    for r in run_query(dw, "q3_revenue_vs_expected.sql"):
        assert {c: rolled[r["intake_code"]][c] for c in columns} == {c: r[c] for c in columns}
        assert r["collected_pct"] == pct(r["collected_kes"], r["expected_kes"])


# =============================================================================
# Q4 time to convert
# =============================================================================


def test_q4_percentiles_are_non_negative_and_exclusions_counted(dw):
    q4 = run_query(dw, "q4_time_to_convert.sql")
    assert {r["program_code"] for r in q4} == {"CYB", "DS", "SE", "UX"}
    assert sum(r["applicants"] for r in q4) == 6000
    for r in q4:
        for col in ("days_to_apply_median", "days_to_apply_p90", "days_to_pay_median", "days_to_pay_p90"):
            assert r[col] >= 0
        assert r["days_to_apply_median"] <= r["days_to_apply_p90"]
        assert r["apply_excluded_negative"] == 0 and r["pay_excluded_negative"] == 0  # 0 on this data


def test_mart_person_journey_aggregated_equals_q4(dw):
    from_mart = rows(
        dw,
        """SELECT program_code, count(*) AS applicants,
                  count(*) FILTER (WHERE days_to_apply >= 0) AS apply_n,
                  percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_apply)
                      FILTER (WHERE days_to_apply >= 0) AS days_to_apply_median,
                  percentile_cont(0.9) WITHIN GROUP (ORDER BY days_to_pay)
                      FILTER (WHERE days_to_pay >= 0) AS days_to_pay_p90
           FROM mart.mart_person_journey GROUP BY 1 ORDER BY 1""",
    )
    keys = ("program_code", "applicants", "apply_n", "days_to_apply_median", "days_to_pay_p90")
    assert from_mart == [{k: r[k] for k in keys} for r in run_query(dw, "q4_time_to_convert.sql")]


# =============================================================================
# Q5 duplicate leads
# =============================================================================


def test_q5_golden_duplicates_and_survivor_matches_the_pipeline(dw):
    q5 = run_query(dw, "q5_duplicate_leads.sql")
    assert len(q5) == 1530  # people with more than one lead record
    assert sum(len(r["dropped_lead_ids"]) for r in q5) == 1600  # = the DUPLICATE_LEAD count
    # The pipeline chose the latest record in Python (fact_lead.is_latest): same answer.
    latest = dict(dw.execute("SELECT person_key, lead_id FROM dw.fact_lead WHERE is_latest").fetchall())
    assert all(r["kept_lead_id"] == latest[r["person_key"]] for r in q5)


def test_q5_on_a_hand_built_fixture(empty_db):
    """One person, four lead records: the latest update wins; a tie goes to the later created date."""
    migrate(empty_db)
    run = uuid.uuid4()
    with psycopg.connect(empty_db, autocommit=True) as conn:
        program = one(
            conn,
            "INSERT INTO dw.dim_program (program_code, program_name, fee_kes, valid_from)"
            " VALUES ('DS', 'Data Science', 200000, '2025-01-01') RETURNING program_key",
        )
        people = [
            one(
                conn,
                "INSERT INTO dw.dim_person (person_hash, identity_basis) VALUES (%s, 'email')"
                " RETURNING person_key",
                h * 64,
            )  # fmt: skip
            for h in ("a", "b")
        ]
        leads = [  # (lead, person, created, updated)
            ("L-1", people[0], 20260105, "2026-01-05 09:00"),
            ("L-2", people[0], 20260110, "2026-03-01 12:00"),  # tie on updated_at ...
            ("L-3", people[0], 20260120, "2026-03-01 12:00"),  # ... later created: kept
            ("L-4", people[0], 20260125, "2026-02-01 08:00"),
            ("L-5", people[1], 20260201, "2026-02-01 08:00"),  # single record: not a duplicate
        ]
        for lead_id, person, created, updated in leads:
            conn.execute(
                """INSERT INTO dw.fact_lead (lead_id, person_key, program_key, campaign_key, created_date_key,
                                             updated_at, is_first_touch, is_latest, _run_id)
                   VALUES (%s, %s, %s, -1, %s, %s, %s, %s, %s)""",
                (lead_id, person, program, created, updated, lead_id in ("L-1", "L-5"),
                 lead_id in ("L-3", "L-5"), run),
            )  # fmt: skip
        result = run_query(conn, "q5_duplicate_leads.sql")
    assert [(r["records"], r["kept_lead_id"], r["dropped_lead_ids"]) for r in result] == [
        (4, "L-3", ["L-2", "L-4", "L-1"])  # dropped in rank order: newest first
    ]


# =============================================================================
# Reconciliation, access and publishing
# =============================================================================


def test_mart_reconciliation_accounts_for_every_row_and_shilling(dw):
    recon = {r["source"]: r for r in rows(dw, "SELECT * FROM mart.mart_reconciliation")}
    assert set(recon) == {"intakes", "program_fees", "leads", "applications", "payments", "campaigns"}
    for r in recon.values():
        accounted = r["loaded_rows"] + r["merged_rows"] + r["quarantined_rows"] + r["suppressed_rows"]
        assert r["raw_rows"] == accounted
    pay = recon["payments"]
    counts = (pay["raw_rows"], pay["loaded_rows"], pay["merged_rows"], pay["quarantined_rows"])
    assert counts == (8990, 8526, 284, 180)
    assert pay["reported_kes"] == Decimal("503103698.44")
    assert pay["unattributed_kes"] == Decimal("11707006.18")  # assumption C-2: reported separately
    assert pay["raw_kes"] == pay["reported_kes"] + pay["duplicate_kes"] + pay["unattributed_kes"]
    assert (recon["leads"]["flagged_rows"], recon["applications"]["fixed_rows"]) == (1600, 20)


@pytest.mark.parametrize(
    ("role", "mart", "allowed"),
    [
        ("bi_viewer", "mart_funnel", True),
        ("bi_viewer", "mart_person_journey", True),
        ("bi_viewer", "mart_revenue", False),
        ("bi_viewer", "mart_reconciliation", False),
        ("bi_finance", "mart_revenue", True),
        ("bi_finance", "mart_funnel", True),  # finance inherits everything a viewer has
    ],
)
def test_money_marts_are_finance_only(dw, role, mart, allowed):
    with dw.transaction(force_rollback=True):
        dw.execute(f"SET LOCAL ROLE {role}")
        if allowed:
            dw.execute(f"SELECT count(*) FROM mart.{mart}")
        else:
            with pytest.raises(psycopg.errors.InsufficientPrivilege), dw.transaction():
                dw.execute(f"SELECT count(*) FROM mart.{mart}")


def test_publish_records_a_step_and_every_mart_has_rows(dw):
    counts = rows(dw, "SELECT details FROM ops.step_log WHERE step = 'publish'")[-1]["details"]
    assert set(counts) == set(MARTS) and all(n > 0 for n in counts.values())


def test_marts_are_empty_but_queryable_right_after_migration(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as conn:
        for mart in MARTS:
            assert one(conn, f"SELECT count(*) FROM mart.{mart}") == 0
        refresh_marts(conn, _a_run(conn))  # CONCURRENTLY works on a freshly created, empty mart


def _a_run(conn):
    from pipeline.runs import start_run
    from tests.conftest import AS_OF

    return start_run(conn, AS_OF, "test")
