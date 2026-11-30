"""One step per process (`moringa-pipeline start | step | finish`), the way Airflow runs it.

Each command is a separate call with its own connection, as separate task processes would be;
only the run ID passes between them. The same promises as the in-process run: a failed
critical check leaves the warehouse unchanged and is not worth retrying, a
temporary problem is, and a failed run is alerted exactly once.
"""

from __future__ import annotations

import re
import uuid

import psycopg
import pytest

from pipeline import cli, orchestrate
from pipeline.config import load_settings
from pipeline.extract import FileRejectedError
from pipeline.migrate import migrate
from pipeline.orchestrate import EXIT_OK, EXIT_PERMANENT, EXIT_RETRY, EXIT_RUN_FAILED
from pipeline.quality import CheckResult, DataQualityError
from pipeline.runs import RUN_LOCK_KEY
from tests.conftest import AS_OF, HMAC_KEY
from tests.integration.test_quality import slack_stub  # noqa: F401 (fixture)


def one(conninfo, query, *params):
    with psycopg.connect(conninfo) as conn:
        return conn.execute(query, params).fetchone()[0]


@pytest.fixture
def steps_db(empty_db, monkeypatch):
    """The CLI pointed at a migrated, empty test database."""
    migrate(empty_db)
    monkeypatch.setenv("POSTGRES_DB", re.search(r"dbname=(\S+)", empty_db).group(1))
    monkeypatch.setenv("PII_HMAC_KEY", HMAC_KEY)
    monkeypatch.setenv("AS_OF_DATE", AS_OF.isoformat())
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    return empty_db


def start(capsys) -> str:
    assert cli.main(["start", "--triggered-by", "test"]) == EXIT_OK
    return capsys.readouterr().out.strip().splitlines()[-1]  # the run ID is the last stdout line


def step(name: str, run_id: str) -> int:
    return cli.main(["step", name, "--run-id", run_id])


def finish(run_id: str) -> int:
    return cli.main(["finish", "--run-id", run_id])


