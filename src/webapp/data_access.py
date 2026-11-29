"""All warehouse queries for the dashboard live here. No SQL anywhere else in webapp/.

Rules:
- Only the marts (and ops.pipeline_run for the header) are read: they are
  pre-aggregated to a few hundred rows, so every query takes milliseconds.
- Every query runs as the DATABASE role matching the user (`SET LOCAL ROLE`):
  viewer -> bi_viewer, finance/admin -> bi_finance. If the app's own role check
  were ever bypassed, PostgreSQL would still refuse revenue data to a viewer.
- Parameters are always bound, never formatted into the SQL.
- Results are cached per (function, filters, role, data version). The data
  version is the latest successful run, so a new pipeline run makes every
  cached result stale by itself; nothing needs clearing.

Each public function returns a pandas DataFrame (or a small dict) shaped for one
chart, and is named after it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pandas as pd
from flask_caching import Cache
from sqlalchemy import Engine, create_engine, text

cache = Cache()
_engine: Engine | None = None

DB_ROLES = {"viewer": "bi_viewer", "finance": "bi_finance", "admin": "bi_finance"}
PAID_CHANNELS = ("Facebook", "Google", "Instagram", "LinkedIn", "TikTok")


class DataAccessError(RuntimeError):
    pass


def init_engine(database_url: str) -> Engine:
    global _engine
    _engine = create_engine(database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)
    return _engine


def _query(sql: str, params: dict[str, Any] | None = None, role: str = "viewer") -> pd.DataFrame:
    if _engine is None:
        raise DataAccessError("data access not initialised: call init_engine() first")
    if role not in DB_ROLES:
        raise DataAccessError(f"unknown role {role!r}")
    with _engine.begin() as conn:  # one short transaction; SET LOCAL ends with it
        conn.execute(text(f"SET LOCAL ROLE {DB_ROLES[role]}"))  # value from the fixed mapping above
        # coerce_float=False: money stays Decimal (exact) until a chart converts it for drawing.
        return pd.read_sql(text(sql), conn, params=params or {}, coerce_float=False)


# =============================================================================
# Filters
# =============================================================================


@dataclass(frozen=True)
class Filters:
    """The shared filters. Empty tuples mean "all". Frozen, so it can be a cache key.

    The date range applies to intake START dates on the funnel and revenue views,
    and to calendar months on the marketing view (spend has no intake).
    """

    intakes: tuple[str, ...] = ()
    programs: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None

    @classmethod
    def from_store(cls, data: dict | None) -> Filters:
        data = data or {}
        return cls(
            intakes=tuple(sorted(data.get("intakes") or ())),
            programs=tuple(sorted(data.get("programs") or ())),
            start=date.fromisoformat(data["start"]) if data.get("start") else None,
            end=date.fromisoformat(data["end"]) if data.get("end") else None,
        )


@dataclass(frozen=True)
class Options:
    intakes: list[tuple[str, date]] = field(default_factory=list)  # (code, start date), by date
    programs: list[tuple[str, str]] = field(default_factory=list)  # (code, current name)
    first_month: date | None = None
    last_month: date | None = None


def get_filter_options() -> Options:
    return _cached_options(data_version())


@cache.memoize()
def _cached_options(version: str) -> Options:
    intakes = _query("SELECT DISTINCT intake_code, intake_start_date FROM mart.mart_funnel ORDER BY 2")
    programs = _query("SELECT DISTINCT program_code, program_name FROM mart.mart_funnel ORDER BY 1")
    months = _query("SELECT min(month) AS first, max(month) AS last FROM mart.mart_marketing")
    return Options(
        intakes=[(r.intake_code, r.intake_start_date) for r in intakes.itertuples()],
        programs=[(r.program_code, r.program_name) for r in programs.itertuples()],
        first_month=months["first"].iloc[0],
        last_month=months["last"].iloc[0],
    )


def _scope(f: Filters) -> dict[str, list[str]]:
    """Resolve the filters to explicit lists of intake and program codes.

    The date range becomes "intakes starting in the range", so the SQL below
    needs no optional clauses: always `= ANY(:intakes)` with a complete list.
    """
    options = get_filter_options()
    intakes = [
        code
        for code, start in options.intakes
        if (not f.intakes or code in f.intakes)
        and (f.start is None or start >= f.start)
        and (f.end is None or start <= f.end)
    ]
    programs = [code for code, _ in options.programs if not f.programs or code in f.programs]
    return {"intakes": intakes, "programs": programs}


# =============================================================================
# Header: data freshness and pipeline status
# =============================================================================


def data_version() -> str:
    """ID of the latest successful run; part of every cache key."""
    df = _query(
        "SELECT run_id::text FROM ops.pipeline_run WHERE status = 'succeeded'"
        " ORDER BY started_at DESC LIMIT 1"
    )
    return df["run_id"].iloc[0] if len(df) else "none"


def get_run_status() -> dict[str, Any]:
    """Latest run (any status) and the latest successful one, for the header banner."""
    df = _query(
        """SELECT DISTINCT ON (kind) kind, status, started_at, finished_at, as_of_date
           FROM (SELECT 'latest' AS kind, * FROM ops.pipeline_run
                 UNION ALL
                 SELECT 'success' AS kind, * FROM ops.pipeline_run WHERE status = 'succeeded') r
           ORDER BY kind, started_at DESC"""
    )
    rows = {r["kind"]: r for r in df.to_dict("records")}
    return {"latest": rows.get("latest"), "last_success": rows.get("success")}


# =============================================================================
# Admissions funnel (mart_funnel, mart_person_journey)
# =============================================================================

_FUNNEL_FILTER = (
    "intake_code = ANY(CAST(:intakes AS text[])) AND program_code = ANY(CAST(:programs AS text[]))"
)


def get_funnel_totals(f: Filters, role: str) -> dict[str, int]:
    return _cached_funnel_totals(data_version(), f, role)


@cache.memoize()
def _cached_funnel_totals(version: str, f: Filters, role: str) -> dict[str, int]:
    df = _query(
        f"""SELECT coalesce(sum(leads), 0) AS leads, coalesce(sum(applications), 0) AS applications,
                   coalesce(sum(admitted), 0) AS admitted, coalesce(sum(paid), 0) AS paid
            FROM mart.mart_funnel WHERE {_FUNNEL_FILTER}""",
        _scope(f),
        role,
    )
    return {k: int(v) for k, v in df.iloc[0].items()}


def get_funnel_by_channel(f: Filters, role: str) -> pd.DataFrame:
    return _cached_funnel_by_channel(data_version(), f, role)


@cache.memoize()
def _cached_funnel_by_channel(version: str, f: Filters, role: str) -> pd.DataFrame:
    """One row per first-touch channel with its stage counts and lead-to-paid rate."""
    return _query(
        f"""SELECT channel, channel_type,
                   sum(leads) AS leads, sum(applications) AS applications,
                   sum(admitted) AS admitted, sum(paid) AS paid,
                   round(100.0 * sum(paid) / nullif(sum(leads), 0), 1) AS lead_to_paid_pct
            FROM mart.mart_funnel WHERE {_FUNNEL_FILTER}
            GROUP BY channel, channel_type
            HAVING sum(leads) + sum(applications) > 0
            ORDER BY lead_to_paid_pct DESC NULLS LAST, channel""",
        _scope(f),
        role,
    )


def get_funnel_table(f: Filters, role: str) -> pd.DataFrame:
    return _cached_funnel_table(data_version(), f, role)


@cache.memoize()
def _cached_funnel_table(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Q1 at intake x program: counts and step conversion (computed from summed counts)."""
    return _query(
        f"""SELECT intake_code, program_name,
                   sum(leads) AS leads, sum(applications) AS applications,
                   sum(admitted) AS admitted, sum(paid) AS paid,
                   round(100.0 * sum(applications) / nullif(sum(leads), 0), 1) AS lead_to_application_pct,
                   round(100.0 * sum(admitted) / nullif(sum(applications), 0), 1)
                       AS application_to_admitted_pct,
                   round(100.0 * sum(paid) / nullif(sum(admitted), 0), 1) AS admitted_to_paid_pct
            FROM mart.mart_funnel WHERE {_FUNNEL_FILTER}
            GROUP BY intake_code, intake_start_date, program_name
            ORDER BY intake_start_date, program_name""",
        _scope(f),
        role,
    )


