"""Stage 11: the scale-data generator multiplies the real warehouse without changing what it says.

Run at 3 copies (60,000 lead records) instead of 50, on the test server: every
count triples, while every rate, average and cost per lead stays exactly as in
the real data (the point of copying rather than inventing data).
"""

from __future__ import annotations

import importlib.util
import re
from decimal import Decimal

import psycopg
import pytest

from pipeline.config import PROJECT_ROOT
from tests.conftest import AS_OF, HMAC_KEY

COPIES = 3


def _load_script():
    path = PROJECT_ROOT / "scripts" / "generate_scale_data.py"
    spec = importlib.util.spec_from_file_location("generate_scale_data", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def scaled(settings, admin_conninfo):
    """A database built by the generator (it creates it), dropped afterwards."""
    name = f"moringa_test_scale_{COPIES}"
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("POSTGRES_PORT", str(settings.db.port))  # restored after: the script sets it
        mp.setenv("PII_HMAC_KEY", HMAC_KEY)
        mp.setenv("SLACK_WEBHOOK_URL", "")
        args = ["--database", name, "--copies", str(COPIES), "--port", str(settings.db.port)]
        assert _load_script().main([*args, "--as-of", AS_OF.isoformat()]) == 0
    try:
        with psycopg.connect(settings.db.conninfo(database=name)) as conn:
            yield conn
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


def one(conn, query):
    return conn.execute(query).fetchone()[0]


def test_every_fact_is_multiplied(scaled):
    assert one(scaled, "SELECT count(*) FROM dw.fact_lead") == 20000 * COPIES
    assert one(scaled, "SELECT count(*) FROM dw.fact_application") == 6000 * COPIES
    assert one(scaled, "SELECT count(*) FROM dw.dim_person") == 18640 * COPIES
    assert one(scaled, "SELECT count(*) FROM dw.fact_campaign_spend") == 285  # one row per campaign-month
    # Q1 golden figures (18,400 / 6,000 / 4,175 / 3,063), times the copies
    totals = scaled.execute(
        "SELECT sum(leads), sum(applications), sum(admitted), sum(paid) FROM mart.mart_funnel"
    ).fetchone()
    assert totals == tuple(n * COPIES for n in (18400, 6000, 4175, 3063))


def test_rates_costs_and_durations_are_those_of_the_real_data(scaled):
    revenue = one(scaled, "SELECT sum(collected_kes) FROM mart.mart_revenue WHERE intake_code = '2026-05'")
    assert revenue == Decimal("107154654.87") * COPIES
    spend = one(scaled, "SELECT sum(spend_kes) FROM mart.mart_marketing")
    assert spend == Decimal("8890330.00") * COPIES  # spend scaled with the leads: cost per lead unchanged
    # the copies are independent people with the same journeys: medians are unchanged
    medians = scaled.execute(
        """SELECT copy, percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_apply)
           FROM (SELECT person_key / 10000000 AS copy, days_to_apply FROM mart.mart_person_journey) j
           GROUP BY copy"""
    ).fetchall()
    assert len(medians) == COPIES and len({m for _, m in medians}) == 1


def test_copies_are_new_people_with_valid_keys(scaled):
    assert one(scaled, "SELECT count(DISTINCT person_hash) FROM dw.dim_person") == 18640 * COPIES
    assert one(scaled, "SELECT bool_and(person_hash ~ '^[0-9a-f]{64}$') FROM dw.dim_person")
    # Q5: duplicate lead records stay within a person (1,530 people with duplicates per copy)
    assert one(scaled, "SELECT count(*) FROM dw.fact_lead WHERE NOT is_latest") == 1600 * COPIES


def test_the_generator_refuses_the_configured_database(settings):
    with pytest.raises(SystemExit):
        _load_script().main(["--database", settings.db.name, "--port", str(settings.db.port)])


def test_queries_q1_and_q4_give_the_same_figures_as_the_marts(scaled):
    """The tuned query files and the tuned marts agree (both were rewritten in Stage 11)."""
    q1 = (PROJECT_ROOT / "sql/queries/q1_funnel.sql").read_text()
    paid = sum(row[6] for row in scaled.execute(q1).fetchall())
    assert paid == one(scaled, "SELECT sum(paid) FROM mart.mart_funnel")
    q4 = (PROJECT_ROOT / "sql/queries/q4_time_to_convert.sql").read_text()
    applicants = sum(row[2] for row in scaled.execute(q4).fetchall())
    assert applicants == one(scaled, "SELECT count(*) FROM mart.mart_person_journey")
    assert re.search(r"DISTINCT ON \(a\.person_key\)", q4)
