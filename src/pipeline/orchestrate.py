"""One pipeline run, end to end: extract -> transform -> load (+ checks before commit) -> publish.

`PipelineRun` holds everything a run needs: the database connection, the run
lock, the run record and its outcome. Each step is one method, so the two
ways of running the pipeline share every line of logic:

- the CLI (`execute_run`) calls the steps in order;
- the Prefect flow (`pipeline/flow.py`) wraps each step in a task with its own
  retry policy, which is why a step must be safe to call again after a failure.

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
from pipeline.extract import DEFAULT_POLICY, DeliveryPolicy, extract_all
from pipeline.load import load_warehouse
from pipeline.logging_utils import bind_run, get_logger
from pipeline.publish import refresh_marts
from pipeline.quality import CheckResult, DataQualityError, raise_on_critical, record_results, run_checks
from pipeline.runs import (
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
    ):
        self.conn = conn
        self.as_of, self.source_dir, self.sources, self.hmac_key = as_of, source_dir, sources, hmac_key
        self.steps, self.triggered_by, self.webhook_url = list(steps), triggered_by, webhook_url
        self._reconnect = reconnect
        self.delivery = delivery
        self.outcome: RunOutcome | None = None
        self.step = "start"

    # ---- lifecycle -----------------------------------------------------------

    def __enter__(self) -> PipelineRun:
        acquire_run_lock(self.conn)  # raises RunInProgressError: nothing recorded, nothing else running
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