def get_time_to_convert(f: Filters, role: str) -> pd.DataFrame:
    return _cached_time_to_convert(data_version(), f, role)


@cache.memoize()
def _cached_time_to_convert(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Q4: median and P90 days per program. Negative durations are excluded and counted."""
    return _query(
        """SELECT j.program_code,
                   min(p.program_name) AS program_name,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_apply)
                       FILTER (WHERE days_to_apply >= 0) AS apply_median,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY days_to_apply)
                       FILTER (WHERE days_to_apply >= 0) AS apply_p90,
                   percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_pay)
                       FILTER (WHERE days_to_pay >= 0) AS pay_median,
                   percentile_cont(0.9) WITHIN GROUP (ORDER BY days_to_pay)
                       FILTER (WHERE days_to_pay >= 0) AS pay_p90,
                   count(*) FILTER (WHERE days_to_apply < 0 OR days_to_pay < 0) AS excluded_negative,
                   count(*) AS applicants
            FROM mart.mart_person_journey j
            JOIN (SELECT DISTINCT program_code, program_name FROM mart.mart_funnel) p USING (program_code)
            WHERE j.intake_code = ANY(CAST(:intakes AS text[]))
              AND j.program_code = ANY(CAST(:programs AS text[]))
            GROUP BY j.program_code
            ORDER BY program_name""",
        _scope(f),
        role,
    )


# =============================================================================
# Marketing efficiency (mart_marketing)
# =============================================================================


def _months(f: Filters) -> dict[str, date]:
    options = get_filter_options()
    return {"first": f.start or options.first_month, "last": f.end or options.last_month}


def get_marketing_by_channel(f: Filters, role: str) -> pd.DataFrame:
    return _cached_marketing_by_channel(data_version(), f, role)


@cache.memoize()
def _cached_marketing_by_channel(version: str, f: Filters, role: str) -> pd.DataFrame:
    """CPL and cost per enrolled per channel over the selected months.

    Unpaid channels have NULL spend and NULL cost ("no spend"), never 0.
    """
    return _query(
        """SELECT channel, channel_type,
                  sum(spend_kes) AS spend_kes, sum(new_leads) AS new_leads, sum(enrolled) AS enrolled,
                  round(sum(spend_kes) / nullif(sum(new_leads), 0), 2) AS cost_per_lead_kes,
                  round(sum(spend_kes) / nullif(sum(enrolled), 0), 2)  AS cost_per_enrolled_kes,
                  count(*) FILTER (WHERE campaigns_missing_spend > 0)  AS incomplete_months
           FROM mart.mart_marketing
           WHERE month BETWEEN date_trunc('month', CAST(:first AS date)) AND CAST(:last AS date)
           GROUP BY channel, channel_type
           ORDER BY channel_type, cost_per_lead_kes NULLS LAST, channel""",
        _months(f),
        role,
    )


def get_marketing_monthly(f: Filters, role: str) -> pd.DataFrame:
    return _cached_marketing_monthly(data_version(), f, role)


@cache.memoize()
def _cached_marketing_monthly(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Monthly CPL with its 3-month rolling average, paid channels only."""
    return _query(
        """SELECT channel, month, spend_kes, new_leads, cost_per_lead_kes, cost_per_lead_3m_avg_kes,
                  cost_per_enrolled_kes, cost_per_enrolled_3m_avg_kes, campaigns_missing_spend
           FROM mart.mart_marketing
           WHERE channel_type = 'paid'
             AND month BETWEEN date_trunc('month', CAST(:first AS date)) AND CAST(:last AS date)
           ORDER BY channel, month""",
        _months(f),
        role,
    )


