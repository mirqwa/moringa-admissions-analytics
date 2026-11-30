"""One pipeline run, end to end: extract -> transform -> load (+ checks before commit) -> publish.

`PipelineRun` holds everything a run needs: the database connection, the run
lock, the run record and its outcome. Each step is one method, so the two
ways of running the pipeline share every line of logic:

- in one process (`execute_run`; CLI `run`): the steps in order;
- one step per process (`begin_run`, `run_one_step`, `end_run`; CLI `start`, `step`,
  `finish`), as the Airflow DAG runs it: each task is a separate process. The run ID ties
  the steps together; each step takes the run lock while it works; exit codes say whether
  a failure is worth retrying, and a retried step must be safe to call again.

    lock -> mark abandoned runs failed -> start run
         -> extract -> transform -> load [checks run inside the load transaction]
         -> publish (refresh the marts; only after the load committed)
         -> record checks -> finish run (succeeded | failed) -> alert on failure -> unlock
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import psycopg

from pipeline.alerts import send_alert
from pipeline.extract import DEFAULT_POLICY, DeliveryPolicy, FileRejectedError, extract_all
from pipeline.load import load_warehouse
from pipeline.logging_utils import bind_run, get_logger
from pipeline.publish import refresh_marts
from pipeline.quality import CheckResult, DataQualityError, raise_on_critical, record_results, run_checks
from pipeline.retention import apply_retention
from pipeline.runs import (
    RunInProgressError,
    StepRecord,
    acquire_run_lock,
    fail_abandoned_runs,
    finish_run,
    record_step,
    release_run_lock,
    start_run,
    utcnow,
)
from pipeline.transform.run import run_transform

log = get_logger("pipeline.orchestrate")

STEPS = ("extract", "transform", "load", "checks", "publish")
ALERT_TITLE = "Moringa pipeline run failed"

# Exit codes of the one-step-per-process commands (CLI `start`, `step`, `finish`).
EXIT_OK = 0
EXIT_RETRY = 1  # a temporary problem (database down, a file still arriving): worth retrying
EXIT_PERMANENT = 3  # would fail the same way again (failed critical check, wrong-shape file, run over)
EXIT_RUN_FAILED = 4  # `finish`: the run is recorded as failed (and alerted)
# Failures that a retry would repeat exactly: not worth retrying.
PERMANENT_FAILURES = (DataQualityError, FileRejectedError)


class RunNotActiveError(RuntimeError):
    """A step was asked to continue a run that does not exist or has already finished."""


@dataclass
class RunOutcome:
    run_id: uuid.UUID
    succeeded: bool
    error: str | None = None
    failed_step: str | None = None
    row_counts: dict[str, Any] = field(default_factory=dict)
    checks: list[CheckResult] = field(default_factory=list)
    abandoned_runs: list[uuid.UUID] = field(default_factory=list)


def _checks_summary(results: Sequence[CheckResult]) -> dict[str, Any]:
    return {
        "passed": sum(r.passed for r in results),
        "warnings": [r.name for r in results if not r.passed and r.severity == "warning"],
        "critical_failed": [r.name for r in results if not r.passed and r.severity == "critical"],
    }


def alert_text(outcome: RunOutcome, as_of: date) -> str:
    lines = [f"Run {outcome.run_id} (as of {as_of}) failed at step '{outcome.failed_step}'."]
    failed = [r for r in outcome.checks if not r.passed and r.severity == "critical"]
    if failed:
        lines.append("Failed critical checks:")
        lines += [f"- {r.summary()}" for r in failed]
    else:
        lines.append(f"Error: {outcome.error}")
    if outcome.failed_step == "publish":
        lines.append("The warehouse was updated, but the marts were not refreshed:")
        lines.append("the dashboard still shows the previous data. Re-run with --steps publish.")
    else:
        lines.append("The warehouse was not changed; the dashboard still shows the previous data.")
    return "\n".join(lines)


class PipelineRun:
    """A pipeline run. Use as a context manager: entering takes the lock and starts the run.

    `reconnect` (optional) opens a new autocommit connection. When given, a step
    called again after the connection broke (database restarted) reconnects and
    takes the lock again before working, which is what makes retries useful.
    """

    def __init__(
        self,
        conn: psycopg.Connection,
        *,
        as_of: date,
        source_dir: Path,
        sources: Mapping[str, str],
        hmac_key: str | None,
        steps: Sequence[str] = STEPS,
        triggered_by: str = "manual",
        webhook_url: str | None = None,
        reconnect: Callable[[], psycopg.Connection] | None = None,
        delivery: DeliveryPolicy = DEFAULT_POLICY,
        resume_run_id: uuid.UUID | None = None,
        retention: Mapping[str, Any] | None = None,
    ):
        self.conn = conn
        self.as_of, self.source_dir, self.sources, self.hmac_key = as_of, source_dir, sources, hmac_key
        self.steps, self.triggered_by, self.webhook_url = list(steps), triggered_by, webhook_url
        self._reconnect = reconnect
        self.delivery = delivery
        self._resume_run_id = resume_run_id  # continue this run (one step per process)
        self.retention = retention  # config/pipeline.yaml `retention`; None = keep everything
        self.outcome: RunOutcome | None = None
        self.step = "start"

    # ---- lifecycle -----------------------------------------------------------

    def __enter__(self) -> PipelineRun:
        acquire_run_lock(self.conn)  # raises RunInProgressError: nothing recorded, nothing else running
        if self._resume_run_id is not None:
            return self._resume()
        try:
            abandoned = fail_abandoned_runs(self.conn)
            run_id = start_run(self.conn, self.as_of, self.triggered_by)
        except BaseException:
            release_run_lock(self.conn)
            raise
        bind_run(run_id)
        if abandoned:
            log.warning("abandoned_runs_marked_failed", run_ids=[str(r) for r in abandoned])
        log.info("run_started", steps=self.steps, as_of=str(self.as_of), source_dir=str(self.source_dir))
        self.outcome = RunOutcome(run_id, succeeded=False, abandoned_runs=abandoned)
        return self

    def _resume(self) -> PipelineRun:
        """Continue an existing run (lock already held): it must still be running."""
        row = self.conn.execute(
            "SELECT status FROM ops.pipeline_run WHERE run_id = %s", (self._resume_run_id,)
        ).fetchone()
        if row is None or row[0] != "running":
            release_run_lock(self.conn)
            state = "does not exist" if row is None else f"is already {row[0]}"
            raise RunNotActiveError(f"run {self._resume_run_id} {state}")
        bind_run(self._resume_run_id)
        self.outcome = RunOutcome(self._resume_run_id, succeeded=False)
        return self

    def __exit__(self, *exc) -> None:
        if not (self.conn.closed or self.conn.broken):
            release_run_lock(self.conn)

    @property
    def run_id(self) -> uuid.UUID:
        assert self.outcome is not None, "use PipelineRun as a context manager"
        return self.outcome.run_id

    def _ready(self, step: str) -> psycopg.Connection:
        """Mark the step as current; reconnect (and re-lock) first if the connection broke."""
        self.step = step
        if self.conn.broken or self.conn.closed:
            if self._reconnect is None:
                raise psycopg.OperationalError("database connection lost and no way to reconnect")
            log.warning("reconnecting", step=step)
            self.conn = self._reconnect()
            acquire_run_lock(self.conn)
        return self.conn

    # ---- steps (each raises on failure) --------------------------------------

    def extract(self) -> None:
        conn = self._ready("extract")
        for r in extract_all(conn, self.run_id, self.source_dir, self.sources, self.delivery):
            self.outcome.row_counts[f"raw.{r.source}"] = r.rows

    def transform(self) -> None:
        conn = self._ready("transform")
        result = run_transform(conn, self.run_id, self.as_of, self.hmac_key)
        self.outcome.row_counts.update({f"staging.{t}": len(rows) for t, rows in result.tables.items()})
        self.outcome.row_counts["rejects"] = len(result.rejects.items)

    def _gate(self, conn: psycopg.Connection) -> None:
        """Data-quality checks, inside the load transaction: a critical failure rolls the load back."""
        self.outcome.checks = run_checks(conn, self.run_id, self.as_of)
        raise_on_critical(self.outcome.checks)

    def load(self) -> None:
        """Load (with the checks before commit, if 'checks' is a step), or the checks alone."""
        if "load" not in self.steps:
            if "checks" in self.steps:  # checks alone: inspect the current warehouse, change nothing
                self._gate(self._ready("checks"))
            return
        conn = self._ready("load")
        gate = self._gate if "checks" in self.steps else None
        for t in load_warehouse(conn, self.run_id, before_commit=gate):
            self.outcome.row_counts[f"dw.{t.table}"] = {
                "inserted": t.inserted,
                "updated": t.updated,
                "unchanged": t.unchanged,
            }

    def publish(self) -> None:
        conn = self._ready("publish")
        self.outcome.row_counts["marts"] = refresh_marts(conn, self.run_id)
        self.housekeeping()

    def housekeeping(self) -> None:
        """Retention, after a successful publish. A failure here is logged and recorded, never
        fails the run: the new numbers are already published, and nothing is lost by waiting."""
        if not self.retention:
            return
        started = utcnow()
        try:
            details, status = apply_retention(self.conn, dict(self.retention)).as_details(), "succeeded"
        except Exception as exc:  # noqa: BLE001 (deliberately broad: see the docstring)
            details, status = {"error": f"{type(exc).__name__}: {exc}"}, "failed"
            log.warning("housekeeping_failed", error=details["error"])
        self.outcome.row_counts["housekeeping"] = details
        try:
            record_step(self.conn, self.run_id, StepRecord("housekeeping", status, started, details=details))
        except psycopg.Error as exc:  # e.g. the connection dropped: still not a reason to fail the run
            log.warning("housekeeping_not_recorded", error=str(exc))

    def run_steps(self) -> None:
        """All requested steps, in order (the CLI path)."""
        if "extract" in self.steps:
            self.extract()
        if "transform" in self.steps:
            self.transform()
        if "load" in self.steps or "checks" in self.steps:
            self.load()
        if "publish" in self.steps:
            self.publish()

    # ---- ending --------------------------------------------------------------

    def _record_checks(self, succeeded: bool) -> None:
        if not self.outcome.checks:
            return
        record_results(self.conn, self.run_id, self.outcome.checks)
        summary = _checks_summary(self.outcome.checks)
        self.outcome.row_counts["checks"] = summary
        status = "failed" if (not succeeded and self.outcome.failed_step == "checks") else "succeeded"
        record_step(
            self.conn,
            self.run_id,
            StepRecord("checks", status, utcnow(), rows_in=len(self.outcome.checks), details=summary),
        )

    def succeed(self) -> RunOutcome:
        self.outcome.succeeded = True
        self._record_checks(True)
        finish_run(self.conn, self.run_id, True, None, self.outcome.row_counts)
        warnings = self.outcome.row_counts.get("checks", {}).get("warnings", [])
        log.info("run_succeeded", row_counts=self.outcome.row_counts, warnings=warnings)
        return self.outcome

    def fail(self, exc: BaseException, *, alert: bool = True) -> RunOutcome:
        """Record the failure on the run; then alert (unless the caller alerts itself, with retries)."""
        self.outcome.failed_step = "checks" if isinstance(exc, DataQualityError) else self.step
        self.outcome.error = f"{type(exc).__name__}: {exc}"
        self._ready(self.step)  # the failure may have been a lost connection
        self._record_checks(False)
        finish_run(self.conn, self.run_id, False, self.outcome.error, self.outcome.row_counts)
        log.error("run_failed", step=self.outcome.failed_step, error=self.outcome.error)
        if alert:
            self.alert()
        return self.outcome

    def alert(self) -> bool:
        """Send the failure alert. Returns whether it was delivered."""
        text = alert_text(self.outcome, self.as_of)
        return send_alert(self.conn, self.run_id, "critical", ALERT_TITLE, text, self.webhook_url)


def execute_run(conn: psycopg.Connection, **kwargs: Any) -> RunOutcome:
    """Run the pipeline once (the CLI path). `conn` must be in autocommit mode.

    A failure at any step is recorded on the run and alerted, not re-raised:
    the caller gets a `RunOutcome` and turns it into an exit code.
    Keyword arguments are those of `PipelineRun`.
    """
    with PipelineRun(conn, **kwargs) as run:
        try:
            run.run_steps()
        except Exception as exc:
            return run.fail(exc)
        return run.succeed()


# =============================================================================
# One step per process (CLI `start`, `step`, `finish`; the Airflow DAG)
# =============================================================================


def begin_run(conn: psycopg.Connection, *, as_of: date, triggered_by: str = "manual") -> uuid.UUID:
    """Start a run whose steps will run as separate processes. Returns its ID.

    Takes the run lock only briefly: to mark runs left 'running' by a dead process as failed,
    and to record the new run. Raises RunInProgressError if a step of another run is working.
    """
    acquire_run_lock(conn)
    try:
        abandoned = fail_abandoned_runs(conn)
        run_id = start_run(conn, as_of, triggered_by)
    finally:
        release_run_lock(conn)
    bind_run(run_id)
    if abandoned:
        log.warning("abandoned_runs_marked_failed", run_ids=[str(r) for r in abandoned])
    log.info("run_started", mode="one step per process", as_of=str(as_of))
    return run_id


def run_one_step(conn: psycopg.Connection, run_id: uuid.UUID, step: str, **kwargs: Any) -> int:
    """Run one step of an existing run; returns an exit code (EXIT_OK, EXIT_RETRY, EXIT_PERMANENT).

    `load` runs the data-quality checks inside its transaction, as always. A failure is recorded
    in ops.step_log as `task.<step>` (with the error), for `end_run` to report; the run itself
    stays open until `end_run`, because a retry may still succeed.
    """
    methods = {"extract": "extract", "transform": "transform", "load": "load", "publish": "publish"}
    if step not in methods:
        raise ValueError(f"unknown step {step!r}; one of {', '.join(methods)}")
    kwargs.setdefault("as_of", _run_as_of(conn, run_id))
    try:
        run = PipelineRun(conn, resume_run_id=run_id, **kwargs).__enter__()
    except RunInProgressError as exc:
        log.warning("step_waiting", step=step, error=str(exc))
        return EXIT_RETRY
    except RunNotActiveError as exc:
        log.error("step_refused", step=step, error=str(exc))
        return EXIT_PERMANENT
    started = utcnow()
    try:
        getattr(run, methods[step])()
        if step == "load":
            run._record_checks(True)
    except Exception as exc:
        if step == "load" and isinstance(exc, DataQualityError):
            run.outcome.failed_step = "checks"
            run._record_checks(False)
        permanent = isinstance(exc, PERMANENT_FAILURES)
        error = f"{type(exc).__name__}: {exc}"
        run._ready(step)  # the failure may have been a lost connection
        record_step(
            run.conn,
            run_id,
            StepRecord(f"task.{step}", "failed", started, details={"error": error, "permanent": permanent}),
        )
        log.error("step_failed", step=step, error=error, retry=not permanent)
        return EXIT_PERMANENT if permanent else EXIT_RETRY
    finally:
        run.__exit__(None, None, None)
    record_step(run.conn, run_id, StepRecord(f"task.{step}", "succeeded", started))
    log.info("step_succeeded", step=step)
    return EXIT_OK


def _run_as_of(conn: psycopg.Connection, run_id: uuid.UUID) -> date:
    row = conn.execute("SELECT as_of_date FROM ops.pipeline_run WHERE run_id = %s", (run_id,)).fetchone()
    return row[0] if row else date.today()  # an unknown run is refused when the step starts


def end_run(conn: psycopg.Connection, run_id: uuid.UUID, webhook_url: str | None = None) -> RunOutcome:
    """Finish a run whose steps ran as separate processes, from what the steps recorded.

    Succeeded if the publish step succeeded; otherwise failed, at the last failed step, and
    alerted once. Idempotent: a finished run is returned as it is, and never alerted twice.
    """
    row = conn.execute(
        "SELECT status, as_of_date, error FROM ops.pipeline_run WHERE run_id = %s", (run_id,)
    ).fetchone()
    if row is None:
        raise RunNotActiveError(f"run {run_id} does not exist")
    status, as_of, error = row
    bind_run(run_id)
    outcome = RunOutcome(run_id, succeeded=status == "succeeded", error=error)
    if status != "running":
        log.info("run_already_finished", status=status)
        return outcome

    outcome.row_counts = _row_counts_from_log(conn, run_id)
    published = conn.execute(
        "SELECT 1 FROM ops.step_log WHERE run_id = %s AND step = 'publish' AND status = 'succeeded'",
        (run_id,),
    ).fetchone()
    if published:
        outcome.succeeded = True
        finish_run(conn, run_id, True, None, outcome.row_counts)
        warnings = outcome.row_counts.get("checks", {}).get("warnings", [])
        log.info("run_succeeded", row_counts=outcome.row_counts, warnings=warnings)
        return outcome

    failed = conn.execute(
        """SELECT step, details->>'error' FROM ops.step_log
           WHERE run_id = %s AND status = 'failed' AND step LIKE 'task.%%'
           ORDER BY finished_at DESC LIMIT 1""",
        (run_id,),
    ).fetchone()
    if failed:
        outcome.failed_step, outcome.error = failed[0].removeprefix("task."), failed[1]
    else:
        outcome.failed_step, outcome.error = "unknown", "the run stopped before publishing (no step reported)"
    outcome.checks = [
        CheckResult(name, severity, passed, observed, expected)
        for name, severity, passed, observed, expected in conn.execute(
            "SELECT check_name, severity, passed, observed, expected FROM ops.dq_result WHERE run_id = %s",
            (run_id,),
        )
    ]
    if any(not c.passed and c.severity == "critical" for c in outcome.checks):
        outcome.failed_step = "checks"
    finish_run(conn, run_id, False, outcome.error, outcome.row_counts)
    log.error("run_failed", step=outcome.failed_step, error=outcome.error)
    send_alert(conn, run_id, "critical", ALERT_TITLE, alert_text(outcome, as_of), webhook_url)
    return outcome


def _row_counts_from_log(conn: psycopg.Connection, run_id: uuid.UUID) -> dict[str, Any]:
    """The run's row counts, rebuilt from ops.step_log (the steps ran in other processes)."""
    counts: dict[str, Any] = {}
    for step, rows_out, details in conn.execute(
        "SELECT step, rows_out, details FROM ops.step_log WHERE run_id = %s ORDER BY started_at", (run_id,)
    ):
        layer, _, name = step.partition(".")
        if layer == "extract" and name:
            counts[f"raw.{name}"] = rows_out or 0
        elif layer == "transform" and name:
            counts[f"staging.{name}"] = rows_out or 0
            counts["rejects"] = counts.get("rejects", 0) + (details.get("quarantined") or 0)
        elif layer == "load" and name:
            counts[f"dw.{name}"] = {k: details.get(k, 0) for k in ("inserted", "updated", "unchanged")}
        elif step == "publish":
            counts["marts"] = details
        elif step == "checks":
            counts["checks"] = details
        elif step == "housekeeping":
            counts["housekeeping"] = details
    return counts