def test_a_run_in_separate_steps_matches_a_run_in_one_process(steps_db, capsys):
    run_id = start(capsys)
    uuid.UUID(run_id)  # stdout carries only the ID; logs go to stderr
    assert one(steps_db, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", run_id) == "running"

    for name in ("extract", "transform", "load", "publish"):
        assert step(name, run_id) == EXIT_OK, name
    assert finish(run_id) == EXIT_OK

    with psycopg.connect(steps_db) as conn:
        status, counts = conn.execute(
            "SELECT status, row_counts FROM ops.pipeline_run WHERE run_id = %s", (run_id,)
        ).fetchone()
        tasks = conn.execute(
            "SELECT step FROM ops.step_log WHERE run_id = %s AND step LIKE 'task.%%' ORDER BY step",
            (run_id,),
        ).fetchall()
        checks = conn.execute("SELECT count(*) FROM ops.dq_result WHERE run_id = %s", (run_id,)).fetchone()
    assert status == "succeeded"
    assert counts["dw.fact_lead"]["inserted"] == 20000
    assert counts["raw.leads"] > 0 and counts["staging.leads"] > 0 and counts["rejects"] > 0
    assert counts["marts"]["mart_funnel"] > 0
    assert counts["checks"]["critical_failed"] == []
    assert [t[0] for t in tasks] == ["task.extract", "task.load", "task.publish", "task.transform"]
    assert checks[0] > 0  # the checks ran inside the load step
    assert one(steps_db, "SELECT sum(leads) FROM mart.mart_funnel") == 18400


def test_a_temporary_failure_says_retry_and_the_retry_finishes_the_same_run(steps_db, capsys, monkeypatch):
    run_id = start(capsys)
    real, calls = orchestrate.extract_all, []

    def flaky(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise OSError("source share not mounted yet")
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrate, "extract_all", flaky)
    assert step("extract", run_id) == EXIT_RETRY
    assert one(steps_db, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", run_id) == "running"
    assert step("extract", run_id) == EXIT_OK  # the scheduler's retry
    for name in ("transform", "load", "publish"):
        assert step(name, run_id) == EXIT_OK
    assert finish(run_id) == EXIT_OK
    # the retry replaced the failed attempt's record
    query = "SELECT status FROM ops.step_log WHERE run_id = %s AND step = 'task.extract'"
    assert one(steps_db, query, run_id) == "succeeded"


def test_a_failed_critical_check_is_permanent_rolls_back_and_is_alerted_once(
    steps_db,
    capsys,
    monkeypatch,
    slack_stub,  # noqa: F811
):
    url, received = slack_stub
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)

    def failing_gate(self, conn):
        self.outcome.checks = [CheckResult("accepted_values", "critical", False, 3, "0 rows")]
        raise DataQualityError(self.outcome.checks)

    monkeypatch.setattr(orchestrate.PipelineRun, "_gate", failing_gate)
    run_id = start(capsys)
    assert step("extract", run_id) == EXIT_OK
    assert step("transform", run_id) == EXIT_OK
    assert step("load", run_id) == EXIT_PERMANENT  # retrying would fail the same way
    assert one(steps_db, "SELECT count(*) FROM dw.fact_lead") == 0  # the load was rolled back

    assert finish(run_id) == EXIT_RUN_FAILED  # the scheduler runs `finish` whatever happened
    with psycopg.connect(steps_db) as conn:
        status, error = conn.execute(
            "SELECT status, error FROM ops.pipeline_run WHERE run_id = %s", (run_id,)
        ).fetchone()
    assert status == "failed" and "accepted_values" in error
    assert len(received) == 1
    text = received[0][1]["text"]
    assert "failed at step 'checks'" in text and "accepted_values" in text
    assert "warehouse was not changed" in text

    assert finish(run_id) == EXIT_RUN_FAILED  # finishing again: no second alert
    assert len(received) == 1
    assert step("publish", run_id) == EXIT_PERMANENT  # a finished run takes no more steps


def test_a_file_with_the_wrong_shape_is_permanent(steps_db, capsys, monkeypatch):
    def wrong_header(*args, **kwargs):
        raise FileRejectedError("leads.csv: header does not match raw table. Missing: ['email']")

    monkeypatch.setattr(orchestrate, "extract_all", wrong_header)
    run_id = start(capsys)
    assert step("extract", run_id) == EXIT_PERMANENT
    assert finish(run_id) == EXIT_RUN_FAILED
    error = one(steps_db, "SELECT error FROM ops.pipeline_run WHERE run_id = %s", run_id)
    assert "header does not match" in error


def test_a_step_of_an_unknown_run_is_refused(steps_db):
    assert step("extract", str(uuid.uuid4())) == EXIT_PERMANENT


def test_a_step_waits_while_another_step_holds_the_run_lock(steps_db, capsys):
    run_id = start(capsys)
    with psycopg.connect(steps_db, autocommit=True) as other:
        other.execute("SELECT pg_advisory_lock(%s)", (RUN_LOCK_KEY,))
        assert step("extract", run_id) == EXIT_RETRY
    assert step("extract", run_id) == EXIT_OK  # lock released: the retry works


def test_finishing_a_run_that_never_published_fails_it(steps_db, capsys):
    run_id = start(capsys)
    assert step("extract", run_id) == EXIT_OK
    assert finish(run_id) == EXIT_RUN_FAILED  # e.g. the scheduler gave up after the retries
    assert one(steps_db, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", run_id) == "failed"


def test_an_unreachable_database_says_retry(steps_db, monkeypatch):
    monkeypatch.setenv("POSTGRES_PORT", "9")  # nothing listens: connection refused
    assert cli.main(["start", "--triggered-by", "test"]) == EXIT_RETRY
    assert step("extract", str(uuid.uuid4())) == EXIT_RETRY


def test_a_new_start_marks_a_run_left_unfinished_as_abandoned(steps_db, capsys):
    """A run whose `finish` never ran (the scheduler itself died) does not stay 'running'."""
    first = start(capsys)
    second = start(capsys)
    assert one(steps_db, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", first) == "failed"
    assert one(steps_db, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", second) == "running"
    assert step("extract", first) == EXIT_PERMANENT


def test_the_extract_step_passes_a_delta_declaration_on(steps_db, capsys, monkeypatch):
    seen, real = [], orchestrate.extract_all

    def spy(conn, run_id, source_dir, sources, policy):
        seen.append(policy)
        return real(conn, run_id, source_dir, sources, policy)

    monkeypatch.setattr(orchestrate, "extract_all", spy)
    run_id = start(capsys)
    assert cli.main(["step", "extract", "--run-id", run_id, "--delta", "leads"]) == EXIT_OK
    assert seen[0].delta == frozenset({"leads"}) and seen[0].min_row_ratio == 0.5


def test_schedule_is_monday_0500_nairobi():
    """What the DAG reads (airflow/tests/check_dag.py checks the DAG really uses it)."""
    schedule = load_settings().pipeline["schedule"]
    assert (schedule["cron"], schedule["timezone"]) == ("0 5 * * 1", "Africa/Nairobi")
