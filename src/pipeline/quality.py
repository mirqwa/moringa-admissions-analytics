"""Data-quality checks (design section 9), recorded in ops.dq_result.

Each check is one SQL query returning one number, the *observed* value
(usually a count of offending rows), compared with up to two thresholds:

    observed <= warn_above              -> passed
    warn_above < observed <= fail_above -> warning: recorded, the run still succeeds
    observed > fail_above               -> critical: the run fails

A check with only `fail_above` is critical as soon as it fails; one with only
`warn_above` can never fail the run. A query returning NULL means "does not
apply to this run" (e.g. reject rates when the run did not transform) and is
not recorded.

The checks run INSIDE the load transaction, just before it commits (see
`load_warehouse(before_commit=...)`), so they see the new data, and a critical
failure rolls the whole load back: the dashboard keeps the previous, good
warehouse.

Not checked here because the database already guarantees them: not-null and
unique keys (primary keys, unique indexes), foreign keys, and accepted values
inside dw (CHECK constraints). Staging is validated by pandera
(pipeline/schemas.py). These checks cover what constraints cannot express.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

# The sources whose rows are transformed, with the file name used in ops.rejects.
SOURCES = ("intakes", "program_fees", "leads", "applications", "payments", "campaigns")

# Reasons meaning "a value outside the accepted list": a new status, program,
# channel, campaign or currency. Each is a change upstream that needs a decision
# (usually one new line in a config/*.csv alias file), so it fails the run
# instead of quietly dropping the rows from the funnel every week.
UNACCEPTED_VALUE_REASONS = (
    "INVALID_STATUS",
    "UNMAPPED_PROGRAM",
    "UNMAPPED_CHANNEL",
    "UNMAPPED_CAMPAIGN",
    "BAD_CURRENCY",
)

# USD payments are converted at each payment day's rate and rounded to the cent,
# so a fully paid student can end up to ~2 KES above the fee (largest seen: 1.68).
OVERPAYMENT_TOLERANCE_KES = 10


class DataQualityError(RuntimeError):
    """At least one critical check failed. Carries all results for recording."""

    def __init__(self, results: Sequence[CheckResult]):
        self.results = list(results)
        failed = [r for r in self.results if r.severity == "critical" and not r.passed]
        super().__init__("critical data-quality check(s) failed: " + "; ".join(r.summary() for r in failed))


@dataclass(frozen=True)
class Check:
    name: str
    expectation: str  # human-readable, stored in ops.dq_result.expected
    sql: str  # returns one number; parameters: %(run_id)s, %(as_of)s
    warn_above: Decimal | None = None
    fail_above: Decimal | None = None


@dataclass(frozen=True)
class CheckResult:
    name: str
    severity: str  # 'critical' or 'warning'
    passed: bool
    observed: Decimal
    expected: str
    details: dict[str, Any] = field(default_factory=dict)

    def summary(self) -> str:
        return f"{self.name}: observed {self.observed}, expected {self.expected}"


def evaluate(check: Check, observed: Decimal) -> CheckResult:
    """Apply the thresholds. Pure, so the severity rules are unit-tested without a database."""
    if check.fail_above is not None and observed > check.fail_above:
        severity, passed = "critical", False
    elif check.warn_above is not None and observed > check.warn_above:
        severity, passed = "warning", False
    else:
        severity, passed = ("critical" if check.fail_above is not None else "warning"), True
    return CheckResult(check.name, severity, passed, observed, check.expectation)


# =============================================================================
# The checks
# =============================================================================

ZERO = Decimal(0)

# Transform counts of this run, from the step log (NULL when the run did not transform).
_TRANSFORM_COUNTS = """
    SELECT (details->>'raw')::numeric AS raw, (details->>'staged')::numeric AS staged,
           (details->>'merged')::numeric AS merged, (details->>'quarantined')::numeric AS quarantined,
           (details->>'suppressed')::numeric AS suppressed
    FROM ops.step_log WHERE run_id = %(run_id)s AND step = {step}
