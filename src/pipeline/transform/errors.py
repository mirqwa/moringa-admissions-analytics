"""The single error type raised by cleaning functions."""

from __future__ import annotations


class CleaningError(ValueError):
    """A value could not be cleaned.

    `reason_code` must exist in ops.reason_code (sql/ddl/030_ops.sql), so the
    staging step can write the row to ops.rejects without translating.
    """

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(f"{reason_code}: {message}")
        self.reason_code = reason_code
        self.message = message
