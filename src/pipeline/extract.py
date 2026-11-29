"""Extract: copy each source file into its raw table exactly as received.

For each configured source:
1. Hash the file (SHA-256). If this exact version is already in
   ops.source_file, skip it: re-running on unchanged files loads nothing.
2. Check the header against the raw table's columns. The raw DDL is the single
   definition of what each file must contain; a missing, extra or renamed
   column stops the load with a clear error.
3. Read every value as text (csv module: no type inference, no trimming) and
   COPY the rows into raw.<source> with lineage columns, then register the
   file in ops.source_file, in one transaction per file. A file is either
   fully loaded or not loaded at all.
"""

from __future__ import annotations

import csv
import hashlib
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql

from pipeline.logging_utils import get_logger
from pipeline.runs import StepRecord, record_step, utcnow

log = get_logger("pipeline.extract")


class ExtractError(RuntimeError):
    """A source file cannot be loaded faithfully (missing, wrong header, malformed row)."""


@dataclass(frozen=True)
class ExtractResult:
    source: str
    file_name: str
    file_hash: str
    rows: int
    skipped: bool  # True when this exact file version was loaded before


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def expected_columns(conn: psycopg.Connection, source: str) -> list[str]:
    """Source columns of raw.<source>, in table order (lineage columns start with '_')."""
    rows = conn.execute(
        """
        SELECT column_name FROM information_schema.columns
        WHERE table_schema = 'raw' AND table_name = %s AND left(column_name, 1) <> '_'
        ORDER BY ordinal_position
        """,
        (source,),
    ).fetchall()
    if not rows:
        raise ExtractError(f"no raw table for source {source!r} (expected raw.{source})")
    return [r[0] for r in rows]


def read_csv_as_text(path: Path, expected: list[str]) -> tuple[list[str], list[list[str]]]:
    """Return (header, rows). Every value stays exactly as written in the file."""
    # utf-8-sig drops a byte-order mark if a spreadsheet tool added one.
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh)
        header = next(reader, None)
        if header is None:
            raise ExtractError(f"{path.name}: file is empty (no header)")
        if len(set(header)) != len(header):
            raise ExtractError(f"{path.name}: duplicate column names in header {header}")
        missing, extra = set(expected) - set(header), set(header) - set(expected)
        if missing or extra:
            raise ExtractError(
                f"{path.name}: header does not match raw table. "
                f"Missing: {sorted(missing) or 'none'}; unexpected: {sorted(extra) or 'none'}"
            )
        rows = []
        for row in reader:
            if len(row) != len(header):
                # reader.line_num is the physical line, header = line 1.
                raise ExtractError(
                    f"{path.name}: line {reader.line_num} has {len(row)} fields, header has {len(header)}"
                )
            rows.append(row)
    return header, rows


def extract_source(conn: psycopg.Connection, run_id: uuid.UUID, source: str, path: Path) -> ExtractResult:
    if not path.is_file():
        raise ExtractError(f"source file for {source!r} not found: {path}")

    file_hash = file_sha256(path)
    # Known version: its rows are already in raw. Record the delivery anyway, so a
    # re-sent older version becomes current again (see 090_source_file_last_seen.sql).
    already = conn.execute(
        """UPDATE ops.source_file SET last_seen_at = clock_timestamp(), last_seen_run_id = %s
           WHERE source_name = %s AND file_hash = %s RETURNING 1""",
        (run_id, source, file_hash),
    ).fetchone()
    if already:
        return ExtractResult(source, path.name, file_hash, 0, skipped=True)

    header, rows = read_csv_as_text(path, expected_columns(conn, source))
    columns = [*header, "_run_id", "_source_file", "_file_hash", "_row_num"]
    copy_stmt = sql.SQL("COPY raw.{} ({}) FROM STDIN").format(
        sql.Identifier(source), sql.SQL(", ").join(map(sql.Identifier, columns))
    )

    with conn.transaction():
        with conn.cursor() as cur, cur.copy(copy_stmt) as copy:
            for row_num, row in enumerate(rows, start=1):
                copy.write_row([*row, run_id, path.name, file_hash, row_num])
        conn.execute(
            """
            INSERT INTO ops.source_file
                (source_name, file_hash, file_name, row_count, run_id, last_seen_run_id)
            VALUES (%s, %s, %s, %s, %s, %s)
            """,
            (source, file_hash, path.name, len(rows), run_id, run_id),
        )
    return ExtractResult(source, path.name, file_hash, len(rows), skipped=False)


def extract_all(
    conn: psycopg.Connection, run_id: uuid.UUID, source_dir: Path, sources: Mapping[str, str]
) -> list[ExtractResult]:
    """Extract every configured source. `sources` maps source name -> file name."""
    results = []
    for source, file_name in sources.items():
        started, t0 = utcnow(), time.perf_counter()
        step = f"extract.{source}"
        try:
            result = extract_source(conn, run_id, source, source_dir / file_name)
        except Exception as exc:
            record_step(conn, run_id, StepRecord(step, "failed", started, details={"error": str(exc)}))
            log.error("extract_failed", step=step, file=file_name, error=str(exc))
            raise
        status = "skipped" if result.skipped else "succeeded"
        record_step(
            conn,
            run_id,
            StepRecord(
                step,
                status,
                started,
                rows_in=result.rows,
                rows_out=result.rows,
                rows_rejected=0,
                details={"file": result.file_name, "file_hash": result.file_hash},
            ),
        )
        log.info(
            "extract_skipped_unchanged" if result.skipped else "extracted",
            step=step,
            file=result.file_name,
            file_hash=result.file_hash[:12],
            rows_in=result.rows,
            rows_out=result.rows,
            duration_ms=round((time.perf_counter() - t0) * 1000),
        )
        results.append(result)
    return results