"""


def _reject_rate(source: str) -> Check:
    return Check(
        name=f"reject_rate.{source}",
        expectation="share of rows quarantined <= 0.05 (warning), <= 0.20 (critical)",
        sql="SELECT round(quarantined / nullif(raw, 0), 4) FROM ("
        + _TRANSFORM_COUNTS.format(step=f"'transform.{source}'")
        + ") t",
        warn_above=Decimal("0.05"),
        # Much higher than normal usually means the file format changed upstream:
        # publishing a dashboard without a fifth of a file would mislead.
        fail_above=Decimal("0.20"),
    )


def _freshness(name: str, table: str, date_key: str) -> Check:
    return Check(
        name=f"freshness.{name}",
        expectation="newest date <= 7 days before as_of (warning), <= 14 days (critical)",
        sql=f"""SELECT %(as_of)s::date - max(d.full_date)
                FROM dw.{table} f JOIN dw.dim_date d ON d.date_key = f.{date_key}""",
        warn_above=Decimal(7),
        fail_above=Decimal(14),
    )


def _rejects_this_run(reason_codes: str) -> str:
    """Rows quarantined for these reasons in this run; NULL (not applicable) if the run did not transform."""
    return (
        "SELECT CASE WHEN EXISTS (SELECT 1 FROM ops.step_log WHERE run_id = %(run_id)s"
        " AND step LIKE 'transform.%%') THEN (SELECT count(*) FROM ops.rejects WHERE run_id = %(run_id)s"
        f" AND reason_code = ANY({reason_codes})) END"
    )


# Order of an application's life: a status may only move to the same or a later stage.
_STATUS_STAGE = """CASE {col} WHEN 'applied' THEN 0 WHEN 'admitted' THEN 1 WHEN 'enrolled' THEN 2
                   WHEN 'rejected' THEN 3 WHEN 'withdrawn' THEN 3 END"""


# Staging rows that did not arrive in the warehouse with the same values.
_LOAD_RECONCILIATION = """
SELECT
    (SELECT count(*) FROM staging.persons s
       LEFT JOIN dw.dim_person d USING (person_hash) WHERE d.person_key IS NULL)
  + (SELECT count(*) FROM staging.leads s
       LEFT JOIN dw.fact_lead d USING (lead_id) WHERE d.lead_id IS NULL)
  + (SELECT count(*) FROM staging.applications s
       LEFT JOIN dw.fact_application d USING (application_id)
       WHERE d.application_id IS NULL OR d.status <> s.status)
  + (SELECT count(*) FROM staging.payments s
       LEFT JOIN dw.fact_payment d USING (transaction_id)
       WHERE d.transaction_id IS NULL OR d.amount_kes <> s.amount_kes)
  + (SELECT count(*) FROM staging.campaign_spend s
       LEFT JOIN dw.dim_campaign c USING (campaign_name)
       LEFT JOIN dw.fact_campaign_spend d
              ON d.campaign_key = c.campaign_key AND d.month_key = to_char(s.month, 'YYYYMMDD')::integer
       WHERE d.campaign_key IS NULL OR d.spend_kes <> s.spend_kes)
"""

# People per journey: first lead, first application, first payment.
_JOURNEYS = """
WITH fl AS (SELECT f.person_key, min(d.full_date) AS lead_date FROM dw.fact_lead f
            JOIN dw.dim_date d ON d.date_key = f.created_date_key GROUP BY 1),
     fa AS (SELECT a.person_key, min(d.full_date) AS applied_date FROM dw.fact_application a
            JOIN dw.dim_date d ON d.date_key = a.applied_date_key GROUP BY 1),
     fp AS (SELECT p.person_key, min(d.full_date) AS paid_date FROM dw.fact_payment p
            JOIN dw.dim_date d ON d.date_key = p.payment_date_key WHERE p.payment_type = 'payment' GROUP BY 1)
