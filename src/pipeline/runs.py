"""Run bookkeeping in ops.pipeline_run and ops.step_log.

Every pipeline run gets a UUID. Each step records its row counts, so the
question "how many rows went in and out of each step of last Monday's run?"
is one SQL query.

Only one run at a time: a run holds a PostgreSQL advisory lock for as long as
its connection is open. PostgreSQL releases the lock when the session ends,
even if the process is killed, so whoever holds the lock knows that every other
run still marked 'running' is dead, and marks it failed (`fail_abandoned_runs`).
No time threshold to guess.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

# Any fixed number, unique to this app (the migration runner uses a different one).
RUN_LOCK_KEY = 4_174_305_002


class RunInProgressError(RuntimeError):
    """Another pipeline run is active on this database."""


def acquire_run_lock(conn: psycopg.Connection) -> None:
    if not conn.execute("SELECT pg_try_advisory_lock(%s)", (RUN_LOCK_KEY,)).fetchone()[0]:
        raise RunInProgressError("another pipeline run is in progress on this database")


def release_run_lock(conn: psycopg.Connection) -> None:
    conn.execute("SELECT pg_advisory_unlock(%s)", (RUN_LOCK_KEY,))


def fail_abandoned_runs(conn: psycopg.Connection) -> list[uuid.UUID]:
    """Mark runs left 'running' by a dead process as failed. Call only while holding the run lock."""
    with conn.transaction():
        rows = conn.execute(
            """
            UPDATE ops.pipeline_run
            SET status = 'failed', finished_at = now(),
                error = 'abandoned: the process stopped before the run finished'
            WHERE status = 'running'
            RETURNING run_id
            """
        ).fetchall()
    return [r[0] for r in rows]


def start_run(conn: psycopg.Connection, as_of_date: date, triggered_by: str = "manual") -> uuid.UUID:
    run_id = uuid.uuid4()
    with conn.transaction():
        conn.execute(
            "INSERT INTO ops.pipeline_run (run_id, as_of_date, triggered_by) VALUES (%s, %s, %s)",
            (run_id, as_of_date, triggered_by),
        )
    return run_id


def finish_run(
    conn: psycopg.Connection,
    run_id: uuid.UUID,
    succeeded: bool,
    error: str | None = None,
    row_counts: dict[str, Any] | None = None,
) -> None:
    with conn.transaction():
        conn.execute(
            """
            UPDATE ops.pipeline_run
            SET status = %s, finished_at = now(), error = %s, row_counts = %s
            WHERE run_id = %s
            """,
            ("succeeded" if succeeded else "failed", error, Jsonb(row_counts or {}), run_id),
        )


@dataclass
class StepRecord:
    step: str
    status: str
    started_at: datetime
    rows_in: int | None = None
    rows_out: int | None = None
    rows_rejected: int | None = None
    details: dict[str, Any] = field(default_factory=dict)


def record_step(conn: psycopg.Connection, run_id: uuid.UUID, rec: StepRecord) -> None:
    with conn.transaction():
        conn.execute(
            """
            INSERT INTO ops.step_log (run_id, step, started_at, finished_at, status,
                                      rows_in, rows_out, rows_rejected, details)
            VALUES (%s, %s, %s, now(), %s, %s, %s, %s, %s)
            ON CONFLICT (run_id, step) DO UPDATE   -- a retried step replaces its earlier record
            SET started_at = EXCLUDED.started_at, finished_at = EXCLUDED.finished_at,
                status = EXCLUDED.status, rows_in = EXCLUDED.rows_in, rows_out = EXCLUDED.rows_out,
                rows_rejected = EXCLUDED.rows_rejected, details = EXCLUDED.details
            """,
            (
                run_id,
                rec.step,
                rec.started_at,
                rec.status,
                rec.rows_in,
                rec.rows_out,
                rec.rows_rejected,
                Jsonb(rec.details),
            ),
        )


def utcnow() -> datetime:
    return datetime.now(timezone.utc)
