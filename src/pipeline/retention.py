"""Retention: what the pipeline keeps, and for how long (config/pipeline.yaml, `retention`).

Run after a successful publish (housekeeping): it only removes what no current result needs.

Raw file versions (raw.* and their ops.source_file record), removed WHOLE, only when
  - none of their rows is current (current = the most recently delivered version of each key,
    exactly as transform.run.current_raw reads it),
  - they were last delivered more than `raw_superseded_days` ago, and
  - they are not the newest full export of the source (the reference for the size check).
  Whole versions, never single rows: if a removed version is ever delivered again, extract no
  longer knows its hash, so it loads it as new and it becomes current again, exactly as a re-sent
  version does today. Removing only some of a version's rows would break that.

Rejects (ops.rejects) older than `rejects_days`, except the latest run's: every run writes its
  rejects again, so old copies are only history, and they contain raw records (personal data).

A window of null keeps everything. Older states remain in the backups (scripts/backup/).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import psycopg
from psycopg import sql

from pipeline.logging_utils import get_logger
from pipeline.transform.run import SOURCE_KEYS, SOURCES

log = get_logger("pipeline.retention")


@dataclass
class RetentionResult:
    raw_files: dict[str, int] = field(default_factory=dict)  # file versions removed per source
    raw_rows: dict[str, int] = field(default_factory=dict)
    rejects: int = 0

    def as_details(self) -> dict[str, Any]:
        return {"raw_files": self.raw_files, "raw_rows": self.raw_rows, "rejects": self.rejects}


def removable_raw_versions(conn: psycopg.Connection, source: str, older_than_days: int) -> list[str]:
    """File hashes of the source's versions that retention may remove (see the module docstring)."""
    keys = sql.SQL(", ").join(map(sql.Identifier, SOURCE_KEYS[source]))
    query = sql.SQL(
        """
        WITH batch AS (            -- the same rule as current_raw: newest DELIVERED version wins
            SELECT r._file_hash, {keys}, f.last_seen_at AS _delivered_at
            FROM raw.{table} r
            JOIN ops.source_file f ON f.source_name = %(source)s AND f.file_hash = r._file_hash
        ),
        newest AS (
            SELECT {keys}, max(_delivered_at) AS _delivered_at FROM batch GROUP BY {keys}
        ),
        current_versions AS (
            SELECT DISTINCT batch._file_hash FROM batch JOIN newest USING ({keys}, _delivered_at)
        ),
        newest_full AS (
            SELECT file_hash FROM ops.source_file
            WHERE source_name = %(source)s AND NOT is_delta
            ORDER BY last_seen_at DESC LIMIT 1
        )
        SELECT f.file_hash FROM ops.source_file f
        WHERE f.source_name = %(source)s
          AND f.last_seen_at < now() - make_interval(days => %(days)s)
          AND f.file_hash NOT IN (SELECT _file_hash FROM current_versions)
          AND f.file_hash NOT IN (SELECT file_hash FROM newest_full)
        ORDER BY f.last_seen_at
        """
    ).format(table=sql.Identifier(source), keys=keys)
    return [r[0] for r in conn.execute(query, {"source": source, "days": older_than_days})]


def apply_retention(conn: psycopg.Connection, settings: dict[str, Any] | None) -> RetentionResult:
    """Remove what the retention settings allow, in one transaction. Returns what was removed."""
    settings = settings or {}
    raw_days, rejects_days = settings.get("raw_superseded_days"), settings.get("rejects_days")
    result = RetentionResult()
    with conn.transaction():
        if raw_days is not None:
            for source in SOURCES:
                hashes = removable_raw_versions(conn, source, int(raw_days))
                if not hashes:
                    continue
                deleted = conn.execute(
                    sql.SQL("DELETE FROM raw.{} WHERE _file_hash = ANY(%s)").format(sql.Identifier(source)),
                    (hashes,),
                ).rowcount
                conn.execute(
                    "DELETE FROM ops.source_file WHERE source_name = %s AND file_hash = ANY(%s)",
                    (source, hashes),
                )
                result.raw_files[source], result.raw_rows[source] = len(hashes), deleted
        if rejects_days is not None:
            result.rejects = conn.execute(
                """DELETE FROM ops.rejects
                   WHERE created_at < now() - make_interval(days => %s)
                     AND run_id <> (SELECT run_id FROM ops.rejects ORDER BY created_at DESC LIMIT 1)""",
                (int(rejects_days),),
            ).rowcount
    log.info("retention_applied", **result.as_details())
    return result
