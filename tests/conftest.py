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
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from pipeline.config import ConfigError, Settings, load_settings

INTEGRATION_DIR = Path(__file__).parent / "integration"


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


@pytest.fixture
def empty_db(settings: Settings, admin_conninfo: str) -> Iterator[str]:
    """A brand-new, empty database for one test. Yields its connection string."""
    name = f"moringa_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_conninfo, autocommit=True) as conn:
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield settings.db.conninfo(database=name)
    finally:
        with psycopg.connect(admin_conninfo, autocommit=True) as conn:
            conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))
