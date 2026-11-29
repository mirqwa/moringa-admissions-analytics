"""Stage 7 gate: data-quality checks, run log, alerts, and failing loudly."""

from __future__ import annotations

import csv
import json
import re
import shutil
import threading
from datetime import timedelta
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, HTTPServer

import psycopg
import pytest

from pipeline import cli
from pipeline.alerts import send_alert
from pipeline.migrate import migrate
from pipeline.orchestrate import execute_run
from pipeline.quality import run_checks
from pipeline.runs import RUN_LOCK_KEY, RunInProgressError, start_run
from tests.conftest import AS_OF, DATA_DIR, HMAC_KEY, SOURCES, pipeline_database
from tests.integration.test_load import checksum, checksums

MARTS = ("mart.mart_funnel", "mart.mart_marketing", "mart.mart_revenue", "mart.mart_person_journey")


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


@pytest.fixture(scope="module")
def loaded(settings, admin_conninfo):
    """Real data loaded once. Tests that change data do it in a transaction that is rolled back."""
    with pipeline_database(settings, admin_conninfo, load=True) as (conn, run_id, _, _):
        yield conn, run_id


# =============================================================================
# The checks on the real data
# =============================================================================


def test_clean_run_passes_every_critical_check_with_the_expected_warnings(loaded):
    conn, run_id = loaded
    results = {r.name: r for r in run_checks(conn, run_id, AS_OF)}

    critical = [r for r in results.values() if r.severity == "critical"]
    assert critical and all(r.passed for r in critical)
    failed = {r.name: r.observed for r in results.values() if not r.passed}
    assert failed == {"sanity.missing_campaign_months": 15}  # 300 campaign-months expected, 285 present
    assert results["sanity.negative_durations"].observed == 0
    assert results["reject_rate.payments"].observed == Decimal("0.0200")  # 180 / 8,990 unknown students
    assert results["freshness.leads"].observed == 2  # newest lead 2026-11-18


@pytest.mark.parametrize(
    ("days_late", "severity", "passed"),
    [(7, "critical", True), (10, "warning", False), (20, "critical", False)],
)
def test_freshness_warns_after_7_days_and_fails_after_14(loaded, days_late, severity, passed):
    conn, run_id = loaded
    newest_payment = AS_OF  # the newest payment is dated on the as-of day
    results = {r.name: r for r in run_checks(conn, run_id, newest_payment + timedelta(days=days_late))}
    fresh = results["freshness.payments"]
    assert (fresh.observed, fresh.severity, fresh.passed) == (days_late, severity, passed)


# Each critical check catches the problem it exists for. The change is made inside a
# transaction that is always rolled back, so the shared warehouse is not modified.
BREAKAGES = {
    "reconciliation.transform": "UPDATE ops.step_log SET details = details || '{\"staged\": 5999}'"
    " WHERE step = 'transform.applications'",
    "reconciliation.load": "UPDATE staging.payments SET amount_kes = amount_kes + 1"
    " WHERE transaction_id = (SELECT min(transaction_id) FROM staging.payments)",
    "integrity.application_lead_flag": "UPDATE dw.fact_application"
    " SET has_matching_lead = NOT has_matching_lead"
    " WHERE application_id = (SELECT min(application_id) FROM dw.fact_application)",
    "integrity.payment_matches_application": "UPDATE dw.fact_payment SET intake_key ="
    " (SELECT max(intake_key) FROM dw.dim_intake) WHERE transaction_id ="
    " (SELECT min(transaction_id) FROM dw.fact_payment p JOIN dw.fact_application a USING (application_id)"
    "  WHERE a.intake_key <> (SELECT max(intake_key) FROM dw.dim_intake))",
    "accepted_values": "INSERT INTO ops.rejects (run_id, source_file, file_hash, source_row_num, reason_code,"
    " raw_record) SELECT run_id, 'applications.csv', repeat('a', 64), 1, 'INVALID_STATUS', '{}'"
    " FROM ops.pipeline_run",
}


@pytest.mark.parametrize("check_name", sorted(BREAKAGES))
def test_each_critical_check_detects_its_problem(loaded, check_name):
    conn, run_id = loaded
    with conn.transaction(force_rollback=True):
        conn.execute(BREAKAGES[check_name])
        results = {r.name: r for r in run_checks(conn, run_id, AS_OF)}
    broken = results[check_name]
    assert (broken.severity, broken.passed) == ("critical", False)
    assert [r.name for r in results.values() if r.severity == "critical" and not r.passed] == [check_name]


# =============================================================================
# Alerts
# =============================================================================


class _SlackStub(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):  # noqa: N802 (http.server naming)
        body = self.rfile.read(int(self.headers["Content-Length"]))
        type(self).received.append((self.headers["Content-Type"], json.loads(body)))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture
def slack_stub():
    """A local HTTP server standing in for a Slack incoming webhook."""
    _SlackStub.received = []
    server = HTTPServer(("127.0.0.1", 0), _SlackStub)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/hook", _SlackStub.received
    server.shutdown()


