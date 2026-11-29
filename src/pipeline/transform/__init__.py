"""Cleaning rules (design section 6).

Every function here is pure: no database, no files except the small alias
tables in config/. A value that cannot be cleaned raises CleaningError with
a reason code from ops.reason_code; the staging step (Stage 5) catches it
and writes the row to ops.rejects. Nothing is ever silently guessed.
"""

from pipeline.transform.errors import CleaningError

__all__ = ["CleaningError"]
