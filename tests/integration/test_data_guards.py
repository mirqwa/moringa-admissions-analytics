"""Guards against problems that are not in today's files (migration 140, quality.py, load.py).

Each test makes a real pipeline run on a copy of the source files with one realistic new
problem, and checks that it surfaces the way it should: critical problems stop the run and
leave the warehouse unchanged; warnings publish, but are recorded and alerted.
"""

from __future__ import annotations

import csv
import io
import shutil
from datetime import date
from pathlib import Path

import psycopg
import pytest

from pipeline.extract import DeliveryPolicy
from pipeline.migrate import migrate
from pipeline.orchestrate import execute_run
from pipeline.quality import run_checks
from tests.conftest import AS_OF, DATA_DIR, HMAC_KEY, SOURCES


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


def run(conn, source_dir: Path, **kwargs):
    kwargs.setdefault("as_of", AS_OF)
    return execute_run(
        conn, source_dir=source_dir, sources=SOURCES, hmac_key=HMAC_KEY, triggered_by="test", **kwargs
    )


def check(conn, run_id, name):
    return conn.execute(
        "SELECT severity, passed, observed FROM ops.dq_result WHERE run_id = %s AND check_name = %s",
        (run_id, name),
    ).fetchone()


def fingerprint(conn):
    return conn.execute(
        """SELECT (SELECT count(*) FROM dw.fact_payment), (SELECT sum(amount_kes) FROM dw.fact_payment),
                  (SELECT count(*) FROM dw.fact_application),
                  (SELECT max(_updated_at) FROM dw.fact_application)"""
    ).fetchone()


def edit_csv(path: Path, change) -> None:
    """Rewrite a source file after `change(rows)` (rows[0] is the header)."""
    rows = list(csv.reader(io.StringIO(path.read_text(encoding="utf-8-sig"))))
    change(rows)
    with path.open("w", newline="") as fh:
        csv.writer(fh, lineterminator="\n").writerows(rows)


@pytest.fixture
def warehouse(empty_db, tmp_path):
    """A warehouse after one good run, plus a private copy of the source files to damage."""
    migrate(empty_db)
    data = tmp_path / "data"
    shutil.copytree(DATA_DIR, data)
    with psycopg.connect(empty_db, autocommit=True) as conn:
        assert run(conn, data).succeeded
        yield conn, data


# ----------------------------------------------------------------------------- critical


def test_conflicting_copies_of_a_payment_stop_the_run(warehouse):
    """Same transaction ID, different amount: Finance's export contradicts itself."""
    conn, data = warehouse
    before = fingerprint(conn)

    def change(rows):
        txn_col, amount_col = rows[0].index("transaction_id"), rows[0].index("amount")
        copies = [r for r in rows[1:] if r[txn_col] == "T-81357"]
        assert len(copies) == 2  # an exact duplicate today
        copies[1][amount_col] = "45000"  # now the copies disagree

    edit_csv(data / "payments.csv", change)
    outcome = run(conn, data)

    assert not outcome.succeeded and "integrity.conflicting_transactions" in outcome.error
    assert check(conn, outcome.run_id, "integrity.conflicting_transactions") == ("critical", False, 2)
    assert fingerprint(conn) == before  # rolled back: last week's figures stay published


def test_applications_for_an_intake_missing_from_intakes_csv_stop_the_run(warehouse):
    """Admissions opens a new intake before the reference table lists it."""
    conn, data = warehouse
    before = fingerprint(conn)
    edit_csv(data / "applications.csv", lambda rows: rows[1].__setitem__(rows[0].index("intake"), "2027-03"))
    outcome = run(conn, data)

    assert not outcome.succeeded and "integrity.unknown_intake" in outcome.error
    assert check(conn, outcome.run_id, "integrity.unknown_intake") == ("critical", False, 1)
    assert fingerprint(conn) == before


# ----------------------------------------------------------------------------- warnings


