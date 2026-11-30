"""Command-line entry point.

    moringa-pipeline run [--steps extract,transform,load,checks] [--source-dir PATH] [--as-of YYYY-MM-DD]
                         [--delta leads,payments] [--accept-smaller leads]

By default all steps run; the data-quality checks run inside the load
transaction, so a critical failure leaves the warehouse unchanged. The exit
code is 0 on success and 1 on failure (including a failed critical check or
another run in progress), so schedulers and CI can react.
"""

from __future__ import annotations

import argparse
import sys
from datetime import date
from pathlib import Path

import psycopg

from pipeline.config import ConfigError, load_settings
from pipeline.extract import DeliveryPolicy
from pipeline.logging_utils import configure_logging, get_logger
from pipeline.orchestrate import STEPS as AVAILABLE_STEPS
from pipeline.orchestrate import execute_run
from pipeline.runs import RunInProgressError


def _parse_steps(value: str) -> list[str]:
    steps = [s.strip() for s in value.split(",") if s.strip()]
    unknown = [s for s in steps if s not in AVAILABLE_STEPS]
    if unknown:
        raise argparse.ArgumentTypeError(
            f"unknown step(s) {unknown}; available: {', '.join(AVAILABLE_STEPS)}"
        )
    return steps


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="moringa-pipeline")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the pipeline")
    run.add_argument(
        "--steps", type=_parse_steps, default=list(AVAILABLE_STEPS), help="comma-separated steps"
    )
    run.add_argument("--source-dir", type=Path, help="folder with the source CSVs (default: DATA_DIR)")
    run.add_argument(
        "--as-of", type=date.fromisoformat, help="the run's 'today' (default: AS_OF_DATE or today)"
    )
    run.add_argument("--triggered-by", default="manual", choices=["manual", "schedule", "backfill", "test"])
    run.add_argument(
        "--delta",
        type=_parse_sources,
        default=frozenset(),
        help="sources delivered as delta files (only new or changed rows): no size check",
    )
    run.add_argument(
        "--accept-smaller",
        type=_parse_sources,
        default=frozenset(),
        help="sources whose full export really shrank (confirmed with the source owner)",
    )
    return parser


def _parse_sources(value: str) -> frozenset[str]:
    return frozenset(s.strip() for s in value.split(",") if s.strip())


def run_pipeline(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    log = get_logger("pipeline.cli")
    with psycopg.connect(settings.db.conninfo(), autocommit=True) as conn:
        try:
            outcome = execute_run(
                conn,
                as_of=args.as_of or settings.as_of_date or date.today(),
                source_dir=args.source_dir or settings.data_dir,
                sources=settings.pipeline["sources"],
                hmac_key=settings.pii_hmac_key,
                steps=args.steps,
                triggered_by=args.triggered_by,
                webhook_url=settings.slack_webhook_url,
                delivery=DeliveryPolicy.from_settings(settings, args.delta, args.accept_smaller),
            )
        except RunInProgressError as exc:
            log.error("run_refused", error=str(exc))
            return 1
    return 0 if outcome.succeeded else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return run_pipeline(args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
