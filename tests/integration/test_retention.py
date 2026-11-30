"""Retention (pipeline/retention.py): old copies go, and nothing current changes.

Each test runs the real pipeline on a throw-away database, delivers a changed version of
leads.csv, and ages the older version by moving its delivery date back. The promise checked
throughout: what the transform reads (current_raw) is exactly the same before and after.
"""

from __future__ import annotations

import shutil

import psycopg
import pytest

from pipeline import orchestrate
from pipeline.migrate import migrate
from pipeline.orchestrate import execute_run
from pipeline.retention import apply_retention
from pipeline.transform.run import current_raw
from tests.conftest import AS_OF, DATA_DIR, HMAC_KEY, SOURCES, temporary_database

POLICY = {"raw_superseded_days": 180, "rejects_days": 180}


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


@pytest.fixture
def db(settings, admin_conninfo, tmp_path):
    """A migrated database after one real run; yields (connection, folder with editable copies)."""
    folder = tmp_path / "raw"
    shutil.copytree(DATA_DIR, folder)
    with temporary_database(settings, admin_conninfo) as conninfo:
        migrate(conninfo)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            assert run(conn, folder).succeeded
            yield conn, folder


def run(conn, folder, **kwargs):
    return execute_run(
        conn,
        as_of=AS_OF,
        source_dir=folder,
        sources=SOURCES,
        hmac_key=HMAC_KEY,
        triggered_by="test",
        **kwargs,
    )


def deliver_new_leads(folder, *, delta: bool = False) -> None:
    """A new version of leads.csv in which lead L-00001 was updated (a delta: only that row)."""
    path = folder / SOURCES["leads"]
    lines = path.read_text().splitlines(keepends=True)
    changed = [
        line.replace("2025-12-03 20:02:52", "2025-12-04 09:00:00") if line.startswith("L-00001,") else line
        for line in lines
    ]
    assert changed != lines
    path.write_text("".join([changed[0], changed[1]] if delta else changed))


def age_leads_versions(conn, days: int, *, except_newest: bool = True) -> None:
    """Move the delivery date of leads versions back (the newest stays, unless asked)."""
    conn.execute(
        """UPDATE ops.source_file SET last_seen_at = last_seen_at - make_interval(days => %s)
           WHERE source_name = 'leads'
             AND (NOT %s OR file_hash <> (
                 SELECT file_hash FROM ops.source_file
                 WHERE source_name = 'leads' ORDER BY last_seen_at DESC LIMIT 1))""",
        (days, except_newest),
    )


def leads_versions(conn) -> int:
    return one(conn, "SELECT count(*) FROM ops.source_file WHERE source_name = 'leads'")


def test_a_fully_superseded_old_version_is_removed_and_nothing_current_changes(db):
    conn, folder = db
    deliver_new_leads(folder)
    assert run(conn, folder).succeeded
    age_leads_versions(conn, 200)
    before = current_raw(conn)

    result = apply_retention(conn, POLICY)

    assert result.raw_files == {"leads": 1} and result.raw_rows["leads"] == 20000
    assert leads_versions(conn) == 1
    assert current_raw(conn) == before  # the transform reads exactly the same rows


def test_nothing_is_removed_inside_the_window(db):
    conn, folder = db
    deliver_new_leads(folder)
    assert run(conn, folder).succeeded
    age_leads_versions(conn, 100)  # superseded, but only 100 days ago

    assert apply_retention(conn, POLICY).raw_files == {}
    assert leads_versions(conn) == 2


def test_a_version_with_any_current_row_is_kept(db):
    """After a delta, the old full export still holds the current row of every other lead."""
    conn, folder = db
    deliver_new_leads(folder, delta=True)
    assert run(conn, folder, delivery=orchestrate.DeliveryPolicy(delta=frozenset({"leads"}))).succeeded
    age_leads_versions(conn, 200)
    before = current_raw(conn)

    assert apply_retention(conn, POLICY).raw_files == {}
    assert current_raw(conn) == before


