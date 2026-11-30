"""Least privilege (migration 150): the services run without superuser rights, and it still works.

The dashboard's login (bi_web) can read nothing by itself, only through bi_viewer / bi_finance;
the pipeline's login (bi_etl) owns the product's objects through bi_owner and can run the whole
pipeline, but is not a superuser. Test logins have their own names, so running the tests never
changes the passwords of the logins a local stack uses.
"""

from __future__ import annotations

import re

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from pipeline.migrate import MigrationError, ensure_airflow_database, ensure_login_roles, migrate
from pipeline.orchestrate import execute_run
from tests.conftest import AS_OF, DATA_DIR, HMAC_KEY, SOURCES, temporary_database
from tests.integration.test_webapp import REVENUE, USER_ENV, call, signed_in
from webapp import data_access as da
from webapp.app import create_app

WEB, ETL = ("bi_web_test", "web-test-pw"), ("bi_etl_test", "etl-test-pw")
SCHEMAS = ("raw", "staging", "dw", "mart", "ops", "pii")


def one(conn, query, *params):
    return conn.execute(query, params).fetchone()[0]


@pytest.fixture(scope="module")
def db(settings, admin_conninfo):
    """A migrated database and the two test logins; yields the superuser's conninfo."""
    with temporary_database(settings, admin_conninfo) as conninfo:
        migrate(conninfo)
        assert ensure_login_roles(conninfo, web=WEB, pipeline=ETL) == [WEB[0], ETL[0]]
        yield conninfo


def as_login(conninfo: str, login: tuple[str, str]) -> str:
    return make_conninfo(conninfo, user=login[0], password=login[1])


def test_every_product_object_belongs_to_bi_owner_but_not_the_schemas(db):
    with psycopg.connect(db) as conn:
        foreign = conn.execute(
            """SELECT c.oid::regclass::text, pg_get_userbyid(c.relowner) FROM pg_class c
               JOIN pg_namespace s ON s.oid = c.relnamespace
               WHERE s.nspname = ANY(%s) AND c.relkind IN ('r', 'p', 'v', 'm')
                 AND pg_get_userbyid(c.relowner) <> 'bi_owner'""",
            (list(SCHEMAS),),
        ).fetchall()
        assert foreign == [("ops.schema_migrations", conn.info.user)]  # the migration log stays put
        functions = conn.execute(
            """SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace s ON s.oid = p.pronamespace
               WHERE s.nspname = ANY(%s) AND pg_get_userbyid(p.proowner) <> 'bi_owner'""",
            (list(SCHEMAS),),
        ).fetchall()
        assert functions == [("ops.claim_ownership()",)]
        owners = {
            r[0]
            for r in conn.execute(
                "SELECT pg_get_userbyid(nspowner) FROM pg_namespace WHERE nspname = ANY(%s)", (list(SCHEMAS),)
            )
        }
        assert owners == {conn.info.user}  # a schema's owner could drop anything in it


def test_the_logins_are_not_superusers(db):
    with psycopg.connect(db) as conn:
        rows = conn.execute(
            """SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolinherit, rolcanlogin
               FROM pg_roles WHERE rolname = ANY(%s) ORDER BY rolname""",
            ([WEB[0], ETL[0], "bi_owner"],),
        ).fetchall()
        assert rows == [
            ("bi_etl_test", False, False, False, True, True),
            ("bi_owner", False, False, False, True, False),
            ("bi_web_test", False, False, False, False, True),  # NOINHERIT: nothing of its own
        ]


def test_the_web_login_reads_nothing_until_it_takes_a_viewer_or_finance_role(db):
    with psycopg.connect(as_login(db, WEB)) as conn:
        with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
            conn.execute("SELECT count(*) FROM mart.mart_funnel")
        with conn.transaction():
            conn.execute("SET LOCAL ROLE bi_viewer")
            assert one(conn, "SELECT count(*) FROM mart.mart_funnel") == 0  # readable (empty here)
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute("SELECT count(*) FROM mart.mart_revenue")
        with conn.transaction():
            conn.execute("SET LOCAL ROLE bi_finance")
            one(conn, "SELECT count(*) FROM mart.mart_revenue")
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute("SELECT count(*) FROM pii.person_contact")  # never personal data
        for role in ("bi_owner", "pii_admin"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege), conn.transaction():
                conn.execute(f"SET LOCAL ROLE {role}")


