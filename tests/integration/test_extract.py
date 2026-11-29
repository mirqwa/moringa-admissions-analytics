"""Stage 4 gate: extract copies source files into raw faithfully and idempotently."""

from __future__ import annotations

import csv
import json
import re
import shutil
from datetime import date
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql

from pipeline import cli
from pipeline.config import PROJECT_ROOT
from pipeline.extract import ExtractError, extract_all, extract_source
from pipeline.migrate import migrate
from pipeline.runs import start_run

DATA = PROJECT_ROOT / "data" / "raw"
SOURCES: dict[str, str] = yaml.safe_load((PROJECT_ROOT / "config" / "pipeline.yaml").read_text())["sources"]

GOLDEN_RAW_COUNTS = {
    "leads": 20000,
    "applications": 6000,
    "payments": 8990,
    "campaigns": 285,
    "program_fees": 5,
    "intakes": 7,
}


@pytest.fixture
def conn(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as c:
        yield c


@pytest.fixture
def run_id(conn):
    return start_run(conn, date(2026, 11, 20), "test")


@pytest.fixture
def data_copy(tmp_path) -> Path:
    """A private copy of the source files that tests may modify."""
    folder = tmp_path / "data"
    shutil.copytree(DATA, folder)
    return folder


def raw_count(conn, source: str) -> int:
    return conn.execute(sql.SQL("SELECT count(*) FROM raw.{}").format(sql.Identifier(source))).fetchone()[0]


def test_golden_raw_counts(conn, run_id):
    results = extract_all(conn, run_id, DATA, SOURCES)

    assert {r.source: r.rows for r in results} == GOLDEN_RAW_COUNTS
    assert {s: raw_count(conn, s) for s in GOLDEN_RAW_COUNTS} == GOLDEN_RAW_COUNTS


@pytest.mark.parametrize("source", list(GOLDEN_RAW_COUNTS))
def test_raw_values_are_identical_to_the_file(conn, run_id, source):
    extract_all(conn, run_id, DATA, SOURCES)
    with (DATA / SOURCES[source]).open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader)
        expected = [tuple(r) for r in reader]

    query = sql.SQL("SELECT {} FROM raw.{} ORDER BY _row_num").format(
        sql.SQL(", ").join(map(sql.Identifier, header)), sql.Identifier(source)
    )
    assert conn.execute(query).fetchall() == expected


def test_messy_values_survive_untouched(conn, run_id):
    extract_all(conn, run_id, DATA, SOURCES)
    one = lambda q: conn.execute(q).fetchone()[0]  # noqa: E731
    assert one("SELECT spend FROM raw.campaigns WHERE _row_num = 1") == "Ksh 50,500"
    assert one("SELECT phone FROM raw.leads WHERE lead_id = 'L-00003'") == "0109 428 614"  # leading zero kept
    assert (
        one("SELECT count(*) FROM raw.applications WHERE status = 'Enrolled '") == 120
    )  # trailing space kept
    assert one("SELECT count(*) FROM raw.payments WHERE transaction_id = 'T-88122'") == 2  # duplicates kept


def test_lineage_columns(conn, run_id):
    extract_all(conn, run_id, DATA, SOURCES)
    row = conn.execute(
        "SELECT _run_id, _source_file, _row_num, length(_file_hash) FROM raw.leads WHERE lead_id = 'L-00001'"
    ).fetchone()
    assert row == (run_id, "leads.csv", 1, 64)


def test_second_run_skips_every_unchanged_file(conn):
    extract_all(conn, start_run(conn, date(2026, 11, 20), "test"), DATA, SOURCES)
    results = extract_all(conn, start_run(conn, date(2026, 11, 20), "test"), DATA, SOURCES)

    assert all(r.skipped for r in results)
    assert {s: raw_count(conn, s) for s in GOLDEN_RAW_COUNTS} == GOLDEN_RAW_COUNTS


def test_changed_file_is_loaded_as_a_new_batch_and_others_skipped(conn, data_copy):
    extract_all(conn, start_run(conn, date(2026, 11, 20), "test"), data_copy, SOURCES)
    with (data_copy / "intakes.csv").open("a", encoding="utf-8") as fh:
        fh.write("2027-03,2027-03-08\n")

    results = {
        r.source: r
        for r in extract_all(conn, start_run(conn, date(2026, 11, 27), "test"), data_copy, SOURCES)
    }

    assert [s for s, r in results.items() if not r.skipped] == ["intakes"]
    assert results["intakes"].rows == 8
    # Append-only: the old 7-row batch is kept for audit, the new 8-row batch sits beside it.
    batches = conn.execute("SELECT _file_hash, count(*) FROM raw.intakes GROUP BY 1 ORDER BY 2").fetchall()
    assert [n for _, n in batches] == [7, 8]
    assert (
        conn.execute("SELECT count(*) FROM ops.source_file WHERE source_name = 'intakes'").fetchone()[0] == 2
    )


