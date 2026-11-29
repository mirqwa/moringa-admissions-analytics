"""Build a performance database with >= 1M rows in the largest fact table (Task 1.3).

    make perf-db                                     # a separate PostgreSQL for the test (port 5434)
    python scripts/generate_scale_data.py            # moringa_perf, 50 copies -> 1,000,000 leads
    python scripts/generate_scale_data.py --copies 100 --database moringa_perf_2m

The data goes to its own PostgreSQL instance (compose service `db-perf`, profile
"perf", same image and settings as `db`): a 1.5 GB test database must not fill
the development database's disk or compete with it while it is being timed.

How the data is made (seeded and repeatable, no random numbers needed):
1. A new database is created on the perf instance (dropped first if it exists)
   and migrated.
2. The real pipeline runs once on the real source files, so the warehouse holds
   the cleaned data: 20,000 lead records, 18,400 people, their applications and
   payments, with all the real messiness already resolved.
3. That warehouse is copied (copies - 1) more times IN SQL. Copy k gets new
   person keys (old key + k * 10,000,000), new person hashes (SHA-256 of the
   old hash and k) and suffixed business keys ('L00001' -> 'L00001-k'). Every
   copy keeps the dates, programs, intakes and campaigns of the original, so
   the distributions (conversion rates, durations, the program-fee change, the
   duplicate-lead rate) stay exactly those of the real data, 50 times larger.
4. Campaign spend has one row per campaign and month, so it cannot be copied:
   each amount is multiplied by `copies` instead, so cost per lead keeps its
   real value.
5. The marts are refreshed and the tables analysed, as after a weekly run.

Not copied: contact details (pii.person_contact) and the raw/staging layers;
no query in the performance test reads them.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import date

import psycopg
from psycopg import sql

from pipeline.config import load_settings
from pipeline.logging_utils import configure_logging
from pipeline.migrate import migrate
from pipeline.orchestrate import execute_run
from pipeline.publish import MARTS

KEY_STRIDE = 10_000_000  # person_key offset per copy; real keys are far below it

COPY_SQL = {
    "dw.dim_person": """
        INSERT INTO dw.dim_person (person_key, person_hash, identity_basis, first_lead_date,
                                   latest_program_code, is_erased, created_at, updated_at)
        OVERRIDING SYSTEM VALUE
        SELECT p.person_key + k * %(stride)s,
               encode(sha256(convert_to(p.person_hash || ':' || k, 'UTF8')), 'hex'),
               p.identity_basis, p.first_lead_date, p.latest_program_code, p.is_erased,
               p.created_at, p.updated_at
        FROM dw.dim_person p CROSS JOIN generate_series(1, %(extra)s) AS k
        WHERE p.person_key < %(stride)s""",
    "dw.fact_lead": """
        INSERT INTO dw.fact_lead (lead_id, person_key, program_key, campaign_key, intake_key,
                                  created_date_key, updated_at, is_first_touch, is_latest, _run_id)
        SELECT l.lead_id || '-' || k, l.person_key + k * %(stride)s, l.program_key, l.campaign_key,
               l.intake_key, l.created_date_key, l.updated_at, l.is_first_touch, l.is_latest, l._run_id
        FROM dw.fact_lead l CROSS JOIN generate_series(1, %(extra)s) AS k
        WHERE l.person_key < %(stride)s
        ORDER BY l.created_date_key""",
    "dw.fact_application": """
        INSERT INTO dw.fact_application (application_id, person_key, program_key, intake_key, lead_id,
                                         has_matching_lead, status, applied_date_key, decision_date_key,
                                         _run_id)
        SELECT a.application_id || '-' || k, a.person_key + k * %(stride)s, a.program_key, a.intake_key,
               a.lead_id || '-' || k, a.has_matching_lead, a.status, a.applied_date_key,
               a.decision_date_key, a._run_id
        FROM dw.fact_application a CROSS JOIN generate_series(1, %(extra)s) AS k
        WHERE a.person_key < %(stride)s
        ORDER BY a.applied_date_key""",
    # In payment-date order, as a real append-only payments feed arrives (keeps the BRIN index useful).
    "dw.fact_payment": """
        INSERT INTO dw.fact_payment (transaction_id, application_id, person_key, program_key, intake_key,
                                     payment_date_key, payment_type, amount_orig, currency, fx_rate,
                                     amount_kes, _run_id)
        SELECT p.transaction_id || '-' || k, p.application_id || '-' || k, p.person_key + k * %(stride)s,
               p.program_key, p.intake_key, p.payment_date_key, p.payment_type, p.amount_orig, p.currency,
               p.fx_rate, p.amount_kes, p._run_id
        FROM dw.fact_payment p CROSS JOIN generate_series(1, %(extra)s) AS k
        WHERE p.person_key < %(stride)s
        ORDER BY p.payment_date_key""",
}

SCALE_SPEND_SQL = """
    UPDATE dw.fact_campaign_spend
    SET spend_orig = spend_orig * %(copies)s,
        spend_kes  = round(spend_orig * %(copies)s * fx_rate, 2)"""

TABLES = ("dw.dim_person", "dw.fact_lead", "dw.fact_application", "dw.fact_payment", "dw.fact_campaign_spend")


def recreate_database(admin_conninfo: str, name: str) -> None:
    with psycopg.connect(admin_conninfo, autocommit=True) as conn:
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))


def step(label: str):
    print(f"  {label} ...", end="", flush=True)
    return time.perf_counter()


def done(t0: float, extra: str = "") -> None:
    print(f" {time.perf_counter() - t0:6.1f} s {extra}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--database", default="moringa_perf")
    parser.add_argument("--copies", type=int, default=50, help="total copies of the real data (default 50)")
    parser.add_argument("--as-of", type=date.fromisoformat, default=None)
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PERF_POSTGRES_PORT", 5434)),
        help="port of the perf PostgreSQL instance (default $PERF_POSTGRES_PORT or 5434)",
    )
    args = parser.parse_args(argv)

    os.environ["POSTGRES_PORT"] = str(args.port)  # real environment variables win over .env
    settings = load_settings()
    configure_logging(os.environ.get("LOG_LEVEL", "WARNING"))  # the pipeline's own log lines are not needed
    if args.database == settings.db.name:
        parser.error(f"refusing to overwrite the configured database {settings.db.name!r}")
    if args.copies < 1:
        parser.error("--copies must be at least 1")
    conninfo = settings.db.conninfo(database=args.database)
    params = {"stride": KEY_STRIDE, "extra": args.copies - 1, "copies": args.copies}
    started = time.perf_counter()

    print(f"Building {args.database} on port {args.port} with {args.copies} copies of the real data")
    t0 = step("create and migrate")
    recreate_database(settings.db.conninfo(), args.database)
    migrate(conninfo)
    done(t0)

    with psycopg.connect(conninfo, autocommit=True) as conn:
        t0 = step("real pipeline run")
        outcome = execute_run(
            conn,
            as_of=args.as_of or settings.as_of_date or date.today(),
            source_dir=settings.data_dir,
            sources=settings.pipeline["sources"],
            hmac_key=settings.pii_hmac_key,
            triggered_by="manual",
            webhook_url=None,
        )
        if not outcome.succeeded:
            print(f"\nthe pipeline run failed: {outcome.error}", file=sys.stderr)
            return 1
        done(t0)

        with conn.transaction():
            for table, statement in COPY_SQL.items():
                t0 = step(f"copy {table}")
                rows = conn.execute(statement, params).rowcount
                done(t0, f"+{rows:,} rows")
            t0 = step("scale campaign spend")
            conn.execute(SCALE_SPEND_SQL, params)
            done(t0)

        t0 = step("vacuum analyze")
        for table in TABLES:
            conn.execute(sql.SQL("VACUUM ANALYZE {}").format(sql.SQL(table)))
        done(t0)

        # Not CONCURRENTLY here: nobody reads this database yet, and the plain refresh is faster.
        marts = {}
        for mart in MARTS:
            t0 = step(f"refresh mart.{mart}")
            name = sql.Identifier(mart)
            conn.execute(sql.SQL("REFRESH MATERIALIZED VIEW mart.{}").format(name))
            conn.execute(sql.SQL("VACUUM ANALYZE mart.{}").format(name))
            marts[mart] = conn.execute(sql.SQL("SELECT count(*) FROM mart.{}").format(name)).fetchone()[0]
            done(t0)

        print("\nRows:")
        for table in TABLES:
            count = conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.SQL(table))).fetchone()[0]
            print(f"  {table:<26} {count:>12,}")
        for mart, count in marts.items():
            print(f"  mart.{mart:<21} {count:>12,}")
        size = conn.execute("SELECT pg_size_pretty(pg_database_size(current_database()))").fetchone()[0]
        print(f"\nDatabase size {size}; total {time.perf_counter() - started:.0f} s")
    return 0


if __name__ == "__main__":
    sys.exit(main())
