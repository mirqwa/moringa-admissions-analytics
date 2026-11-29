"""Every reason code the cleaning code can raise must exist in ops.reason_code.

Otherwise writing the reject would fail with a foreign-key error at run time.
Checked statically (no database): codes are read from the transform sources
and from the INSERTs in the migration files.
"""

import re

from pipeline.config import PROJECT_ROOT

TRANSFORM = PROJECT_ROOT / "src" / "pipeline" / "transform"
DDL = PROJECT_ROOT / "sql" / "ddl"


def test_raised_reason_codes_are_seeded_in_the_database():
    raised = set()
    for path in TRANSFORM.glob("*.py"):
        raised |= set(re.findall(r'CleaningError\(\s*"([A-Z_]+)"', path.read_text()))

    # Seed rows look like: ('CODE', 'quarantined', 'description'). Match rows, not whole
    # INSERT statements: descriptions may contain semicolons.
    seed_row = re.compile(r"^\s*\('([A-Z_]+)',\s*'(?:quarantined|merged|fixed|flagged)'", re.M)
    seeded = set()
    for path in DDL.glob("*.sql"):
        seeded |= set(seed_row.findall(path.read_text()))

    assert raised, "no reason codes found: the regex is out of date"
    assert raised - seeded == set()
