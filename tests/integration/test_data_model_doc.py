"""The ER diagram in docs/data_model.md must match the real dw schema.

Documentation that drifts from the database is worse than none, so this test
reads the Mermaid diagram and compares its tables and columns with the
database created by the migrations.
"""

import re

import psycopg

from pipeline.config import PROJECT_ROOT
from pipeline.migrate import migrate

DOC = PROJECT_ROOT / "docs" / "data_model.md"


def diagram_columns() -> dict[str, set[str]]:
    """Parse `table { type column ... }` blocks of the first mermaid erDiagram."""
    text = DOC.read_text(encoding="utf-8")
    diagram = re.search(r"```mermaid\s*\nerDiagram\n(.*?)```", text, re.S).group(1)
    tables: dict[str, set[str]] = {}
    for name, body in re.findall(r"^\s*(\w+)\s*\{\n(.*?)^\s*\}", diagram, re.S | re.M):
        tables[name] = {line.split()[1] for line in body.strip().splitlines()}
    return tables


def test_er_diagram_matches_database(empty_db):
    migrate(empty_db)
    with psycopg.connect(empty_db) as conn:
        rows = conn.execute(
            "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'dw'"
        ).fetchall()
    actual: dict[str, set[str]] = {}
    for table, column in rows:
        actual.setdefault(table, set()).add(column)

    assert diagram_columns() == actual
