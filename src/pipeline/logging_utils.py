"""Structured logging: one JSON object per line, always carrying the run ID.

Example line:
{"event": "extracted", "run_id": "…", "step": "extract.leads", "rows_in": 20000,
 "rows_out": 20000, "duration_ms": 412, "level": "info", "timestamp": "…"}

`bind_run(run_id)` attaches the run ID to every later log line, so the logs of
one run can be filtered with a single field.
"""

from __future__ import annotations

import logging
import sys

import structlog


class _CurrentStderr:
    """Writes to whatever sys.stderr is *now*. Binding the stream object at setup time breaks
    when it is later replaced (pytest output capture, daemon redirection) and then closed."""

    def write(self, text: str) -> int:
        return sys.stderr.write(text)

    def flush(self) -> None:
        sys.stderr.flush()


def configure_logging(level: str = "INFO") -> None:
    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=level.upper(), force=True)
    # Prefect's HTTP client logs every API call at INFO; keep only its warnings.
    for noisy in ("httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(logging.getLevelName(level.upper())),
        logger_factory=structlog.PrintLoggerFactory(file=_CurrentStderr()),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = "pipeline") -> structlog.stdlib.BoundLogger:
    return structlog.get_logger(name)


def bind_run(run_id: object) -> None:
    structlog.contextvars.clear_contextvars()
    structlog.contextvars.bind_contextvars(run_id=str(run_id))