# =============================================================================
# Revenue (finance only: mart_revenue, mart_reconciliation)
# =============================================================================


def get_revenue_by_intake(f: Filters, role: str) -> pd.DataFrame:
    return _cached_revenue_by_intake(data_version(), f, role)


@cache.memoize()
def _cached_revenue_by_intake(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Q3: collected vs expected and outstanding per intake, KES, net of refunds."""
    return _query(
        f"""SELECT intake_code, intake_start_date,
                   sum(enrolled) AS enrolled,
                   sum(payments_kes) AS payments_kes, sum(refunds_kes) AS refunds_kes,
                   sum(collected_kes) AS collected_kes, sum(expected_kes) AS expected_kes,
                   sum(outstanding_kes) AS outstanding_kes
            FROM mart.mart_revenue WHERE {_FUNNEL_FILTER}
            GROUP BY intake_code, intake_start_date
            ORDER BY intake_start_date""",
        _scope(f),
        role,
    )


def get_reconciliation(role: str) -> pd.DataFrame:
    return _cached_reconciliation(data_version(), role)


@cache.memoize()
def _cached_reconciliation(version: str, role: str) -> pd.DataFrame:
    """Where every source row went, and (payments) every shilling. Not filterable: whole run."""
    return _query(
        """SELECT source, raw_rows, loaded_rows, merged_rows, quarantined_rows, suppressed_rows,
                  fixed_rows, flagged_rows, reported_kes, duplicate_kes, unattributed_kes, raw_kes
           FROM mart.mart_reconciliation
           ORDER BY CASE source WHEN 'leads' THEN 1 WHEN 'applications' THEN 2 WHEN 'payments' THEN 3
                                WHEN 'campaigns' THEN 4 ELSE 5 END, source""",
        role=role,
    )