def test_a_status_moving_back_a_stage_is_published_but_flagged(warehouse):
    conn, data = warehouse
    app_id = one(conn, "SELECT min(application_id) FROM dw.fact_application WHERE status = 'enrolled'")

    def to_applied(rows):
        h = rows[0]
        row = next(r for r in rows[1:] if r[h.index("application_id")] == app_id)
        row[h.index("status")], row[h.index("decision_date")] = "Applied", ""  # undecided again

    edit_csv(data / "applications.csv", to_applied)
    outcome = run(conn, data)

    assert outcome.succeeded  # a warning: the run publishes, the check records it
    assert check(conn, outcome.run_id, "sanity.status_regression") == ("warning", False, 1)
    row = conn.execute(
        "SELECT status, previous_status FROM dw.fact_application WHERE application_id = %s", (app_id,)
    ).fetchone()
    assert row == ("applied", "enrolled")  # the audit trail of the change

    # The source is corrected: moving forward again is not a regression.
    shutil.copy(DATA_DIR / "applications.csv", data / "applications.csv")
    outcome = run(conn, data)
    assert outcome.succeeded
    assert check(conn, outcome.run_id, "sanity.status_regression") == ("warning", True, 0)


def test_a_refund_larger_than_the_payments_is_flagged(warehouse):
    """A refund with nothing paid before it would make the application's collected amount negative."""
    conn, _ = warehouse
    app = conn.execute(
        """SELECT application_id, person_key, program_key, intake_key, _run_id FROM dw.fact_application a
           WHERE NOT EXISTS (SELECT 1 FROM dw.fact_payment p WHERE p.application_id = a.application_id)
           ORDER BY application_id LIMIT 1"""
    ).fetchone()
    with conn.transaction():
        conn.execute(
            """INSERT INTO dw.fact_payment (transaction_id, application_id, person_key, program_key,
                   intake_key, payment_date_key, payment_type, amount_orig, currency, fx_rate,
                   amount_kes, _run_id)
               VALUES ('T-TEST-1', %s, %s, %s, %s, 20261101, 'refund', -5000, 'KES', 1, -5000, %s)""",
            app,
        )
        result = next(
            r for r in run_checks(conn, app[4], AS_OF) if r.name == "sanity.refund_exceeds_payments"
        )
        assert (result.severity, result.passed, result.observed) == ("warning", False, 1)
        raise psycopg.Rollback()  # leave the warehouse as it was
    assert one(conn, "SELECT count(*) FROM dw.fact_payment WHERE transaction_id = 'T-TEST-1'") == 0


# ----------------------------------------------------------------------------- calendar


def test_dates_beyond_the_seeded_calendar_do_not_block_the_load(warehouse):
    """dim_date was seeded to 2027-12-31; a lead from January 2028 must still load."""
    conn, data = warehouse
    assert one(conn, "SELECT max(full_date) FROM dw.dim_date") == date(2027, 12, 31)
    (data / "leads.csv").write_text(
        "lead_id,email,phone,full_name,program_interest,campaign,source,created_date,updated_at\n"
        "L-99999,new.year@mailbox.example,0799000000,New Year,Data Science,,Organic,"
        "2028-01-05,2028-01-05 12:00:00\n"
    )
    outcome = run(
        conn,
        data,
        as_of=date(2028, 1, 10),
        steps=("extract", "transform", "load"),  # the checks would rightly call 2026 payments stale
        delivery=DeliveryPolicy(delta=frozenset({"leads"})),
    )

    assert outcome.succeeded, outcome.error
    assert one(conn, "SELECT created_date_key FROM dw.fact_lead WHERE lead_id = 'L-99999'") == 20280105
    assert one(conn, "SELECT count(*) FROM dw.dim_date WHERE full_date > '2027-12-31'") >= 5
    assert one(conn, "SELECT dw.extend_calendar('2026-01-01', '2026-12-31')") == 0  # existing days untouched
