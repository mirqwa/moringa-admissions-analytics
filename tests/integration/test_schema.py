"""Stage 2 gate: the warehouse schema enforces the design's rules by itself.

Each "rejected" test inserts one row that breaks a rule and expects PostgreSQL
to refuse it. If the pipeline ever has a bug, these constraints are the last
line of defence, so they are tested directly rather than assumed.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import date
from decimal import Decimal

import psycopg
import pytest
from psycopg import errors

from pipeline.migrate import migrate

RUN = uuid.uuid4()
HASH_A = "a" * 64
HASH_B = "b" * 64


@pytest.fixture
def conn(empty_db: str) -> Iterator[psycopg.Connection]:
    """Migrated database with one minimal row in each dimension."""
    migrate(empty_db)
    with psycopg.connect(empty_db) as c:
        c.execute(
            "INSERT INTO dw.dim_person (person_hash, identity_basis) VALUES (%s, 'email'), (%s, 'phone')",
            (HASH_A, HASH_B),
        )
        c.execute(
            """
            INSERT INTO dw.dim_program (program_code, program_name, fee_kes, valid_from, valid_to)
            VALUES ('SE', 'Software Engineering', 200000, '2025-01-01', '2026-03-01'),
                   ('SE', 'Full-Stack Software Engineering', 210000, '2026-03-01', '9999-12-31');
            INSERT INTO dw.dim_intake (intake_code, start_date) VALUES ('2026-05', '2026-05-11');
            INSERT INTO dw.dim_campaign (campaign_name, channel, channel_type, program_code)
            VALUES ('Facebook - Software Engineering', 'Facebook', 'paid', 'SE');
            """
        )
        c.commit()
        yield c


def key(conn: psycopg.Connection, query: str) -> int:
    return conn.execute(query).fetchone()[0]


def insert_application(conn, app_id="APP-1", status="enrolled", applied=20260401, decided=20260415):
    conn.execute(
        """
        INSERT INTO dw.fact_application (application_id, person_key, program_key, intake_key,
            lead_id, has_matching_lead, status, applied_date_key, decision_date_key, _run_id)
        VALUES (%s, (SELECT min(person_key) FROM dw.dim_person),
                (SELECT program_key FROM dw.dim_program WHERE is_current),
                (SELECT intake_key FROM dw.dim_intake), NULL, false, %s, %s, %s, %s)
        """,
        (app_id, status, applied, decided, RUN),
    )


def insert_payment(conn, txn="T-1", ptype="payment", amount=50000, currency="KES", rate=1, kes=None):
    conn.execute(
        """
        INSERT INTO dw.fact_payment (transaction_id, application_id, person_key, program_key, intake_key,
            payment_date_key, payment_type, amount_orig, currency, fx_rate, amount_kes, _run_id)
        SELECT %s, a.application_id, a.person_key, a.program_key, a.intake_key, 20260420,
               %s, %s, %s, %s, %s, %s
        FROM dw.fact_application a WHERE a.application_id = 'APP-1'
        """,
        (txn, ptype, amount, currency, rate, amount * rate if kes is None else kes, RUN),
    )


def insert_lead(conn, lead_id, person_hash, first_touch, latest):
    conn.execute(
        """
        INSERT INTO dw.fact_lead (lead_id, person_key, program_key, campaign_key, intake_key,
            created_date_key, updated_at, is_first_touch, is_latest, _run_id)
        VALUES (%s, (SELECT person_key FROM dw.dim_person WHERE person_hash = %s),
                (SELECT program_key FROM dw.dim_program WHERE is_current),
                (SELECT min(campaign_key) FROM dw.dim_campaign WHERE campaign_key > 0),
                (SELECT intake_key FROM dw.dim_intake), 20260401, '2026-04-02 10:00', %s, %s, %s)
        """,
        (lead_id, person_hash, first_touch, latest, RUN),
    )


# --------------------------------------------------------------------------
# Structure
# --------------------------------------------------------------------------

EXPECTED_TABLES = {
    "dw": {
        "dim_date",
        "dim_person",
        "dim_program",
        "dim_intake",
        "dim_campaign",
        "fact_lead",
        "fact_application",
        "fact_payment",
        "fact_campaign_spend",
    },
    "ops": {
        "schema_migrations",
        "pipeline_run",
        "step_log",
        "reason_code",
        "rejects",
        "source_file",
        "dq_result",
        "alert",
        "erasure_suppression",
        "pii_access_log",
    },
    "pii": {"person_contact"},
}


def test_all_tables_exist(conn):
    rows = conn.execute(
        "SELECT table_schema, table_name FROM information_schema.tables "
        "WHERE table_schema IN ('dw', 'ops', 'pii')"
    ).fetchall()
    found: dict[str, set[str]] = {}
    for schema, table in rows:
        found.setdefault(schema, set()).add(table)
    assert found == EXPECTED_TABLES


def test_every_warehouse_table_states_its_grain(conn):
    rows = conn.execute(
        "SELECT c.relname, obj_description(c.oid) FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'dw' AND c.relkind = 'r'"
    ).fetchall()
    missing = [name for name, comment in rows if not (comment or "").startswith("Grain:")]
    assert missing == []


def test_every_foreign_key_column_is_indexed(conn):
    """Unindexed FK columns make joins and deletes slow; every one must lead some index."""
    unindexed = conn.execute(
        """
        SELECT c.conrelid::regclass::text, a.attname
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f'
          AND c.connamespace = 'dw'::regnamespace
          AND NOT EXISTS (
              SELECT 1 FROM pg_index i
              WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1])
        """
    ).fetchall()
    assert unindexed == []


def test_date_dimension_is_complete_and_consistent(conn):
    days, first, last = conn.execute(
        "SELECT count(*), min(full_date), max(full_date) FROM dw.dim_date"
    ).fetchone()
    assert (days, str(first), str(last)) == (1095, "2025-01-01", "2027-12-31")
    row = conn.execute(
        "SELECT month_name, month_start, day_of_week, is_weekend FROM dw.dim_date WHERE date_key = 20260511"
    ).fetchone()
    assert row == ("May", date(2026, 5, 1), 1, False)  # 11 May 2026 is a Monday


def test_intake_lead_cutoff_is_14_days_before_start(conn):
    assert str(key(conn, "SELECT lead_cutoff_date FROM dw.dim_intake WHERE intake_code = '2026-05'")) == (
        "2026-04-27"
    )


def test_program_versions_share_lineage_and_one_is_current(conn):
    rows = conn.execute(
        "SELECT program_name, fee_kes, is_current FROM dw.dim_program"
        " WHERE program_code = 'SE' ORDER BY valid_from"
    ).fetchall()
    assert [(n, int(f), c) for n, f, c in rows] == [
        ("Software Engineering", 200000, False),
        ("Full-Stack Software Engineering", 210000, True),
    ]


def test_reason_codes_are_seeded(conn):
    assert key(conn, "SELECT count(*) FROM ops.reason_code") >= 10
    action = key(conn, "SELECT action FROM ops.reason_code WHERE reason_code = 'UNKNOWN_STUDENT'")
    assert action == "quarantined"


# --------------------------------------------------------------------------
# Valid rows are accepted (so the rejection tests below prove something)
# --------------------------------------------------------------------------


def test_valid_facts_are_accepted(conn):
    insert_application(conn)
    insert_payment(conn, "T-1", "payment", 387.60, "USD", 129, 50000.40)
    insert_payment(conn, "T-2", "refund", -10000)
    insert_lead(conn, "L-1", HASH_A, True, True)
    conn.execute(
        "INSERT INTO dw.fact_campaign_spend (campaign_key, month_key, spend_orig, currency, fx_rate,"
        " spend_kes, _run_id)"
        " SELECT min(campaign_key), 20260501, 300, 'USD', 129, 38700, %s FROM dw.dim_campaign"
        " WHERE campaign_key > 0",
        (RUN,),
    )
    assert key(conn, "SELECT sum(amount_kes) FROM dw.fact_payment") == Decimal(
        "40000.40"
    )  # exact: money is numeric, never float
    assert key(conn, "SELECT is_admitted FROM dw.fact_application") is True


# --------------------------------------------------------------------------
# Invalid rows are rejected by the database
# --------------------------------------------------------------------------


def test_overlapping_program_versions_are_rejected(conn):
    with pytest.raises(errors.ExclusionViolation):
        conn.execute(
            "INSERT INTO dw.dim_program (program_code, program_name, fee_kes, valid_from, valid_to)"
            " VALUES ('SE', 'Overlapping', 205000, '2026-02-01', '2026-04-01')"
        )


def test_refund_with_positive_amount_is_rejected(conn):
    insert_application(conn)
    with pytest.raises(errors.CheckViolation, match="sign_matches_type"):
        insert_payment(conn, "T-9", "refund", 10000)


def test_wrong_kes_conversion_is_rejected(conn):
    insert_application(conn)
    with pytest.raises(errors.CheckViolation, match="kes_conversion"):
        insert_payment(conn, "T-9", "payment", 100, "USD", 129, 100)  # forgot to convert


def test_unknown_status_is_rejected(conn):
    with pytest.raises(errors.CheckViolation):
        insert_application(conn, status="Enrolled ")  # un-normalised value must never reach dw


def test_decided_application_without_decision_date_is_rejected(conn):
    with pytest.raises(errors.CheckViolation, match="decision_matches_status"):
        insert_application(conn, status="rejected", decided=None)


def test_decision_before_application_is_rejected(conn):
    with pytest.raises(errors.CheckViolation, match="decision_after_applied"):
        insert_application(conn, applied=20260415, decided=20260401)


def test_fact_pointing_to_missing_dimension_is_rejected(conn):
    with pytest.raises(errors.ForeignKeyViolation):
        conn.execute(
            "INSERT INTO dw.fact_application (application_id, person_key, program_key, intake_key,"
            " has_matching_lead, status, _run_id) VALUES ('APP-X', 999999, 1, 1, false, 'applied', %s)",
            (RUN,),
        )


def test_payment_for_unknown_application_is_rejected(conn):
    with pytest.raises(errors.ForeignKeyViolation):
        conn.execute(
            "INSERT INTO dw.fact_payment (transaction_id, application_id, person_key, program_key,"
            " intake_key, payment_date_key, payment_type, amount_orig, currency, fx_rate, amount_kes,"
            " _run_id)"
            " VALUES ('T-X', 'APP-NOPE', 1, 1, 1, 20260420, 'payment', 1, 'KES', 1, 1, %s)",
            (RUN,),
        )


def test_two_first_touch_records_for_one_person_are_rejected(conn):
    insert_lead(conn, "L-1", HASH_A, True, False)
    with pytest.raises(errors.UniqueViolation, match="one_first_touch"):
        insert_lead(conn, "L-2", HASH_A, True, True)


def test_spend_month_must_be_first_of_month(conn):
    with pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO dw.fact_campaign_spend (campaign_key, month_key, spend_orig, currency, fx_rate,"
            " spend_kes, _run_id) VALUES (-1, 20260515, 1, 'KES', 1, 1, %s)",
            (RUN,),
        )


def test_invalid_reject_reason_is_rejected(conn):
    run_id = uuid.uuid4()
    conn.execute("INSERT INTO ops.pipeline_run (run_id, as_of_date) VALUES (%s, '2026-11-20')", (run_id,))
    with pytest.raises(errors.ForeignKeyViolation):
        conn.execute(
            "INSERT INTO ops.rejects (run_id, source_file, source_row_num, reason_code, raw_record)"
            " VALUES (%s, 'payments.csv', 1, 'MADE_UP', '{}')",
            (run_id,),
        )


def test_badly_formed_person_hash_is_rejected(conn):
    with pytest.raises(errors.CheckViolation):
        conn.execute(
            "INSERT INTO dw.dim_person (person_hash, identity_basis) VALUES ('alice@example', 'email')"
        )


# --------------------------------------------------------------------------
# Roles and privacy
# --------------------------------------------------------------------------


def can_select(conn: psycopg.Connection, role: str, table: str) -> bool:
    """Try a SELECT as `role`; roll back so a refusal does not poison the transaction."""
    conn.execute(f"SET ROLE {role}")
    try:
        conn.execute(f"SELECT 1 FROM {table} LIMIT 1")
        return True
    except errors.InsufficientPrivilege:
        return False
    finally:
        conn.rollback()


@pytest.mark.parametrize(
    ("role", "table", "allowed"),
    [
        ("bi_viewer", "dw.fact_application", True),
        ("bi_viewer", "ops.pipeline_run", True),
        ("bi_viewer", "dw.fact_payment", False),  # finance data
        ("bi_viewer", "pii.person_contact", False),  # personal data
        ("bi_viewer", "ops.rejects", False),  # raw records contain personal data
        ("bi_finance", "dw.fact_payment", True),
        ("bi_finance", "dw.fact_application", True),  # inherits viewer
        ("bi_finance", "pii.person_contact", False),
        ("pii_admin", "pii.person_contact", False),  # only through pii.reidentify()
        ("pii_admin", "ops.rejects", True),
    ],
)
def test_role_access(conn, role, table, allowed):
    assert can_select(conn, role, table) is allowed


def test_reidentification_is_logged_and_restricted(conn, settings):
    person = key(conn, f"SELECT person_key FROM dw.dim_person WHERE person_hash = '{HASH_A}'")
    conn.execute(
        "INSERT INTO pii.person_contact (person_key, email, phone, full_name)"
        " VALUES (%s, 'rose.mwangi96@mailbox.example', '+254700637171', 'Rose Mwangi')",
        (person,),
    )
    conn.commit()

    conn.execute("SET ROLE pii_admin")
    row = conn.execute(
        "SELECT email FROM pii.reidentify(%s, 'Erasure request REQ-001')", (person,)
    ).fetchone()
    conn.execute("RESET ROLE")
    assert row == ("rose.mwangi96@mailbox.example",)
    logged = conn.execute("SELECT accessed_by, person_key, reason FROM ops.pii_access_log").fetchall()
    assert logged == [(settings.db.user, person, "Erasure request REQ-001")]
    conn.commit()

    conn.execute("SET ROLE bi_viewer")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("SELECT * FROM pii.reidentify(%s, 'just curious about this')", (person,))
    conn.rollback()


def test_reidentification_requires_a_real_reason(conn):
    conn.execute("SET ROLE pii_admin")
    with pytest.raises(errors.CheckViolation):
        conn.execute("SELECT * FROM pii.reidentify(1, 'x')")
    conn.rollback()
