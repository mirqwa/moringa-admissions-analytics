"""Load: staging -> warehouse (design section 8, decisions 7.2, 8.1 and 8.2).

Everything happens in ONE transaction: the dashboard sees either the previous
warehouse or the new one, never a half-loaded mix.

Every table follows the same pattern:
1. Resolve staging rows to warehouse keys into a temporary table (LEFT JOINs).
2. Refuse to continue if any required key did not resolve, naming examples.
   (An inner join would silently drop those rows instead.)
3. Upsert on the natural key: INSERT ... ON CONFLICT DO UPDATE ... WHERE the
   row actually changed. Unchanged rows are not touched at all, so a second
   run on the same data writes nothing (idempotent), and a delta file updates
   only the rows it contains (incremental).

Rows that disappear from a source are not deleted (the extracts do not say
whether a file is a full snapshot or a delta); people are deleted only through
the erasure process.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import psycopg

from pipeline.logging_utils import get_logger
from pipeline.runs import StepRecord, record_step, utcnow

log = get_logger("pipeline.load")


class LoadError(RuntimeError):
    """Staging data cannot be loaded (e.g. a key that resolves to no dimension row)."""


@dataclass(frozen=True)
class TableCounts:
    table: str
    staged: int
    inserted: int
    updated: int

    @property
    def unchanged(self) -> int:
        return self.staged - self.inserted - self.updated


def _yyyymmdd(column: str) -> str:
    return f"to_char({column}, 'YYYYMMDD')::integer"


def _upsert(conn: psycopg.Connection, table: str, staged: int, statement: str, params=None) -> TableCounts:
    """Run an INSERT ... ON CONFLICT ... RETURNING (xmax = 0) and count inserts vs updates.

    xmax = 0 is true for a freshly inserted row and false for an updated one; rows
    skipped by the WHERE clause (unchanged) are not returned at all.
    """
    flags = [r[0] for r in conn.execute(statement, params).fetchall()]
    inserted = sum(flags)
    return TableCounts(table, staged, inserted, len(flags) - inserted)


def _require_resolved(conn: psycopg.Connection, temp: str, checks: dict[str, str]) -> int:
    """`checks` maps a description to a condition that must never be true. Returns the row count."""
    for what, bad_condition in checks.items():
        bad = conn.execute(f"SELECT count(*) FROM {temp} WHERE {bad_condition}").fetchone()[0]
        if bad:
            raise LoadError(f"{bad} row(s) in {temp}: {what}")
    return conn.execute(f"SELECT count(*) FROM {temp}").fetchone()[0]


# =============================================================================
# Dimensions
# =============================================================================


# Every date the facts and dimensions are about to reference (dim_date must contain them).
_STAGED_DATES = """
    SELECT min(d), max(d) FROM (
        SELECT start_date AS d FROM staging.intakes
        UNION ALL SELECT valid_from FROM staging.programs
        UNION ALL SELECT created_date FROM staging.leads
        UNION ALL SELECT applied_date FROM staging.applications
        UNION ALL SELECT decision_date FROM staging.applications
        UNION ALL SELECT payment_date FROM staging.payments
        UNION ALL SELECT month FROM staging.campaign_spend
    ) x