def test_the_pipeline_runs_end_to_end_as_its_own_login(db):
    with psycopg.connect(as_login(db, ETL), autocommit=True) as conn:
        assert one(conn, "SELECT rolsuper FROM pg_roles WHERE rolname = current_user") is False
        kwargs = {"source_dir": DATA_DIR, "sources": SOURCES, "hmac_key": HMAC_KEY, "triggered_by": "test"}
        first = execute_run(conn, as_of=AS_OF, **kwargs)
        assert first.succeeded, first.error  # extract, transform, load + 21 checks, refresh marts
        assert one(conn, "SELECT sum(leads) FROM mart.mart_funnel") == 18400
        again = execute_run(conn, as_of=AS_OF, **kwargs)
        assert again.succeeded
        dw = {k: v for k, v in again.row_counts.items() if k.startswith("dw.")}
        assert all(v["inserted"] == v["updated"] == 0 for v in dw.values())


def test_the_pipeline_login_cannot_touch_what_it_does_not_need(db):
    with psycopg.connect(as_login(db, ETL), autocommit=True) as conn:
        for statement in (
            "DROP TABLE ops.schema_migrations",  # migration history
            "CREATE ROLE intruder",
            "ALTER SYSTEM SET log_statement = 'none'",
            "DROP SCHEMA raw CASCADE",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute(statement)


def test_the_dashboard_works_through_its_own_login(db, settings):
    name = re.search(r"dbname=(\S+)", db).group(1)
    url = settings.db.url(database=name).replace(
        f"{settings.db.user}:{settings.db.password}@", f"{WEB[0]}:{WEB[1]}@"
    )
    assert WEB[0] in url
    app = create_app({"DATABASE_URL": url, "SECRET_KEY": "t", "USER_ENV": USER_ENV, "TESTING": True})
    try:
        assert call(signed_in(app, "finance"), REVENUE).status_code == 200
        assert call(signed_in(app, "viewer"), REVENUE).status_code == 403
        assert app.test_client().get("/health").status_code == 200
    finally:
        da._engine.dispose()


OWNER_OF_ADDED = "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid = 'dw.added_later'::regclass"


def test_objects_added_by_later_migrations_are_handed_over(db):
    with psycopg.connect(db, autocommit=True) as conn:
        conn.execute("CREATE TABLE dw.added_later (id int)")
        assert one(conn, OWNER_OF_ADDED) != "bi_owner"
    migrate(db)  # nothing new to apply, but ownership is claimed every time
    with psycopg.connect(db, autocommit=True) as conn:
        owner = one(conn, OWNER_OF_ADDED)
        conn.execute("DROP TABLE dw.added_later")
    assert owner == "bi_owner"


def test_production_refuses_placeholder_passwords(db):
    with pytest.raises(MigrationError, match="placeholder password"):
        ensure_login_roles(db, web=(WEB[0], "change-me"), pipeline=ETL, production=True)


def test_airflow_gets_its_own_database_and_cannot_read_the_warehouse(db):
    """Airflow's login owns only its metadata database; the warehouse stays closed to it."""
    login, database = ("airflow_test", "airflow-test-pw"), "airflow_meta_test"
    try:
        assert ensure_airflow_database(db, *login, database=database)
        assert ensure_airflow_database(db, *login, database=database)  # idempotent
        with psycopg.connect(make_conninfo(db, dbname=database, user=login[0], password=login[1])) as conn:
            conn.execute("CREATE TABLE airflow_can_write_here (x int)")
            assert not one(
                conn,
                "SELECT rolsuper OR rolcreatedb OR rolcreaterole FROM pg_roles WHERE rolname = %s",
                login[0],
            )
        with psycopg.connect(as_login(db, login)) as conn:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("SELECT count(*) FROM dw.fact_lead")
    finally:
        with psycopg.connect(db, autocommit=True) as conn:
            conn.execute(f"DROP DATABASE IF EXISTS {database} WITH (FORCE)")
            conn.execute(f"DROP ROLE IF EXISTS {login[0]}")


def test_airflow_database_is_skipped_without_a_password(db):
    assert ensure_airflow_database(db, "airflow_test", None) is False
