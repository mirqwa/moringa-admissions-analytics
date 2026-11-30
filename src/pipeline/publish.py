"""Publish: refresh the dashboard marts after a load has committed (design section 8, step 6).

All marts are refreshed in one transaction, so the dashboard switches from the
old set to the new set at once, never a mix. CONCURRENTLY lets dashboard
queries keep reading the old contents while the refresh runs (it needs the
unique index each mart has).
"""

from __future__ import annotations

import time
import uuid

import psycopg
from psycopg import sql

from pipeline.logging_utils import get_logger
from pipeline.runs import StepRecord, record_step, utcnow

log = get_logger("pipeline.publish")

MARTS = (
    "mart_funnel",
    "mart_marketing",
    "mart_revenue",
    "mart_person_journey",
    "mart_reconciliation",
    "mart_cash_monthly",
)


def refresh_marts(conn: psycopg.Connection, run_id: uuid.UUID) -> dict[str, int]:
    started, t0 = utcnow(), time.perf_counter()
    with conn.transaction():
        for mart in MARTS:
            conn.execute(
                sql.SQL("REFRESH MATERIALIZED VIEW CONCURRENTLY mart.{}").format(sql.Identifier(mart))
            )
    rows = {
        mart: conn.execute(sql.SQL("SELECT count(*) FROM mart.{}").format(sql.Identifier(mart))).fetchone()[0]
        for mart in MARTS
    }
    duration_ms = round((time.perf_counter() - t0) * 1000)
    record_step(
        conn,
        run_id,
        StepRecord("publish", "succeeded", started, rows_out=sum(rows.values()), details=rows),
    )
    log.info("marts_refreshed", rows=rows, duration_ms=duration_ms)
    return rows
