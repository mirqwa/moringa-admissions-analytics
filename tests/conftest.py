"""Shared pytest fixtures.

Integration tests (everything under tests/integration/) need a running
PostgreSQL, configured through the same environment variables as the app.
Each test that asks for `empty_db` gets its own throw-away database, which is
dropped afterwards, so tests never touch the real warehouse or each other.
If no database is reachable, integration tests are skipped, not failed, so
`pytest` still works on a machine without Docker.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import psycopg
import pytest
import yaml
from psycopg import sql

from pipeline.config import PROJECT_ROOT, ConfigError, Settings, load_settings

INTEGRATION_DIR = Path(__file__).parent / "integration"
DATA_DIR = PROJECT_ROOT / "data" / "raw"
SOURCES: dict[str, str] = yaml.safe_load((PROJECT_ROOT / "config" / "pipeline.yaml").read_text())["sources"]
AS_OF = date(2026, 11, 20)
HMAC_KEY = "integration-test-key"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test in tests/integration/ as an integration test automatically."""
    for item in items:
        if INTEGRATION_DIR in Path(item.fspath).parents:
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def settings() -> Settings:
    try:
        return load_settings()
    except ConfigError as exc:
        pytest.skip(f"database not configured: {exc}")


@pytest.fixture(scope="session")
def admin_conninfo(settings: Settings) -> str:
    """Connection to the configured database, used only to create/drop test databases."""
    conninfo = settings.db.conninfo()
    try:
        with psycopg.connect(conninfo, connect_timeout=3):
            pass
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL not reachable ({settings.db.host}:{settings.db.port}): {exc}")
    return conninfo


@contextmanager
def temporary_database(settings: Settings, admin_conninfo: str) -> Iterator[str]:
    """Create an empty database, yield its connection string, always drop it afterwards."""
    name = f"moringa_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_conninfo, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield settings.db.conninfo(database=name)
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


@pytest.fixture
def empty_db(settings: Settings, admin_conninfo: str) -> Iterator[str]:
    """A brand-new, empty database for one test. Yields its connection string."""
    with temporary_database(settings, admin_conninfo) as conninfo:
        yield conninfo


@contextmanager
def pipeline_database(settings: Settings, admin_conninfo: str, *, load: bool) -> Iterator[tuple]:
    """A temporary database with the REAL source data extracted and transformed (and loaded,
    if `load`). Yields (autocommit connection, run_id, transform result, load results)."""
    from pipeline.extract import extract_all
    from pipeline.load import load_warehouse
    from pipeline.migrate import migrate
    from pipeline.runs import start_run
    from pipeline.transform.run import run_transform

    with temporary_database(settings, admin_conninfo) as conninfo:
        migrate(conninfo)
        with psycopg.connect(conninfo, autocommit=True) as conn:
            run_id = start_run(conn, AS_OF, "test")
            extract_all(conn, run_id, DATA_DIR, SOURCES)
            result = run_transform(conn, run_id, AS_OF, HMAC_KEY)
            loaded = load_warehouse(conn, run_id) if load else None
            yield conn, run_id, result, loaded
