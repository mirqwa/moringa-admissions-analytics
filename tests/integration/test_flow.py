"""Stage 10 gate: the Prefect flow runs the pipeline, retries what is worth retrying, and alerts."""

from __future__ import annotations

import re

import psycopg
import pytest
from prefect.testing.utilities import prefect_test_harness

from pipeline import flow as flow_module
from pipeline import orchestrate
from pipeline.config import load_settings
from pipeline.extract import FileRejectedError
from pipeline.migrate import migrate
from pipeline.quality import CheckResult, DataQualityError
from tests.conftest import AS_OF, HMAC_KEY
from tests.integration.test_quality import slack_stub  # noqa: F401 (fixture)


def one(conninfo, query, *params):
    with psycopg.connect(conninfo) as conn:
        return conn.execute(query, params).fetchone()[0]


@pytest.fixture(scope="module")
def prefect_server():
    """A throw-away Prefect API for the whole module (starting one takes a few seconds)."""
    with prefect_test_harness(server_startup_timeout=60):
        yield


@pytest.fixture
def flow_db(empty_db, monkeypatch, prefect_server):
    """Point the flow at a migrated, empty test database; no retry waits."""
    migrate(empty_db)
    monkeypatch.setenv("POSTGRES_DB", re.search(r"dbname=(\S+)", empty_db).group(1))
    monkeypatch.setenv("PII_HMAC_KEY", HMAC_KEY)
    monkeypatch.setenv("AS_OF_DATE", AS_OF.isoformat())
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    monkeypatch.setenv("PIPELINE_RETRY_DELAY_SECONDS", "0")
    return empty_db


def test_the_flow_runs_the_whole_pipeline_and_a_second_run_changes_nothing(flow_db):
    counts = flow_module.weekly_pipeline(triggered_by="test")
    assert counts["dw.fact_lead"]["inserted"] == 20000
    assert counts["marts"]["mart_funnel"] > 0
    assert one(flow_db, "SELECT status FROM ops.pipeline_run") == "succeeded"
    assert one(flow_db, "SELECT sum(leads) FROM mart.mart_funnel") == 18400

    again = flow_module.weekly_pipeline(triggered_by="test")
    assert all(v["inserted"] == v["updated"] == 0 for k, v in again.items() if k.startswith("dw."))


def test_a_temporary_extract_failure_is_retried(flow_db, monkeypatch):
    real, calls = orchestrate.extract_all, []

    def flaky(*args, **kwargs):  # the file share is unavailable twice, then back
        calls.append(1)
        if len(calls) <= 2:
            raise OSError("source share not mounted yet")
        return real(*args, **kwargs)

    monkeypatch.setattr(orchestrate, "extract_all", flaky)
    flow_module.weekly_pipeline(triggered_by="test")
    assert len(calls) == 3  # policy: 3 retries for extract
    assert one(flow_db, "SELECT status FROM ops.pipeline_run") == "succeeded"


def test_a_file_with_the_wrong_shape_is_not_retried_and_is_alerted_once(flow_db, monkeypatch, slack_stub):  # noqa: F811
    """A wrong header cannot fix itself in 5 minutes: fail and alert at once (contrast: the flaky
    extract above, which is retried because the file may still be arriving)."""
    url, received = slack_stub
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
    calls = []

    def wrong_header(*args, **kwargs):
        calls.append(1)
        raise FileRejectedError("leads.csv: header does not match raw table. Missing: ['email']")

    monkeypatch.setattr(orchestrate, "extract_all", wrong_header)
    state = flow_module.weekly_pipeline(triggered_by="test", return_state=True)

    assert state.is_failed()
    assert len(calls) == 1  # no retries
    assert one(flow_db, "SELECT status FROM ops.pipeline_run") == "failed"
    assert len(received) == 1 and "header does not match" in received[0][1]["text"]


def test_the_flow_passes_a_delta_declaration_to_extract(flow_db, monkeypatch):
    seen = []
    real = orchestrate.extract_all

    def spy(conn, run_id, source_dir, sources, policy):
        seen.append(policy)
        return real(conn, run_id, source_dir, sources, policy)

    monkeypatch.setattr(orchestrate, "extract_all", spy)
    flow_module.weekly_pipeline(triggered_by="test", delta=["leads"])
    assert seen[0].delta == frozenset({"leads"}) and seen[0].min_row_ratio == 0.5


def test_a_failed_data_quality_check_is_not_retried_and_is_alerted_once(flow_db, monkeypatch, slack_stub):  # noqa: F811
    url, received = slack_stub
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
    calls = []

    def failing_gate(self, conn):
        calls.append(1)
        self.outcome.checks = [CheckResult("accepted_values", "critical", False, 3, "0 rows")]
        raise DataQualityError(self.outcome.checks)

    monkeypatch.setattr(orchestrate.PipelineRun, "_gate", failing_gate)
    state = flow_module.weekly_pipeline(triggered_by="test", return_state=True)

    assert state.is_failed()
    assert len(calls) == 1  # deterministic: retrying would fail the same way
    with psycopg.connect(flow_db) as conn:
        status, error = conn.execute("SELECT status, error FROM ops.pipeline_run").fetchone()
    assert status == "failed" and "accepted_values" in error
    assert one(flow_db, "SELECT count(*) FROM dw.fact_lead") == 0  # the load was rolled back
    assert len(received) == 1 and "accepted_values" in received[0][1]["text"]  # not again by the hook


def test_an_unreachable_database_is_retried_then_alerted_by_the_hook(flow_db, monkeypatch, slack_stub):  # noqa: F811
    url, received = slack_stub
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)
    monkeypatch.setenv("POSTGRES_PORT", "9")  # nothing listens: connection refused
    attempts = []
    real_connect = flow_module.connect.fn

    def counting_connect(conninfo):
        attempts.append(1)
        return real_connect(conninfo)

    monkeypatch.setattr(flow_module.connect, "fn", counting_connect)
    state = flow_module.weekly_pipeline(triggered_by="test", return_state=True)

    assert state.is_failed()
    assert len(attempts) == 4  # 1 try + 3 retries (policy: connect)
    assert len(received) == 1 and "failed before the pipeline run could start" in received[0][1]["text"]


def test_schedule_is_monday_0500_nairobi():
    schedule = load_settings().pipeline["schedule"]
    assert (schedule["cron"], schedule["timezone"]) == ("0 5 * * 1", "Africa/Nairobi")


def test_a_connection_lost_mid_run_is_retried_on_a_new_connection(flow_db, monkeypatch):
    """The database drops the run's session after the transform (e.g. a restart): the load's
    retry reconnects, takes the run lock again and finishes the same run."""
    real_transform = orchestrate.PipelineRun.transform

    def transform_then_lose_connection(self):
        real_transform(self)
        with psycopg.connect(flow_db, autocommit=True) as admin:
            admin.execute("SELECT pg_terminate_backend(%s)", (self.conn.info.backend_pid,))

    monkeypatch.setattr(orchestrate.PipelineRun, "transform", transform_then_lose_connection)
    counts = flow_module.weekly_pipeline(triggered_by="test")

    assert counts["dw.fact_lead"]["inserted"] == 20000
    with psycopg.connect(flow_db) as conn:
        runs = conn.execute("SELECT count(*), min(status) FROM ops.pipeline_run").fetchone()
    assert runs == (1, "succeeded")  # one run, finished on its second connection
