"""Apply numbered SQL migrations from sql/ddl/ in order.

Each file `NNN_description.sql` runs once, inside its own transaction, and is
recorded in `ops.schema_migrations` with a checksum. Re-running applies only
new files. If an already-applied file has been edited, the run stops: applied
migrations are history and must not change. Fix forward with a new file.

Usage: python -m pipeline.migrate   (or the `moringa-migrate` command)
"""

from __future__ import annotations

import hashlib
import logging
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg

from pipeline.config import PROJECT_ROOT, ConfigError, load_settings

log = logging.getLogger("pipeline.migrate")

MIGRATIONS_DIR = PROJECT_ROOT / "sql" / "ddl"
FILENAME_RE = re.compile(r"^(\d{3})_[a-z0-9_]+\.sql$")
# Arbitrary constant: holding this advisory lock stops two migrators running at once.
ADVISORY_LOCK_ID = 727_001

BOOTSTRAP_SQL = """
CREATE SCHEMA IF NOT EXISTS ops;
CREATE TABLE IF NOT EXISTS ops.schema_migrations (
    version     text PRIMARY KEY,
    filename    text        NOT NULL,
    checksum    text        NOT NULL,
    applied_at  timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE ops.schema_migrations IS
    'Grain: one row per applied migration file in sql/ddl/.';
"""


class MigrationError(RuntimeError):
    """Raised when migrations are inconsistent with what was applied before."""


@dataclass(frozen=True)
class Migration:
    version: str
    path: Path

    @property
    def sql(self) -> str:
        return self.path.read_text(encoding="utf-8")

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.path.read_bytes()).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    """Return migration files sorted by version; reject badly named or duplicate versions."""
    migrations: list[Migration] = []
    seen: dict[str, Path] = {}
    for path in sorted(directory.glob("*.sql")):
        match = FILENAME_RE.match(path.name)
        if not match:
            raise MigrationError(f"Bad migration file name {path.name!r}: expected NNN_name.sql")
        version = match.group(1)
        if version in seen:
            raise MigrationError(f"Duplicate migration version {version}: {seen[version].name}, {path.name}")
        seen[version] = path
        migrations.append(Migration(version, path))
    return migrations


def migrate(conninfo: str, directory: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the versions applied in this call."""
    migrations = discover(directory)
    applied_now: list[str] = []

    with psycopg.connect(conninfo, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (ADVISORY_LOCK_ID,))
        try:
            conn.execute(BOOTSTRAP_SQL)
            applied = dict(conn.execute("SELECT version, checksum FROM ops.schema_migrations").fetchall())

            for m in migrations:
                if m.version in applied:
                    if applied[m.version] != m.checksum:
                        raise MigrationError(
                            f"Migration {m.path.name} was changed after being applied. "
                            "Add a new migration instead of editing an applied one."
                        )
                    continue
                with conn.transaction():
                    conn.execute(m.sql)
                    conn.execute(
                        "INSERT INTO ops.schema_migrations (version, filename, checksum) VALUES (%s, %s, %s)",
                        (m.version, m.path.name, m.checksum),
                    )
                log.info("applied migration %s", m.path.name)
                applied_now.append(m.version)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))

    if not applied_now:
        log.info("database is up to date (%d migrations)", len(migrations))
    return applied_now


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = load_settings()
        migrate(settings.db.conninfo())
    except (ConfigError, MigrationError, psycopg.Error) as exc:
        log.error("migration failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
