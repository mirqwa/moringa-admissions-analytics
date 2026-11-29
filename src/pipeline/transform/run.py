"""Transform step: newest raw batch -> staging tables + ops.rejects (database side).

The cleaning logic is in transform/staging.py (pure Python). This module only
reads raw, calls it, validates the result with pandera, and writes staging and
rejects in ONE transaction: staging is either fully rebuilt or left as it was.
"""

from __future__ import annotations

import time
import uuid
from datetime import date
from typing import Any

import psycopg
from psycopg import sql
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from pipeline.logging_utils import get_logger
from pipeline.runs import StepRecord, record_step, utcnow
from pipeline.schemas import validate_staging
from pipeline.transform.aliases import load_aliases
from pipeline.transform.currency import FxRates
from pipeline.transform.staging import SOURCES, Context, StagingResult, build_staging, unique_rejects

log = get_logger("pipeline.transform")

# Staging table -> columns, in the order they are written.
STAGING_COLUMNS: dict[str, list[str]] = {
    "intakes": ["intake_code", "start_date", "_row_num"],
    "programs": ["program_code", "program_name", "fee_kes", "valid_from", "valid_to", "_row_num"],
    "persons": [
        "person_hash",
        "identity_basis",
        "email",
        "phone",
        "full_name",
        "first_lead_date",
        "latest_program_code",
    ],
    "campaigns": ["campaign_name", "channel", "channel_type", "program_code"],
    "leads": [
        "lead_id",
        "person_hash",
        "program_code",
        "campaign_name",
        "campaign_month",
        "intake_code",
        "created_date",
        "updated_at",
        "is_first_touch",
        "is_latest",
        "_row_num",
    ],
    "applications": [
        "application_id",
        "person_hash",
        "lead_id",
        "has_matching_lead",
        "program_code",
        "intake_code",
        "status",
        "applied_date",
        "decision_date",
        "_row_num",
    ],
    "payments": [
        "transaction_id",
        "application_id",
        "payment_type",
        "amount_orig",
        "currency",
        "fx_rate",
        "amount_kes",
        "payment_date",
        "_row_num",
    ],
    "campaign_spend": [
        "campaign_name",
        "month",
        "spend_orig",
        "currency",
        "fx_rate",
        "spend_kes",
        "_row_num",
    ],
}


class TransformError(RuntimeError):
    pass


# Natural key of each source. The current state of a source is, for every key,
# the rows of the NEWEST file version that contains that key. A full snapshot
# replaces everything; a delta file with only new or changed rows replaces just
# those keys. (Rows deleted from a later snapshot are not removed: the extracts
# do not say whether a file is a snapshot or a delta. Documented limitation.)
SOURCE_KEYS: dict[str, tuple[str, ...]] = {
    "intakes": ("intake",),
    "program_fees": ("program", "effective_from"),
    "leads": ("lead_id",),
    "applications": ("application_id",),
    "payments": (
        "transaction_id",
    ),  # all copies from the newest version are kept: duplicates are detected later
    "campaigns": ("campaign", "month"),
}


def current_raw(conn: psycopg.Connection) -> dict[str, list[dict[str, Any]]]:
    """Current state of every source, assembled from all loaded file versions.

    Each row keeps _row_num, _source_file and _file_hash so a reject can point
    at the exact file version and row it came from.
    """
    raw: dict[str, list[dict[str, Any]]] = {}
    for source in SOURCES:
        keys = sql.SQL(", ").join(map(sql.Identifier, SOURCE_KEYS[source]))
        query = sql.SQL(
            """
            WITH batch AS (
                SELECT r.*, f.last_seen_at AS _delivered_at  -- most recently DELIVERED version wins
                FROM raw.{table} r
                JOIN ops.source_file f ON f.source_name = %(source)s AND f.file_hash = r._file_hash
            ),
            newest AS (
                SELECT {keys}, max(_delivered_at) AS _delivered_at FROM batch GROUP BY {keys}
            )
            SELECT batch.* FROM batch JOIN newest USING ({keys}, _delivered_at)
            ORDER BY batch._delivered_at, batch._row_num
            """
        ).format(table=sql.Identifier(source), keys=keys)
        rows = conn.cursor(row_factory=dict_row).execute(query, {"source": source}).fetchall()
        if not rows:
            raise TransformError(f"no raw data for {source!r}: run the extract step first")
        raw[source] = [
            {
                k: v
                for k, v in r.items()
                if k in ("_row_num", "_source_file", "_file_hash") or not k.startswith("_")
            }
            for r in rows
        ]
    return raw


def write_staging(conn: psycopg.Connection, run_id: uuid.UUID, result: StagingResult) -> None:
    with conn.transaction():
        conn.execute(
            sql.SQL("TRUNCATE {}").format(
                sql.SQL(", ").join(sql.Identifier("staging", t) for t in STAGING_COLUMNS)
            )
        )
        for table, columns in STAGING_COLUMNS.items():
            stmt = sql.SQL("COPY staging.{} ({}) FROM STDIN").format(
                sql.Identifier(table), sql.SQL(", ").join(map(sql.Identifier, columns))
            )
            with conn.cursor() as cur, cur.copy(stmt) as copy:
                for row in result.tables[table]:
                    copy.write_row([row[c] for c in columns])

        conn.execute("DELETE FROM ops.rejects WHERE run_id = %s", (run_id,))  # re-running a step replaces
        with conn.cursor() as cur:
            cur.executemany(
                """
                INSERT INTO ops.rejects
                    (run_id, source_file, file_hash, source_row_num, reason_code, details, raw_record)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                """,
                [
                    (
                        run_id,
                        r.file_name,
                        r.file_hash,
                        r.row_num,
                        r.reason_code,
                        Jsonb({"message": r.message, **r.extra}),
                        Jsonb(r.raw),
                    )
                    for r in unique_rejects(result.rejects)
                ],
            )


def run_transform(
    conn: psycopg.Connection, run_id: uuid.UUID, as_of: date, hmac_key: str | None
) -> StagingResult:
    if not hmac_key:
        raise TransformError("PII_HMAC_KEY is not set: it is needed to pseudonymise people")
    started, t0 = utcnow(), time.perf_counter()

    raw = current_raw(conn)
    suppressed = frozenset(r[0] for r in conn.execute("SELECT person_hash FROM ops.erasure_suppression"))
    ctx = Context(as_of, load_aliases(), FxRates.load(), hmac_key, suppressed)

    result = build_staging(raw, ctx)  # raises ReconciliationError if any row is unaccounted for
    validate_staging(result.tables)  # raises StagingValidationError on a transform bug
    write_staging(conn, run_id, result)

    for source, counts in result.reconciliation.items():
        record_step(
            conn,
            run_id,
            StepRecord(
                f"transform.{source}",
                "succeeded",
                started,
                rows_in=counts["raw"],
                rows_out=counts["staged"],
                rows_rejected=counts["quarantined"],
                details={**counts, "files": sorted({r["_source_file"] for r in raw[source]})},
            ),
        )
        log.info(
            "transformed",
            step=f"transform.{source}",
            rows_in=counts["raw"],
            rows_out=counts["staged"],
            merged=counts["merged"],
            quarantined=counts["quarantined"],
            suppressed=counts["suppressed"],
        )
    log.info(
        "staging_written",
        tables={t: len(rows) for t, rows in result.tables.items()},
        rejects=len(unique_rejects(result.rejects)),
        duration_ms=round((time.perf_counter() - t0) * 1000),
    )
    return result