"""


def load_calendar(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    """Add any missing days to dim_date (seeded for 2025-2027), so new dates never block a load."""
    first, last = conn.execute(_STAGED_DATES).fetchone()
    if first is None:
        return TableCounts("dim_date", 0, 0, 0)
    added = conn.execute("SELECT dw.extend_calendar(%s, %s)", (first, last)).fetchone()[0]
    return TableCounts("dim_date", (last - first).days + 1, added, 0)


def load_intakes(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    staged = conn.execute("SELECT count(*) FROM staging.intakes").fetchone()[0]
    return _upsert(
        conn,
        "dim_intake",
        staged,
        """
        INSERT INTO dw.dim_intake AS d (intake_code, start_date)
        SELECT intake_code, start_date FROM staging.intakes
        ON CONFLICT (intake_code) DO UPDATE SET start_date = EXCLUDED.start_date
        WHERE d.start_date IS DISTINCT FROM EXCLUDED.start_date
        RETURNING (xmax = 0)
        """,
    )


def load_programs(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    """Type 2 merge. Staging holds the full version history derived from program_fees.csv
    (each version's valid_to is the next version's valid_from).

    - A new fee/name from a later date -> new version inserted, previous version closed
      (its valid_to shortened). History is kept.
    - A changed value for an existing (program, valid_from) -> that version is corrected
      in place: it is a correction of the record, not a new event.
    The no-overlap constraint is checked at commit, after both steps.
    """
    conn.execute("SET CONSTRAINTS dw.dim_program_no_overlap DEFERRED")
    staged = conn.execute("SELECT count(*) FROM staging.programs").fetchone()[0]
    updated = conn.execute(
        """
        UPDATE dw.dim_program d
        SET program_name = s.program_name, fee_kes = s.fee_kes, valid_to = s.valid_to
        FROM staging.programs s
        WHERE d.program_code = s.program_code AND d.valid_from = s.valid_from
          AND (d.program_name, d.fee_kes, d.valid_to) IS DISTINCT FROM (s.program_name, s.fee_kes, s.valid_to)
        """
    ).rowcount
    inserted = conn.execute(
        """
        INSERT INTO dw.dim_program (program_code, program_name, fee_kes, valid_from, valid_to)
        SELECT s.program_code, s.program_name, s.fee_kes, s.valid_from, s.valid_to
        FROM staging.programs s
        WHERE NOT EXISTS (
            SELECT 1 FROM dw.dim_program d
            WHERE d.program_code = s.program_code AND d.valid_from = s.valid_from
        )
        """
    ).rowcount
    return TableCounts("dim_program", staged, inserted, updated)


def load_campaigns(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    staged = conn.execute("SELECT count(*) FROM staging.campaigns").fetchone()[0]
    return _upsert(
        conn,
        "dim_campaign",
        staged,
        """
        INSERT INTO dw.dim_campaign AS d (campaign_name, channel, channel_type, program_code)
        SELECT campaign_name, channel, channel_type, program_code FROM staging.campaigns
        ON CONFLICT (campaign_name) DO UPDATE
        SET channel = EXCLUDED.channel, channel_type = EXCLUDED.channel_type,
            program_code = EXCLUDED.program_code
        WHERE (d.channel, d.channel_type, d.program_code)
              IS DISTINCT FROM (EXCLUDED.channel, EXCLUDED.channel_type, EXCLUDED.program_code)
        RETURNING (xmax = 0)
        """,
    )


def load_persons(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    staged = conn.execute("SELECT count(*) FROM staging.persons").fetchone()[0]
    return _upsert(
        conn,
        "dim_person",
        staged,
        """
        INSERT INTO dw.dim_person AS d (person_hash, identity_basis, first_lead_date, latest_program_code)
        SELECT person_hash, identity_basis, first_lead_date, latest_program_code FROM staging.persons
        ON CONFLICT (person_hash) DO UPDATE
        SET identity_basis = EXCLUDED.identity_basis,
            first_lead_date = EXCLUDED.first_lead_date,
            latest_program_code = EXCLUDED.latest_program_code,
            updated_at = now()
        WHERE (d.identity_basis, d.first_lead_date, d.latest_program_code)
              IS DISTINCT FROM
              (EXCLUDED.identity_basis, EXCLUDED.first_lead_date, EXCLUDED.latest_program_code)
        RETURNING (xmax = 0)
        """,
    )


def load_contacts(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    """pii.person_contact: the only place contact details are stored."""
    staged = conn.execute("SELECT count(*) FROM staging.persons").fetchone()[0]
    return _upsert(
        conn,
        "person_contact",
        staged,
        """
        INSERT INTO pii.person_contact AS c (person_key, email, phone, full_name)
        SELECT p.person_key, s.email, s.phone, s.full_name
        FROM staging.persons s JOIN dw.dim_person p USING (person_hash)
        ON CONFLICT (person_key) DO UPDATE
        SET email = EXCLUDED.email, phone = EXCLUDED.phone, full_name = EXCLUDED.full_name,
            updated_at = now()
        WHERE (c.email, c.phone, c.full_name)
              IS DISTINCT FROM (EXCLUDED.email, EXCLUDED.phone, EXCLUDED.full_name)
        RETURNING (xmax = 0)
        """,
    )


# =============================================================================
# Facts
# =============================================================================


def load_leads(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    conn.execute(
        f"""
        CREATE TEMP TABLE resolved_leads ON COMMIT DROP AS
        SELECT s.lead_id, p.person_key, pr.program_key, c.campaign_key, i.intake_key,
               s.intake_code, {_yyyymmdd("s.created_date")} AS created_date_key,
               s.updated_at, s.is_first_touch, s.is_latest
        FROM staging.leads s
        LEFT JOIN dw.dim_person p USING (person_hash)
        -- program version valid on the day the lead was created
        LEFT JOIN dw.dim_program pr ON pr.program_code = s.program_code
             AND s.created_date >= pr.valid_from AND s.created_date < pr.valid_to
        LEFT JOIN dw.dim_campaign c ON c.campaign_name = s.campaign_name
        LEFT JOIN dw.dim_intake i ON i.intake_code = s.intake_code
        """
    )
    staged = _require_resolved(
        conn,
        "resolved_leads",
        {
            "person not found": "person_key IS NULL",
            "no program version valid on the created date": "program_key IS NULL",
            "campaign not found": "campaign_key IS NULL",
            "intake not found": "intake_code IS NOT NULL AND intake_key IS NULL",
        },
    )
    # The partial unique indexes allow one first-touch and one latest lead per person, and
    # are checked row by row. If the flag moves from one lead to another (an earlier lead
    # arrives, or a lead changes person), switch the old flags off first.
    conn.execute(
        """
        UPDATE dw.fact_lead f
        SET is_first_touch = f.is_first_touch AND r.is_first_touch AND f.person_key = r.person_key,
            is_latest = f.is_latest AND r.is_latest AND f.person_key = r.person_key,
            _run_id = %s, _updated_at = now()
        FROM resolved_leads r
        WHERE f.lead_id = r.lead_id
          AND ((f.is_first_touch AND (NOT r.is_first_touch OR f.person_key <> r.person_key))
            OR (f.is_latest AND (NOT r.is_latest OR f.person_key <> r.person_key)))
        """,
        (run_id,),
    )
    return _upsert(
        conn,
        "fact_lead",
        staged,
        """
        INSERT INTO dw.fact_lead AS f (lead_id, person_key, program_key, campaign_key, intake_key,
                                       created_date_key, updated_at, is_first_touch, is_latest, _run_id)
        SELECT lead_id, person_key, program_key, campaign_key, intake_key,
               created_date_key, updated_at, is_first_touch, is_latest, %s
        FROM resolved_leads
        ON CONFLICT (lead_id) DO UPDATE
        SET person_key = EXCLUDED.person_key, program_key = EXCLUDED.program_key,
            campaign_key = EXCLUDED.campaign_key, intake_key = EXCLUDED.intake_key,
            created_date_key = EXCLUDED.created_date_key, updated_at = EXCLUDED.updated_at,
            is_first_touch = EXCLUDED.is_first_touch, is_latest = EXCLUDED.is_latest,
            _run_id = EXCLUDED._run_id, _updated_at = now()
        WHERE (f.person_key, f.program_key, f.campaign_key, f.intake_key, f.created_date_key,
               f.updated_at, f.is_first_touch, f.is_latest)
          IS DISTINCT FROM
              (EXCLUDED.person_key, EXCLUDED.program_key, EXCLUDED.campaign_key, EXCLUDED.intake_key,
               EXCLUDED.created_date_key, EXCLUDED.updated_at, EXCLUDED.is_first_touch, EXCLUDED.is_latest)
        RETURNING (xmax = 0)
        """,
        (run_id,),
    )


def load_applications(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    conn.execute(
        f"""
        CREATE TEMP TABLE resolved_applications ON COMMIT DROP AS
        SELECT s.application_id, p.person_key, pr.program_key, i.intake_key, s.lead_id,
               s.has_matching_lead, s.status,
               {_yyyymmdd("s.applied_date")} AS applied_date_key,
               {_yyyymmdd("s.decision_date")} AS decision_date_key
        FROM staging.applications s
        LEFT JOIN dw.dim_person p USING (person_hash)
        LEFT JOIN dw.dim_intake i ON i.intake_code = s.intake_code
        -- program version valid on the intake START date: the 2026-03 intake pays the post-rename fee
        LEFT JOIN dw.dim_program pr ON pr.program_code = s.program_code
             AND i.start_date >= pr.valid_from AND i.start_date < pr.valid_to
        """
    )
    staged = _require_resolved(
        conn,
        "resolved_applications",
        {
            "person not found": "person_key IS NULL",
            "intake not found": "intake_key IS NULL",
            "no program version valid on the intake start date": "program_key IS NULL",
        },
    )
    return _upsert(
        conn,
        "fact_application",
        staged,
        """
        INSERT INTO dw.fact_application AS f (application_id, person_key, program_key, intake_key, lead_id,
                                              has_matching_lead, status, applied_date_key, decision_date_key,
                                              _run_id)
        SELECT application_id, person_key, program_key, intake_key, lead_id,
               has_matching_lead, status, applied_date_key, decision_date_key, %s
        FROM resolved_applications
        ON CONFLICT (application_id) DO UPDATE
        SET person_key = EXCLUDED.person_key, program_key = EXCLUDED.program_key,
            intake_key = EXCLUDED.intake_key, lead_id = EXCLUDED.lead_id,
            has_matching_lead = EXCLUDED.has_matching_lead, status = EXCLUDED.status,
            applied_date_key = EXCLUDED.applied_date_key, decision_date_key = EXCLUDED.decision_date_key,
            -- the old status, kept only when this update changes it (sanity.status_regression)
            previous_status = CASE WHEN f.status <> EXCLUDED.status THEN f.status END,
            _run_id = EXCLUDED._run_id, _updated_at = now()
        WHERE (f.person_key, f.program_key, f.intake_key, f.lead_id, f.has_matching_lead, f.status,
               f.applied_date_key, f.decision_date_key)
          IS DISTINCT FROM
              (EXCLUDED.person_key, EXCLUDED.program_key, EXCLUDED.intake_key, EXCLUDED.lead_id,
               EXCLUDED.has_matching_lead, EXCLUDED.status, EXCLUDED.applied_date_key,
               EXCLUDED.decision_date_key)
        RETURNING (xmax = 0)
        """,
        (run_id,),
    )


def load_payments(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    conn.execute(
        f"""
        CREATE TEMP TABLE resolved_payments ON COMMIT DROP AS
        SELECT s.transaction_id, s.application_id, a.person_key, a.program_key, a.intake_key,
               {_yyyymmdd("s.payment_date")} AS payment_date_key,
               s.payment_type, s.amount_orig, s.currency, s.fx_rate, s.amount_kes
        FROM staging.payments s
        -- person, program version and intake come from the application the payment is for
        LEFT JOIN dw.fact_application a USING (application_id)
        """
    )
    staged = _require_resolved(
        conn, "resolved_payments", {"application not in warehouse": "person_key IS NULL"}
    )
    return _upsert(
        conn,
        "fact_payment",
        staged,
        """
        INSERT INTO dw.fact_payment AS f (transaction_id, application_id, person_key, program_key, intake_key,
                                          payment_date_key, payment_type, amount_orig, currency, fx_rate,
                                          amount_kes, _run_id)
        SELECT transaction_id, application_id, person_key, program_key, intake_key, payment_date_key,
               payment_type, amount_orig, currency, fx_rate, amount_kes, %s
        FROM resolved_payments
        ON CONFLICT (transaction_id) DO UPDATE
        SET application_id = EXCLUDED.application_id, person_key = EXCLUDED.person_key,
            program_key = EXCLUDED.program_key, intake_key = EXCLUDED.intake_key,
            payment_date_key = EXCLUDED.payment_date_key, payment_type = EXCLUDED.payment_type,
            amount_orig = EXCLUDED.amount_orig, currency = EXCLUDED.currency, fx_rate = EXCLUDED.fx_rate,
            amount_kes = EXCLUDED.amount_kes, _run_id = EXCLUDED._run_id, _updated_at = now()
        WHERE (f.application_id, f.person_key, f.program_key, f.intake_key, f.payment_date_key,
               f.payment_type, f.amount_orig, f.currency, f.fx_rate, f.amount_kes)
          IS DISTINCT FROM
              (EXCLUDED.application_id, EXCLUDED.person_key, EXCLUDED.program_key, EXCLUDED.intake_key,
               EXCLUDED.payment_date_key, EXCLUDED.payment_type, EXCLUDED.amount_orig, EXCLUDED.currency,
               EXCLUDED.fx_rate, EXCLUDED.amount_kes)
        RETURNING (xmax = 0)
        """,
        (run_id,),
    )


def load_spend(conn: psycopg.Connection, run_id: uuid.UUID) -> TableCounts:
    conn.execute(
        f"""
        CREATE TEMP TABLE resolved_spend ON COMMIT DROP AS
        SELECT c.campaign_key, s.campaign_name, {_yyyymmdd("s.month")} AS month_key,
               s.spend_orig, s.currency, s.fx_rate, s.spend_kes
        FROM staging.campaign_spend s
        LEFT JOIN dw.dim_campaign c USING (campaign_name)
        """
    )
    staged = _require_resolved(conn, "resolved_spend", {"campaign not found": "campaign_key IS NULL"})
    return _upsert(
        conn,
        "fact_campaign_spend",
        staged,
        """
        INSERT INTO dw.fact_campaign_spend AS f (campaign_key, month_key, spend_orig, currency, fx_rate,
                                                 spend_kes, _run_id)
        SELECT campaign_key, month_key, spend_orig, currency, fx_rate, spend_kes, %s FROM resolved_spend
        ON CONFLICT (campaign_key, month_key) DO UPDATE
        SET spend_orig = EXCLUDED.spend_orig, currency = EXCLUDED.currency, fx_rate = EXCLUDED.fx_rate,
            spend_kes = EXCLUDED.spend_kes, _run_id = EXCLUDED._run_id, _updated_at = now()
        WHERE (f.spend_orig, f.currency, f.fx_rate, f.spend_kes)
              IS DISTINCT FROM (EXCLUDED.spend_orig, EXCLUDED.currency, EXCLUDED.fx_rate, EXCLUDED.spend_kes)
        RETURNING (xmax = 0)
        """,
        (run_id,),
    )


# =============================================================================
# Orchestration
# =============================================================================

LoadStep = Callable[[psycopg.Connection, uuid.UUID], TableCounts]

# The calendar first, then dimensions before the facts that reference them;
# applications before payments.
LOAD_STEPS: Sequence[LoadStep] = (
    load_calendar,
    load_intakes,
    load_programs,
    load_campaigns,
    load_persons,
    load_contacts,
    load_leads,
    load_applications,
    load_payments,
    load_spend,
)


def load_warehouse(
    conn: psycopg.Connection,
    run_id: uuid.UUID,
    steps: Sequence[LoadStep] = LOAD_STEPS,
    before_commit: Callable[[psycopg.Connection], None] | None = None,
) -> list[TableCounts]:
    """Load every table in one transaction. Any error rolls back everything.

    `before_commit` runs inside the transaction after the last table is written:
    the data-quality checks use it, so a critical failure (an exception) rolls
    the load back and the previous warehouse stays in place.
    """
    started, t0 = utcnow(), time.perf_counter()
    with conn.transaction():
        results = [step(conn, run_id) for step in steps]
        if before_commit is not None:
            before_commit(conn)

    for r in results:
        record_step(
            conn,
            run_id,
            StepRecord(
                f"load.{r.table}",
                "succeeded",
                started,
                rows_in=r.staged,
                rows_out=r.inserted + r.updated,
                rows_rejected=0,
                details={"inserted": r.inserted, "updated": r.updated, "unchanged": r.unchanged},
            ),
        )
        log.info(
            "loaded",
            step=f"load.{r.table}",
            rows_in=r.staged,
            inserted=r.inserted,
            updated=r.updated,
            unchanged=r.unchanged,
        )
    log.info("warehouse_loaded", duration_ms=round((time.perf_counter() - t0) * 1000))
    return results