def test_database_refuses_to_load_the_same_file_version_twice(conn, run_id):
    """Belt and braces: even if the skip check were bypassed, the raw primary key blocks a double load."""
    extract_source(conn, run_id, "intakes", DATA / "intakes.csv")
    conn.execute("DELETE FROM ops.source_file")  # simulate a bug that forgets the file was loaded
    with pytest.raises(psycopg.errors.UniqueViolation):
        extract_source(conn, run_id, "intakes", DATA / "intakes.csv")


@pytest.mark.parametrize(
    ("header", "message"),
    [
        ("intake,start_date,extra\n", r"unexpected: \['extra'\]"),
        ("intake\n", r"Missing: \['start_date'\]"),
        ("intake,startdate\n", r"Missing: \['start_date'\]; unexpected: \['startdate'\]"),
        ("intake,intake\n", "duplicate column"),
    ],
)
def test_header_drift_fails_loudly_and_loads_nothing(conn, run_id, tmp_path, header, message):
    path = tmp_path / "intakes.csv"
    path.write_text(header)
    with pytest.raises(ExtractError, match=message):
        extract_source(conn, run_id, "intakes", path)
    assert raw_count(conn, "intakes") == 0


def test_reordered_columns_are_fine(conn, run_id, tmp_path):
    path = tmp_path / "intakes.csv"
    path.write_text("start_date,intake\n2026-01-12,2026-01\n")
    extract_source(conn, run_id, "intakes", path)
    assert conn.execute("SELECT intake, start_date FROM raw.intakes").fetchall() == [
        ("2026-01", "2026-01-12")
    ]


def test_malformed_row_rolls_back_the_whole_file(conn, run_id, tmp_path):
    path = tmp_path / "intakes.csv"
    path.write_text("intake,start_date\n2026-01,2026-01-12\n2026-03\n")
    with pytest.raises(ExtractError, match="line 3 has 1 fields"):
        extract_source(conn, run_id, "intakes", path)
    assert raw_count(conn, "intakes") == 0


def test_missing_file_fails(conn, run_id, tmp_path):
    with pytest.raises(ExtractError, match="not found"):
        extract_source(conn, run_id, "leads", tmp_path / "leads.csv")


def test_steps_are_logged_in_step_log(conn, run_id):
    extract_all(conn, run_id, DATA, SOURCES)
    rows = conn.execute(
        "SELECT step, status, rows_in, rows_out FROM ops.step_log WHERE run_id = %s ORDER BY step", (run_id,)
    ).fetchall()
    assert rows == sorted((f"extract.{s}", "succeeded", n, n) for s, n in GOLDEN_RAW_COUNTS.items())


# --------------------------------------------------------------------------- CLI


@pytest.fixture
def cli_env(empty_db, monkeypatch):
    """Point the CLI at the throw-away test database."""
    migrate(empty_db)
    monkeypatch.setenv("POSTGRES_DB", re.search(r"dbname=(\S+)", empty_db).group(1))
    monkeypatch.setenv("SLACK_WEBHOOK_URL", "")  # never post to a real webhook from tests
    return empty_db


def test_cli_run_logs_json_lines_and_records_the_run(cli_env, capsys):
    assert cli.main(["run", "--steps", "extract", "--as-of", "2026-11-20"]) == 0

    lines = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith("{")]
    extracted = {e["step"]: e for e in lines if e["event"] == "extracted"}
    assert {s: e["rows_in"] for s, e in extracted.items()} == {
        f"extract.{k}": v for k, v in GOLDEN_RAW_COUNTS.items()
    }
    run_ids = {e["run_id"] for e in lines}
    assert len(run_ids) == 1  # every line carries the same run ID

    with psycopg.connect(cli_env) as c:
        status, counts = c.execute("SELECT status, row_counts FROM ops.pipeline_run").fetchone()
    assert status == "succeeded"
    assert counts == {f"raw.{k}": v for k, v in GOLDEN_RAW_COUNTS.items()}


def test_cli_failure_exits_non_zero_and_marks_run_failed(cli_env, tmp_path, capsys):
    assert cli.main(["run", "--steps", "extract", "--source-dir", str(tmp_path)]) == 1
    with psycopg.connect(cli_env) as c:
        status, error = c.execute("SELECT status, error FROM ops.pipeline_run").fetchone()
    assert status == "failed" and "not found" in error
    assert '"event": "run_failed"' in capsys.readouterr().err


def test_cli_rejects_unknown_step():
    with pytest.raises(SystemExit):
        cli.main(["run", "--steps", "extract,teleport"])
