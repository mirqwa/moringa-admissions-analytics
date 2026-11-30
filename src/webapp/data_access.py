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
from datetime import date, timedelta
from typing import Any

import pandas as pd
from flask_caching import Cache
from sqlalchemy import Engine, create_engine, text

cache = Cache()
_engine: Engine | None = None

DB_ROLES = {"viewer": "bi_viewer", "finance": "bi_finance", "admin": "bi_finance"}

# How long recent data keeps changing. 90% of enrolled students pay within 58 days of their
# first contact (measured on the data, Nov 2026), so:
# - a first-contact month counts for cost per enrolled student once 60 days have passed since
#   it ended (before that, its students are still enrolling and the cost looks too high);
# - an intake is "still filling" until 60 days after it starts (its conversion rates still move).
MATURITY_DAYS = 60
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
    Channel (first-touch) applies to the funnel and marketing views; revenue is not
    attributed to channels.
    """

    intakes: tuple[str, ...] = ()
    programs: tuple[str, ...] = ()
    start: date | None = None
    end: date | None = None
    channels: tuple[str, ...] = ()

    @classmethod
    def from_store(cls, data: dict | None) -> Filters:
        data = data or {}
        return cls(
            intakes=tuple(sorted(data.get("intakes") or ())),
            programs=tuple(sorted(data.get("programs") or ())),
            channels=tuple(sorted(data.get("channels") or ())),
            start=date.fromisoformat(data["start"]) if data.get("start") else None,
            end=date.fromisoformat(data["end"]) if data.get("end") else None,
        )


@dataclass(frozen=True)
class Options:
    intakes: list[tuple[str, date]] = field(default_factory=list)  # (code, start date), by date
    programs: list[tuple[str, str]] = field(default_factory=list)  # (code, current name)
    channels: list[tuple[str, str]] = field(default_factory=list)  # (channel, channel type)
    first_month: date | None = None
    last_month: date | None = None


def get_filter_options() -> Options:
    return _cached_options(data_version())


@cache.memoize()
def _cached_options(version: str) -> Options:
    intakes = _query("SELECT DISTINCT intake_code, intake_start_date FROM mart.mart_funnel ORDER BY 2")
    programs = _query("SELECT DISTINCT program_code, program_name FROM mart.mart_funnel ORDER BY 1")
    months = _query("SELECT min(month) AS first, max(month) AS last FROM mart.mart_marketing")
    channels = _query(
        """SELECT channel, channel_type FROM (SELECT DISTINCT channel, channel_type FROM mart.mart_funnel) c
           ORDER BY CASE channel_type WHEN 'paid' THEN 1 WHEN 'unpaid' THEN 2 ELSE 3 END, channel"""
    )
    return Options(
        intakes=[(r.intake_code, r.intake_start_date) for r in intakes.itertuples()],
        programs=[(r.program_code, r.program_name) for r in programs.itertuples()],
        channels=[(r.channel, r.channel_type) for r in channels.itertuples()],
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
    channels = [c for c, _ in options.channels if not f.channels or c in f.channels]
    return {"intakes": intakes, "programs": programs, "channels": channels}


def data_as_of() -> date | None:
    """The as-of date of the data on screen (latest successful run)."""
    return _cached_as_of(data_version())


@cache.memoize()
def _cached_as_of(version: str) -> date | None:
    df = _query(
        "SELECT as_of_date FROM ops.pipeline_run WHERE status = 'succeeded' ORDER BY started_at DESC LIMIT 1"
    )
    return df["as_of_date"].iloc[0] if len(df) else None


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

# Revenue (mart_revenue) has no channel; the funnel marts do.
_REVENUE_FILTER = (
    "intake_code = ANY(CAST(:intakes AS text[])) AND program_code = ANY(CAST(:programs AS text[]))"
)
_FUNNEL_FILTER = _REVENUE_FILTER + " AND channel = ANY(CAST(:channels AS text[]))"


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
    """Q1 by first-touch channel: stage counts, the rate of each step, and lead to paid overall."""
    return _query(
        f"""SELECT channel, channel_type,
                   sum(leads) AS leads, sum(applications) AS applications,
                   sum(admitted) AS admitted, sum(paid) AS paid,
                   round(100.0 * sum(applications) / nullif(sum(leads), 0), 1) AS lead_to_application_pct,
                   round(100.0 * sum(admitted) / nullif(sum(applications), 0), 1)
                       AS application_to_admitted_pct,
                   round(100.0 * sum(paid) / nullif(sum(admitted), 0), 1) AS admitted_to_paid_pct,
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


def get_conversion_by_intake(f: Filters, role: str) -> pd.DataFrame:
    return _cached_conversion_by_intake(data_version(), f, role)


