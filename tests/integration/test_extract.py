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
from pipeline.extract import (
    DeliveryPolicy,
    ExtractError,
    FileNotReadyError,
    FileRejectedError,
    extract_all,
    extract_source,
)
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


# ------------------------------------------- which refusals are worth retrying


@pytest.mark.parametrize(
    ("content", "kind", "message"),
    [
        (b"intake,startdate\n2026-01,2026-01-12\n", FileRejectedError, "header does not match"),
        (b"intake,intake\n", FileRejectedError, "duplicate column"),
        ("intake,start_date\n2026-01,12 Janv\xe9\n".encode("latin-1"), FileRejectedError, "not UTF-8"),
        (b"", FileNotReadyError, "file is empty"),
        (b"intake,start_date\n2026-01,2026-01-12\n2026-03", FileNotReadyError, "line 3 has 1 fields"),
    ],
)
def test_wrong_shape_is_rejected_and_an_incomplete_file_is_not_ready(
    conn, run_id, tmp_path, content, kind, message
):
    """Not ready = may still be copying (retried); rejected = retrying cannot help (alert at once)."""
    path = tmp_path / "intakes.csv"
    path.write_bytes(content)
    with pytest.raises(kind, match=message):
        extract_source(conn, run_id, "intakes", path)
    assert raw_count(conn, "intakes") == 0


def test_a_missing_file_is_not_ready(conn, run_id, tmp_path):
    with pytest.raises(FileNotReadyError, match="not found"):
        extract_source(conn, run_id, "leads", tmp_path / "leads.csv")


# ------------------------------------------- suspiciously small files


def first_rows(path: Path, n: int, target: Path) -> Path:
    """A copy of a source file cut after n data rows (a truncated export)."""
    lines = path.read_text(encoding="utf-8-sig").splitlines(keepends=True)
    target.write_text("".join(lines[: n + 1]))
    return target


def source_files(conn) -> list[tuple]:
    return conn.execute(
        "SELECT row_count, is_delta FROM ops.source_file WHERE source_name = 'leads' ORDER BY loaded_at"
    ).fetchall()


def test_a_truncated_full_export_is_refused_and_nothing_is_stored(conn, run_id, tmp_path):
    extract_source(conn, run_id, "leads", DATA / "leads.csv")
    cut = first_rows(DATA / "leads.csv", 2000, tmp_path / "leads.csv")  # 10% of the rows
    with pytest.raises(
        FileNotReadyError, match=r"2,000 rows, but the previous full export had 20,000"
    ) as err:
        extract_source(conn, run_id, "leads", cut)
    assert "--delta leads" in str(err.value) and "--accept-smaller leads" in str(err.value)
    assert raw_count(conn, "leads") == 20000 and source_files(conn) == [(20000, False)]


def test_a_moderately_smaller_export_passes(conn, run_id, tmp_path):
    extract_source(conn, run_id, "leads", DATA / "leads.csv")
    extract_source(conn, run_id, "leads", first_rows(DATA / "leads.csv", 12000, tmp_path / "leads.csv"))
    assert source_files(conn) == [(20000, False), (12000, False)]  # 60% >= the 50% threshold


def test_a_declared_delta_is_accepted_and_never_becomes_the_reference(conn, run_id, tmp_path):
    extract_source(conn, run_id, "leads", DATA / "leads.csv")
    delta = first_rows(DATA / "leads.csv", 50, tmp_path / "delta.csv")
    extract_source(conn, run_id, "leads", delta, DeliveryPolicy(delta=frozenset({"leads"})))
    assert source_files(conn) == [(20000, False), (50, True)]
    # A later truncated FULL export is still compared with the 20,000-row export, not with the delta.
    cut = first_rows(DATA / "leads.csv", 3000, tmp_path / "leads.csv")
    with pytest.raises(FileNotReadyError, match="previous full export had 20,000"):
        extract_source(conn, run_id, "leads", cut)


def test_accept_smaller_takes_a_genuinely_smaller_export_as_the_new_reference(conn, run_id, tmp_path):
    extract_source(conn, run_id, "leads", DATA / "leads.csv")
    smaller = first_rows(DATA / "leads.csv", 5000, tmp_path / "leads.csv")
    extract_source(conn, run_id, "leads", smaller, DeliveryPolicy(accept_smaller=frozenset({"leads"})))
    assert source_files(conn) == [(20000, False), (5000, False)]


def test_threshold_comes_from_config(settings):
    policy = DeliveryPolicy.from_settings(settings, ["leads"])
    assert (policy.min_row_ratio, policy.delta) == (0.5, frozenset({"leads"}))


def test_an_unknown_source_in_a_declaration_is_rejected(conn, run_id):
    with pytest.raises(FileRejectedError, match=r"unknown source\(s\) \['lead'\]"):
        extract_all(conn, run_id, DATA, SOURCES, DeliveryPolicy(delta=frozenset({"lead"})))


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


def test_cli_refuses_a_truncated_export_and_accepts_it_declared_as_delta(cli_env, data_copy, capsys):
    """End to end: the full run refuses a cut-off leads.csv; with --delta leads it loads it."""
    assert cli.main(["run", "--source-dir", str(data_copy), "--as-of", "2026-11-20"]) == 0
    first_rows(DATA / "leads.csv", 100, data_copy / "leads.csv")
    args = ["run", "--source-dir", str(data_copy), "--as-of", "2026-11-20"]

    assert cli.main(args) == 1
    with psycopg.connect(cli_env) as c:
        error = c.execute("SELECT error FROM ops.pipeline_run ORDER BY started_at DESC LIMIT 1").fetchone()[0]
        assert "FileNotReadyError" in error and "100 rows" in error
        assert c.execute("SELECT count(*) FROM dw.fact_lead").fetchone()[0] == 20000  # untouched

    assert cli.main([*args, "--delta", "leads"]) == 0  # the same file, declared as a delta
    with psycopg.connect(cli_env) as c:
        assert c.execute("SELECT count(*) FROM dw.fact_lead").fetchone()[0] == 20000  # 100 unchanged rows
        assert c.execute("SELECT bool_or(is_delta) FROM ops.source_file").fetchone()[0]
