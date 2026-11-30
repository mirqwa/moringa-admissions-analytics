"""Apply numbered SQL migrations from sql/ddl/ in order.

Each file `NNN_description.sql` runs once, inside its own transaction, and is
recorded in `ops.schema_migrations` with a checksum. Re-running applies only
new files. If an already-applied file has been edited, the run stops: applied
migrations are history and must not change. Fix forward with a new file.

After the migrations, two security steps (migration 150, least privilege):
- ops.claim_ownership() hands every new object to the bi_owner role, so the pipeline,
  which is not a superuser, can use objects that later migrations create;
- the services' LOGIN roles are created or updated from the environment:
  bi_web (the dashboard) from WEB_DB_PASSWORD and bi_etl (the pipeline) from
  PIPELINE_DB_PASSWORD. Without a password the role is skipped and the service keeps
  using POSTGRES_USER (local development). With APP_ENV=production a placeholder
  password ("change-me") is refused.

Usage: python -m pipeline.migrate   (or the `moringa-migrate` command)
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg
from psycopg import sql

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
            if conn.execute("SELECT to_regprocedure('ops.claim_ownership()')").fetchone()[0]:
                claimed = conn.execute("SELECT ops.claim_ownership()").fetchone()[0]
                if claimed:
                    log.info("handed %d objects to bi_owner", claimed)
        finally:
            conn.execute("SELECT pg_advisory_unlock(%s)", (ADVISORY_LOCK_ID,))

    if not applied_now:
        log.info("database is up to date (%d migrations)", len(migrations))
    return applied_now


PLACEHOLDER_PASSWORD = "change-me"


def ensure_login_roles(
    conninfo: str,
    web: tuple[str, str | None] = ("bi_web", None),
    pipeline: tuple[str, str | None] = ("bi_etl", None),
    production: bool = False,
) -> list[str]:
    """Create or update the services' LOGIN roles (idempotent). Returns the roles set up.

    web: (name, password) for the dashboard: NOINHERIT, a member of bi_viewer and bi_finance,
         so it can only act through SET ROLE. pipeline: (name, password) for the pipeline:
         a member of bi_owner. Neither is a superuser or may create roles or databases.
    """
    done = []
    with psycopg.connect(conninfo, autocommit=True) as conn:
        for (name, password), inherit, member_of in (
            (web, "NOINHERIT", ("bi_viewer", "bi_finance")),
            (pipeline, "INHERIT", ("bi_owner",)),
        ):
            if not password:
                log.warning("no password for %s: role not created; the service uses POSTGRES_USER", name)
                continue
            if production and password == PLACEHOLDER_PASSWORD:
                raise MigrationError(f"refusing the placeholder password for {name} with APP_ENV=production")
            role = sql.Identifier(name)
            if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
                conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(role))
            conn.execute(
                sql.SQL(
                    "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
                    " NOBYPASSRLS {} PASSWORD {}"
                ).format(role, sql.SQL(inherit), sql.Literal(password))
            )
            for group in member_of:
                conn.execute(sql.SQL("GRANT {} TO {}").format(sql.Identifier(group), role))
            done.append(name)
            log.info("login role %s ready (%s, member of %s)", name, inherit, ", ".join(member_of))
    return done


def ensure_airflow_database(
    conninfo: str, name: str, password: str | None, database: str = "airflow", production: bool = False
) -> bool:
    """Create or update Airflow's login and its own metadata database (idempotent).

    The login owns only that database: no superuser rights and no membership of the warehouse's
    groups, so Airflow itself cannot read the warehouse (its tasks connect as the pipeline login).
    Returns whether it was set up (not without a password).
    """
    if not password:
        log.warning("no AIRFLOW_DB_PASSWORD: Airflow's database not created")
        return False
    if production and password == PLACEHOLDER_PASSWORD:
        raise MigrationError(f"refusing the placeholder password for {name} with APP_ENV=production")
    role = sql.Identifier(name)
    with psycopg.connect(conninfo, autocommit=True) as conn:  # CREATE DATABASE: not in a transaction
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (name,)).fetchone():
            conn.execute(sql.SQL("CREATE ROLE {} LOGIN").format(role))
        conn.execute(
            sql.SQL(
                "ALTER ROLE {} WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION"
                " NOBYPASSRLS PASSWORD {}"
            ).format(role, sql.Literal(password))
        )
        if not conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (database,)).fetchone():
            conn.execute(sql.SQL("CREATE DATABASE {} OWNER {}").format(sql.Identifier(database), role))
        conn.execute(sql.SQL("ALTER DATABASE {} OWNER TO {}").format(sql.Identifier(database), role))
    log.info("airflow login %s and database %s ready", name, database)
    return True


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    try:
        settings = load_settings()
        migrate(settings.db.conninfo())
        ensure_login_roles(
            settings.db.conninfo(),
            web=(os.environ.get("WEB_DB_USER", "bi_web"), os.environ.get("WEB_DB_PASSWORD")),
            pipeline=(os.environ.get("PIPELINE_DB_USER", "bi_etl"), os.environ.get("PIPELINE_DB_PASSWORD")),
            production=os.environ.get("APP_ENV", "development") == "production",
        )
        ensure_airflow_database(
            settings.db.conninfo(),
            os.environ.get("AIRFLOW_DB_USER", "airflow"),
            os.environ.get("AIRFLOW_DB_PASSWORD"),
            production=os.environ.get("APP_ENV", "development") == "production",
        )
    except (ConfigError, MigrationError, psycopg.Error) as exc:
        log.error("migration failed: %s", exc)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
