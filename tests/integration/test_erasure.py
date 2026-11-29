"""Right to erasure (docs/governance.md, migration 120): a real person from the source data is
erased, the pipeline runs again, and they do not come back, while Finance keeps the money."""

from __future__ import annotations

import psycopg
import pytest

from pipeline.orchestrate import execute_run
from pipeline.publish import refresh_marts
from pipeline.transform.identity import person_hash
from pipeline.transform.normalise import normalise_email, normalise_phone
from tests.conftest import AS_OF, DATA_DIR, HMAC_KEY, SOURCES, pipeline_database

HASH_COUNT = "SELECT count(*) FROM dw.dim_person WHERE person_hash = %s"


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


@pytest.fixture(scope="module")
def erased(settings, admin_conninfo):
    """Erase a person with duplicate lead records, an application and payments, then re-run."""
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, run_id, _, _):
        refresh_marts(conn, run_id)
        conn.execute("UPDATE ops.pipeline_run SET status = 'succeeded', finished_at = now()")
        person = one(
            conn,
            """SELECT l.person_key FROM dw.fact_lead l
               JOIN dw.fact_payment p USING (person_key)
               GROUP BY 1 HAVING count(DISTINCT l.lead_id) > 1 ORDER BY 1 LIMIT 1""",
        )
        email, phone = conn.execute(
            "SELECT email, phone FROM pii.person_contact WHERE person_key = %s", (person,)
        ).fetchone()
        before = {
            "revenue": one(conn, "SELECT sum(amount_kes) FROM dw.fact_payment"),
            "leads": one(conn, "SELECT sum(leads) FROM mart.mart_funnel"),
            "raw_leads": [
                r[0]
                for r in conn.execute("SELECT email FROM raw.leads").fetchall()
                if r[0] and normalise_email(r[0]) == email
            ],
            "payments": one(conn, "SELECT count(*) FROM dw.fact_payment WHERE person_key = %s", person),
        }
        with conn.transaction():
            conn.execute("SET LOCAL ROLE pii_admin")
            counts = one(conn, "SELECT pii.erase_person(%s, 'REQ-2026-001')", person)
        rerun = execute_run(
            conn, as_of=AS_OF, source_dir=DATA_DIR, sources=SOURCES, hmac_key=HMAC_KEY, triggered_by="test"
        )
        yield conn, person, email, phone, before, counts, rerun


def test_the_request_is_recorded_with_evidence_and_no_personal_data(erased):
    conn, person, email, _, before, counts, _ = erased
    record = conn.execute(
        "SELECT person_hash, completed_at, row_counts FROM ops.erasure_suppression"
    ).fetchone()
    assert record[0] == person_hash(email, HMAC_KEY)  # the HMAC, never the email itself
    assert record[1] is not None and record[2] == counts
    assert counts["pii.person_contact"] == 1
    assert counts["raw.leads"] >= len(before["raw_leads"]) >= 2  # every spelling of the email
    assert counts["dw.fact_payment anonymised"] == before["payments"] > 0
    assert email not in str(counts)
    logged = one(conn, "SELECT reason FROM ops.pii_access_log WHERE person_key = %s", person)
    assert logged == "erasure request REQ-2026-001"


def test_no_personal_data_is_left_anywhere(erased):
    conn, person, email, phone, *_ = erased
    for table, column, normalise in (
        ("raw.leads", "email", normalise_email),
        ("raw.leads", "phone", normalise_phone),
        ("raw.applications", "email", normalise_email),
        ("raw.payments", "student_email", normalise_email),
        ("staging.persons", "email", normalise_email),
    ):
        values = [r[0] for r in conn.execute(f"SELECT {column} FROM {table}").fetchall()]
        target = email if "email" in column else phone
        assert not any(v and normalise(v) == target for v in values), table
    assert one(conn, "SELECT count(*) FROM ops.rejects WHERE raw_record::text ILIKE %s", f"%{email}%") == 0
    assert one(conn, "SELECT count(*) FROM pii.person_contact WHERE person_key = %s", person) == 0
    assert one(conn, HASH_COUNT, person_hash(email, HMAC_KEY)) == 0


def test_the_next_run_succeeds_and_does_not_bring_the_person_back(erased):
    conn, person, email, _, before, _, rerun = erased
    assert rerun.succeeded, rerun.error  # every data-quality check still passes
    assert one(conn, HASH_COUNT, person_hash(email, HMAC_KEY)) == 0
    assert one(conn, "SELECT count(*) FROM dw.fact_lead WHERE person_key = %s", person) == 0
    assert one(conn, "SELECT sum(leads) FROM mart.mart_funnel") == before["leads"] - 1  # one person fewer


def test_finance_keeps_every_shilling(erased):
    conn, person, _, _, before, _, _ = erased
    assert one(conn, "SELECT sum(amount_kes) FROM dw.fact_payment") == before["revenue"]
    erased_row = conn.execute(
        "SELECT is_erased, first_lead_date, latest_program_code FROM dw.dim_person WHERE person_key = %s",
        (person,),
    ).fetchone()
    assert erased_row == (True, None, None)  # the payments now belong to an anonymous person


def test_only_pii_admin_can_erase_and_only_once(erased):
    conn, person, *_ = erased
    for role in ("bi_viewer", "bi_finance"):
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute(f"SET LOCAL ROLE {role}")
            conn.execute("SELECT pii.erase_person(%s, 'REQ-X')", (person,))
    with pytest.raises(psycopg.errors.RaiseException, match="already erased"), conn.transaction():
        conn.execute("SET LOCAL ROLE pii_admin")
        conn.execute("SELECT pii.erase_person(%s, 'REQ-2026-002')", (person,))


def test_sql_normalisation_matches_the_pipeline(erased):
    conn, *_ = erased
    for raw in ("ULE.KIMANI7+web@Mailbox.Example ", "a@b.co", "  X@Y.Z"):
        assert one(conn, "SELECT pii.normalise_email(%s)", raw) == normalise_email(raw)
    for raw in ("+254 700 637171", "254773740024", "0109 428 614", "0703-676-050", "0772448513"):
        assert one(conn, "SELECT pii.normalise_phone(%s)", raw) == normalise_phone(raw)