@pytest.fixture
def migrated(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as conn:
        yield conn


def test_alert_without_webhook_is_logged_and_stored(migrated):
    assert send_alert(migrated, None, "critical", "Title", "Body", webhook_url=None) is True
    query = "SELECT severity, title, message, delivered_via, delivered FROM ops.alert"
    row = migrated.execute(query).fetchone()
    assert row == ("critical", "Title", "Body", "log_only", True)


def test_alert_is_posted_to_the_webhook(migrated, slack_stub):
    url, received = slack_stub
    assert send_alert(migrated, None, "critical", "Pipeline failed", "check x failed", url) is True
    assert received == [("application/json", {"text": ":red_circle: *Pipeline failed*\ncheck x failed"})]
    assert one(migrated, "SELECT delivered_via || ':' || delivered FROM ops.alert") == "slack:true"


def test_unreachable_webhook_does_not_raise_and_is_recorded_as_undelivered(migrated):
    nobody_listens = "http://127.0.0.1:9/hook"  # port 9 (discard): connection refused
    assert send_alert(migrated, None, "critical", "T", "M", nobody_listens) is False
    assert one(migrated, "SELECT delivered_via || ':' || delivered FROM ops.alert") == "slack:false"


# =============================================================================
# Run lock and abandoned runs
# =============================================================================


def _checks_only(conn):
    return execute_run(conn, as_of=AS_OF, source_dir=DATA_DIR, sources=SOURCES, hmac_key=HMAC_KEY,
                       steps=["checks"], triggered_by="test")  # fmt: skip


def test_a_run_left_running_by_a_dead_process_is_marked_failed(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as dead:  # this "process" dies mid-run
        abandoned = start_run(dead, AS_OF, "test")
    with psycopg.connect(empty_db, autocommit=True) as conn:
        outcome = _checks_only(conn)
        assert outcome.succeeded and outcome.abandoned_runs == [abandoned]
        status, error = conn.execute(
            "SELECT status, error FROM ops.pipeline_run WHERE run_id = %s", (abandoned,)
        ).fetchone()
    assert status == "failed" and error.startswith("abandoned")


def test_a_second_run_is_refused_while_one_is_in_progress(empty_db):
    migrate(empty_db)
    with (
        psycopg.connect(empty_db, autocommit=True) as running,
        psycopg.connect(empty_db, autocommit=True) as second,
    ):
        running.execute("SELECT pg_advisory_lock(%s)", (RUN_LOCK_KEY,))  # a run in progress
        with pytest.raises(RunInProgressError):
            _checks_only(second)
        assert one(second, "SELECT count(*) FROM ops.pipeline_run") == 0  # refused before recording


# =============================================================================
# End to end: a broken file fails the run loudly and changes nothing
# =============================================================================


def _rewrite_csv(path, change):
    with path.open(newline="", encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    change(rows)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


@pytest.fixture
def cli_db(empty_db, monkeypatch):
    """Point the CLI at a throw-away database."""
    migrate(empty_db)
    monkeypatch.setenv("POSTGRES_DB", re.search(r"dbname=(\S+)", empty_db).group(1))
    monkeypatch.setenv("PII_HMAC_KEY", HMAC_KEY)
    monkeypatch.setenv("AS_OF_DATE", AS_OF.isoformat())
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")
    return empty_db


def test_broken_file_fails_the_run_alerts_and_leaves_the_warehouse_unchanged(
    cli_db, slack_stub, tmp_path, monkeypatch
):
    # 1. A clean run: succeeds, records every check, raises no alert.
    assert cli.main(["run", "--triggered-by", "test"]) == 0
    with psycopg.connect(cli_db, autocommit=True) as conn:
        before = checksums(conn)
        marts_before = {m: checksum(conn, m) for m in MARTS}
        assert one(conn, "SELECT sum(leads) FROM mart.mart_funnel") == 18400  # published
        good_run = one(conn, "SELECT run_id FROM ops.pipeline_run")
        assert one(conn, "SELECT count(*) FROM ops.dq_result WHERE run_id = %s", good_run) == 17
        assert one(conn, "SELECT count(*) FROM ops.alert") == 0

    # 2. Next week's files: one lead legitimately changed, and one application has a
    #    status nobody has seen before. The good change must not be published either.
    broken = tmp_path / "broken"
    shutil.copytree(DATA_DIR, broken)
    _rewrite_csv(broken / "leads.csv", lambda rows: rows[0].update(updated_at="2026-11-19 10:00:00"))
    _rewrite_csv(broken / "applications.csv", lambda rows: rows[0].update(status="Deferred"))
    url, received = slack_stub
    monkeypatch.setenv("SLACK_WEBHOOK_URL", url)

    assert cli.main(["run", "--source-dir", str(broken), "--triggered-by", "test"]) == 1

    with psycopg.connect(cli_db, autocommit=True) as conn:
        assert checksums(conn) == before  # the load was rolled back: nothing changed
        assert {m: checksum(conn, m) for m in MARTS} == marts_before  # and nothing was published
        status, error, counts = conn.execute(
            "SELECT status, error, row_counts FROM ops.pipeline_run WHERE run_id <> %s", (good_run,)
        ).fetchone()
        assert status == "failed" and "accepted_values: observed 1" in error
        assert counts["checks"]["critical_failed"] == ["accepted_values"]
        assert counts["raw.leads"] == 20000  # row counts up to the failure are kept
        failed_check = conn.execute(
            "SELECT severity, passed, observed FROM ops.dq_result WHERE check_name = 'accepted_values'"
            " AND run_id <> %s",
            (good_run,),
        ).fetchone()
        assert failed_check == ("critical", False, 1)
        alert = conn.execute("SELECT severity, delivered_via, delivered, message FROM ops.alert").fetchone()
    assert alert[:3] == ("critical", "slack", True)
    assert "accepted_values" in alert[3] and "warehouse was not changed" in alert[3]
    assert len(received) == 1 and "accepted_values: observed 1" in received[0][1]["text"]
