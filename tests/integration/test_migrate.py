import shutil

import psycopg
import pytest

from pipeline.migrate import MIGRATIONS_DIR, MigrationError, discover, migrate

EXPECTED_SCHEMAS = {"raw", "staging", "dw", "mart", "ops", "pii"}


def schemas(conninfo: str) -> set[str]:
    with psycopg.connect(conninfo) as conn:
        rows = conn.execute("SELECT schema_name FROM information_schema.schemata").fetchall()
    return {r[0] for r in rows}


def test_fresh_database_gets_all_schemas_and_records_migrations(empty_db):
    applied = migrate(empty_db)

    assert applied == [m.version for m in discover()]
    assert EXPECTED_SCHEMAS <= schemas(empty_db)
    with psycopg.connect(empty_db) as conn:
        recorded = [r[0] for r in conn.execute("SELECT version FROM ops.schema_migrations ORDER BY version")]
    assert recorded == applied


def test_second_run_applies_nothing(empty_db):
    migrate(empty_db)
    assert migrate(empty_db) == []


def test_editing_an_applied_migration_is_refused(empty_db, tmp_path):
    for f in MIGRATIONS_DIR.glob("*.sql"):
        shutil.copy(f, tmp_path / f.name)
    migrate(empty_db, directory=tmp_path)

    first = sorted(tmp_path.glob("*.sql"))[0]
    first.write_text(first.read_text() + "\n-- edited later\n")

    with pytest.raises(MigrationError, match="changed after being applied"):
        migrate(empty_db, directory=tmp_path)


def test_failed_migration_rolls_back_and_is_not_recorded(empty_db, tmp_path):
    (tmp_path / "001_good.sql").write_text("CREATE TABLE public.good (id int);")
    (tmp_path / "002_bad.sql").write_text("CREATE TABLE public.half (id int); SELECT * FROM no_such_table;")

    with pytest.raises(psycopg.errors.UndefinedTable):
        migrate(empty_db, directory=tmp_path)

    with psycopg.connect(empty_db) as conn:
        versions = [r[0] for r in conn.execute("SELECT version FROM ops.schema_migrations")]
        half_exists = conn.execute("SELECT to_regclass('public.half')").fetchone()[0]
    assert versions == ["001"]
    assert half_exists is None  # the whole of 002 was rolled back


def test_badly_named_file_is_rejected(tmp_path):
    (tmp_path / "1_bad_name.sql").write_text("SELECT 1;")
    with pytest.raises(MigrationError, match="Bad migration file name"):
        discover(tmp_path)