SELECT count(*) FROM fa LEFT JOIN fl USING (person_key) LEFT JOIN fp USING (person_key)
WHERE fa.applied_date < fl.lead_date OR fp.paid_date < fa.applied_date
"""

CHECKS: tuple[Check, ...] = (
    # ---- Row-count reconciliation (critical) --------------------------------
    Check(
        name="reconciliation.transform",
        expectation="0 source rows unaccounted for (raw = staged + merged + quarantined + suppressed)",
        sql="SELECT sum(raw - staged - merged - quarantined - suppressed) FROM ("
        + _TRANSFORM_COUNTS.format(step="ANY(ARRAY[" + ", ".join(f"'transform.{s}'" for s in SOURCES) + "])")
        + ") t",
        fail_above=ZERO,
    ),
    Check(
        name="reconciliation.load",
        expectation="0 staging rows missing from the warehouse or loaded with different values",
        sql=_LOAD_RECONCILIATION,
        fail_above=ZERO,
    ),
    # ---- Referential integrity not expressible as foreign keys (critical) ----
    Check(
        name="integrity.application_lead_flag",
        expectation="0 applications whose has_matching_lead disagrees with fact_lead",
        sql="""SELECT count(*) FROM dw.fact_application a
               WHERE a.has_matching_lead
                     <> EXISTS (SELECT 1 FROM dw.fact_lead l WHERE l.lead_id = a.lead_id)""",
        fail_above=ZERO,
    ),
    Check(
        name="integrity.payment_matches_application",
        expectation="0 payments whose person, program or intake differ from their application's",
        sql="""SELECT count(*) FROM dw.fact_payment p JOIN dw.fact_application a USING (application_id)
               WHERE (p.person_key, p.program_key, p.intake_key)
                     IS DISTINCT FROM (a.person_key, a.program_key, a.intake_key)""",
        fail_above=ZERO,
    ),
    Check(
        # Finance's export contradicts itself (same transaction ID, different amount, date or
        # type). Every copy is held back, so publishing would understate revenue by an unknown sum.
        name="integrity.conflicting_transactions",
        expectation="0 payment rows held back: copies of their transaction ID differ (CONFLICTING_TXN)",
        sql=_rejects_this_run("ARRAY['CONFLICTING_TXN']"),
        fail_above=ZERO,
    ),
    Check(
        # Applications for an intake missing from intakes.csv: usually a new intake not yet added.
        # Publishing would leave the whole intake out, so fix the reference table first.
        name="integrity.unknown_intake",
        expectation="0 applications for an intake missing from intakes.csv (UNKNOWN_INTAKE)",
        sql=_rejects_this_run("ARRAY['UNKNOWN_INTAKE']"),
        fail_above=ZERO,
    ),
    # ---- Accepted values (critical) -----------------------------------------
    Check(
        name="accepted_values",
        expectation="0 rows with a status, program, channel, campaign or currency outside the accepted list",
        sql=_rejects_this_run("%(unaccepted)s"),
        fail_above=ZERO,
    ),
    # ---- Reject rates (warning; critical when extreme) ----------------------
    *(_reject_rate(s) for s in SOURCES),
    # ---- Freshness (warning after 7 days, critical after 14) ----------------
    _freshness("leads", "fact_lead", "created_date_key"),
    _freshness("payments", "fact_payment", "payment_date_key"),
    # ---- Business sanity (warning) ------------------------------------------
    Check(
        name="sanity.enrolled_without_payment",
        expectation="0 enrolled applications with no payment",
        sql="""SELECT count(*) FROM dw.fact_application a WHERE a.status = 'enrolled'
               AND NOT EXISTS (SELECT 1 FROM dw.fact_payment p WHERE p.application_id = a.application_id)""",
        warn_above=ZERO,
    ),
    Check(
        name="sanity.overpaid_enrolled",
        expectation=f"0 enrolled applications paid over the fee (+{OVERPAYMENT_TOLERANCE_KES} KES rounding)",
        sql=f"""SELECT count(*) FROM (
                    SELECT a.application_id FROM dw.fact_application a
                    JOIN dw.dim_program pr USING (program_key)
                    JOIN dw.fact_payment p USING (application_id)
                    WHERE a.status = 'enrolled'
                    GROUP BY a.application_id, pr.fee_kes
                    HAVING sum(p.amount_kes) > pr.fee_kes + {OVERPAYMENT_TOLERANCE_KES}) x""",
        warn_above=ZERO,
    ),
    Check(
        name="sanity.negative_durations",
        expectation="0 people who applied before their first lead, or paid before applying",
        sql=_JOURNEYS,
        warn_above=ZERO,
    ),
    Check(
        # More refunded than paid: the collected amount of the application would be negative.
        name="sanity.refund_exceeds_payments",
        expectation="0 applications whose refunds exceed their payments",
        sql="""SELECT count(*) FROM (SELECT application_id FROM dw.fact_payment
                                    GROUP BY 1 HAVING sum(amount_kes) < 0) x""",
        warn_above=ZERO,
    ),
    Check(
        # A status going back a stage between deliveries (e.g. enrolled -> applied) is almost
        # always a source-system error. The load keeps the old status in previous_status.
        name="sanity.status_regression",
        expectation="0 applications whose status moved back a stage in this run (e.g. enrolled -> applied)",
        sql=f"""SELECT count(*) FROM dw.fact_application
                WHERE _run_id = %(run_id)s AND previous_status IS NOT NULL
                  AND {_STATUS_STAGE.format(col="status")} < {_STATUS_STAGE.format(col="previous_status")}""",
        warn_above=ZERO,
    ),
    Check(
        # Missing months are left missing, not zero (assumption C-1), so they show here.
        name="sanity.missing_campaign_months",
        expectation="every paid campaign has spend in every month of the reporting window",
        sql="""WITH w AS (SELECT min(month_key) AS lo, max(month_key) AS hi FROM dw.fact_campaign_spend),
                    grid AS (SELECT c.campaign_key, d.date_key AS month_key
                             FROM dw.dim_campaign c CROSS JOIN w
                             JOIN dw.dim_date d ON d.date_key BETWEEN w.lo AND w.hi
                                                   AND d.full_date = d.month_start
                             WHERE c.channel_type = 'paid')
               SELECT count(*) FROM grid g
               WHERE NOT EXISTS (SELECT 1 FROM dw.fact_campaign_spend s
                                 WHERE s.campaign_key = g.campaign_key AND s.month_key = g.month_key)""",
        warn_above=ZERO,
    ),
)


def run_checks(
    conn: psycopg.Connection, run_id: uuid.UUID, as_of: date, checks: Sequence[Check] = CHECKS
) -> list[CheckResult]:
    """Run every check and return the results. Raises nothing: the caller decides."""
    params = {"run_id": run_id, "as_of": as_of, "unaccepted": list(UNACCEPTED_VALUE_REASONS)}
    results = []
    for check in checks:
        row = conn.execute(check.sql, params).fetchone()
        if row is None or row[0] is None:
            continue  # not applicable to this run (no row, or NULL)
        observed = row[0]
        results.append(evaluate(check, Decimal(observed)))
    return results


def raise_on_critical(results: Sequence[CheckResult]) -> None:
    if any(r.severity == "critical" and not r.passed for r in results):
        raise DataQualityError(results)


def record_results(conn: psycopg.Connection, run_id: uuid.UUID, results: Sequence[CheckResult]) -> None:
    with conn.transaction(), conn.cursor() as cur:
        cur.executemany(
            """INSERT INTO ops.dq_result (run_id, check_name, severity, passed, observed, expected, details)
               VALUES (%s, %s, %s, %s, %s, %s, %s)""",
            [
                (run_id, r.name, r.severity, r.passed, r.observed, r.expected, Jsonb(r.details))
                for r in results
            ],
        )