def test_the_newest_full_export_is_kept_for_the_size_check(db):
    """A delta that happens to supersede every row: the full export stays the size reference."""
    conn, folder = db
    deliver_new_leads(folder)  # every row, but declared as a delta
    assert run(conn, folder, delivery=orchestrate.DeliveryPolicy(delta=frozenset({"leads"}))).succeeded
    age_leads_versions(conn, 200)

    assert apply_retention(conn, POLICY).raw_files == {}
    assert one(conn, "SELECT count(*) FROM ops.source_file WHERE source_name = 'leads' AND NOT is_delta") == 1


def test_a_removed_version_delivered_again_becomes_current_again(db):
    """The rule removal must not break: the most recently delivered version wins."""
    conn, folder = db
    original = (folder / SOURCES["leads"]).read_text()
    deliver_new_leads(folder)
    assert run(conn, folder).succeeded
    age_leads_versions(conn, 200)
    assert apply_retention(conn, POLICY).raw_files == {"leads": 1}

    (folder / SOURCES["leads"]).write_text(original)  # the old export is sent again
    assert run(conn, folder).succeeded
    row = next(r for r in current_raw(conn)["leads"] if r["lead_id"] == "L-00001")
    assert row["updated_at"] == "2025-12-03 20:02:52"  # the old version is current again


def test_old_rejects_go_but_the_latest_runs_stay(db):
    conn, folder = db
    assert run(conn, folder).succeeded  # a second run writes its rejects again
    runs = [r[0] for r in conn.execute("SELECT DISTINCT run_id FROM ops.rejects")]
    assert len(runs) == 2
    conn.execute("UPDATE ops.rejects SET created_at = created_at - interval '200 days'")  # all old
    latest = one(conn, "SELECT run_id FROM ops.pipeline_run ORDER BY started_at DESC LIMIT 1")
    kept = one(conn, "SELECT count(*) FROM ops.rejects WHERE run_id = %s", latest)

    removed = apply_retention(conn, POLICY).rejects

    assert removed > 0
    assert [r[0] for r in conn.execute("SELECT DISTINCT run_id FROM ops.rejects")] == [latest]
    assert one(conn, "SELECT count(*) FROM ops.rejects") == kept  # the latest run's are all there


def test_null_windows_keep_everything(db):
    conn, folder = db
    deliver_new_leads(folder)
    assert run(conn, folder).succeeded
    age_leads_versions(conn, 2000)
    conn.execute("UPDATE ops.rejects SET created_at = created_at - interval '2000 days'")
    result = apply_retention(conn, {"raw_superseded_days": None, "rejects_days": None})
    assert result.raw_files == {} and result.rejects == 0


def test_a_run_applies_retention_after_publishing_and_records_it(db):
    conn, folder = db
    deliver_new_leads(folder)
    assert run(conn, folder).succeeded
    age_leads_versions(conn, 200, except_newest=True)

    outcome = run(conn, folder, retention=POLICY)

    assert outcome.succeeded and outcome.row_counts["housekeeping"]["raw_files"] == {"leads": 1}
    status = one(
        conn, "SELECT status FROM ops.step_log WHERE run_id = %s AND step = 'housekeeping'", outcome.run_id
    )
    assert status == "succeeded"


def test_a_failed_housekeeping_never_fails_the_run(db, monkeypatch):
    conn, folder = db

    def broken(conn, settings):
        raise RuntimeError("disk on fire")

    monkeypatch.setattr(orchestrate, "apply_retention", broken)
    outcome = run(conn, folder, retention=POLICY)

    assert outcome.succeeded
    assert "disk on fire" in outcome.row_counts["housekeeping"]["error"]
    status = one(
        conn, "SELECT status FROM ops.step_log WHERE run_id = %s AND step = 'housekeeping'", outcome.run_id
    )
    assert status == "failed"
    assert one(conn, "SELECT status FROM ops.pipeline_run WHERE run_id = %s", outcome.run_id) == "succeeded"