@cache.memoize()
def _cached_conversion_by_intake(version: str, f: Filters, role: str) -> pd.DataFrame:
    """The three step rates per intake, in date order. `still_filling`: the intake started less than
    MATURITY_DAYS before the data's as-of date (or has not started), so its rates are still moving."""
    return _query(
        f"""SELECT intake_code, intake_start_date,
                   sum(leads) AS leads, sum(applications) AS applications,
                   sum(admitted) AS admitted, sum(paid) AS paid,
                   round(100.0 * sum(applications) / nullif(sum(leads), 0), 1) AS lead_to_application_pct,
                   round(100.0 * sum(admitted) / nullif(sum(applications), 0), 1)
                       AS application_to_admitted_pct,
                   round(100.0 * sum(paid) / nullif(sum(admitted), 0), 1) AS admitted_to_paid_pct,
                   intake_start_date + :maturity > CAST(:as_of AS date) AS still_filling
            FROM mart.mart_funnel WHERE {_FUNNEL_FILTER} AND intake_code IS NOT NULL
            GROUP BY intake_code, intake_start_date
            ORDER BY intake_start_date""",
        {**_scope(f), "as_of": data_as_of(), "maturity": MATURITY_DAYS},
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
              AND j.channel = ANY(CAST(:channels AS text[]))
            GROUP BY j.program_code
            ORDER BY program_name""",
        _scope(f),
        role,
    )


def get_days_to_payment(f: Filters, role: str) -> pd.DataFrame:
    return _cached_days_to_payment(data_version(), f, role)


@cache.memoize()
def _cached_days_to_payment(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Q4 end to end: people per week of days from first lead to first payment, with the median
    and 90th percentile (same on every row). People without a lead or a payment are not counted;
    a payment dated before the lead (a date out of order) is excluded and counted."""
    return _query(
        """WITH journey AS (
               SELECT first_payment_date - first_lead_date AS days
               FROM mart.mart_person_journey
               WHERE intake_code = ANY(CAST(:intakes AS text[]))
                 AND program_code = ANY(CAST(:programs AS text[]))
                 AND channel = ANY(CAST(:channels AS text[]))
                 AND first_lead_date IS NOT NULL AND first_payment_date IS NOT NULL
           ),
           valid AS (SELECT days FROM journey WHERE days >= 0)
           SELECT (days / 7) * 7 AS from_day, count(*) AS people,
                  (SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY days) FROM valid) AS median_days,
                  (SELECT percentile_cont(0.9) WITHIN GROUP (ORDER BY days) FROM valid) AS p90_days,
                  (SELECT count(*) FROM journey WHERE days < 0) AS excluded_negative
           FROM valid
           GROUP BY 1
           ORDER BY 1""",
        _scope(f),
        role,
    )


# =============================================================================
# Marketing efficiency (mart_marketing)
# =============================================================================


def _months(f: Filters) -> dict[str, Any]:
    options = get_filter_options()
    return {
        "first": f.start or options.first_month,
        "last": f.end or options.last_month,
        "channels": _scope(f)["channels"],
    }


def enrolment_matured_through(as_of: date | None) -> date | None:
    """The last first-contact month that counts for cost per enrolled student: it ended at least
    MATURITY_DAYS before the as-of date (later months' students are still enrolling)."""
    if as_of is None:
        return None
    cutoff = as_of - timedelta(days=MATURITY_DAYS)  # a counted month must have ended by this day
    month_after = (cutoff + timedelta(days=1)).replace(day=1)  # first month NOT fully ended by then
    return (month_after - timedelta(days=1)).replace(day=1)


def get_marketing_by_channel(f: Filters, role: str) -> pd.DataFrame:
    return _cached_marketing_by_channel(data_version(), f, role)


@cache.memoize()
def _cached_marketing_by_channel(version: str, f: Filters, role: str) -> pd.DataFrame:
    """CPL and cost per enrolled per channel over the selected months.

    Unpaid channels have NULL spend and NULL cost ("no spend"), never 0.
    Cost per enrolled uses matured months only (see MATURITY_DAYS): spend and enrolled
    students of first-contact months up to `matured_through`.
    """
    params = {**_months(f), "matured_through": enrolment_matured_through(data_as_of())}
    return _query(
        """SELECT channel, channel_type,
                  sum(spend_kes) AS spend_kes, sum(new_leads) AS new_leads, sum(enrolled) AS enrolled,
                  round(sum(spend_kes) / nullif(sum(new_leads), 0), 2) AS cost_per_lead_kes,
                  sum(spend_kes) FILTER (WHERE month <= CAST(:matured_through AS date)) AS matured_spend_kes,
                  sum(enrolled) FILTER (WHERE month <= CAST(:matured_through AS date)) AS matured_enrolled,
                  round(sum(spend_kes) FILTER (WHERE month <= CAST(:matured_through AS date))
                        / nullif(sum(enrolled) FILTER (WHERE month <= CAST(:matured_through AS date)), 0), 2)
                      AS cost_per_enrolled_kes,
                  count(*) FILTER (WHERE campaigns_missing_spend > 0)  AS incomplete_months
           FROM mart.mart_marketing
           WHERE month BETWEEN date_trunc('month', CAST(:first AS date)) AND CAST(:last AS date)
             AND channel = ANY(CAST(:channels AS text[]))
           GROUP BY channel, channel_type
           ORDER BY channel_type, cost_per_lead_kes NULLS LAST, channel""",
        params,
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
             AND channel = ANY(CAST(:channels AS text[]))
           ORDER BY channel, month""",
        _months(f),
        role,
    )


# =============================================================================
# Revenue (finance only: mart_revenue, mart_cash_monthly, mart_reconciliation)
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
            FROM mart.mart_revenue WHERE {_REVENUE_FILTER}
            GROUP BY intake_code, intake_start_date
            ORDER BY intake_start_date""",
        _scope(f),
        role,
    )


def get_cash_by_month(f: Filters, role: str) -> pd.DataFrame:
    return _cached_cash_by_month(data_version(), f, role)


@cache.memoize()
def _cached_cash_by_month(version: str, f: Filters, role: str) -> pd.DataFrame:
    """Payments and refunds (negative) by the month they happened, for the selected intakes and
    programs, KES. The net over all months equals collected revenue."""
    return _query(
        f"""SELECT month, sum(payments_kes) AS payments_kes, sum(refunds_kes) AS refunds_kes,
                   sum(net_kes) AS net_kes, sum(payments) AS payments, sum(refunds) AS refunds
            FROM mart.mart_cash_monthly WHERE {_REVENUE_FILTER}
            GROUP BY month
            ORDER BY month""",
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
