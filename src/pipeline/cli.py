"""Command-line entry point.

    moringa-pipeline run [--steps extract,transform,load,checks] [--source-dir PATH] [--as-of YYYY-MM-DD]
                         [--delta leads,payments] [--accept-smaller leads]

By default all steps run; the data-quality checks run inside the load
transaction, so a critical failure leaves the warehouse unchanged. The exit
code is 0 on success and 1 on failure (including a failed critical check or
another run in progress), so schedulers and CI can react.

One step per process, for schedulers whose tasks are separate processes (Airflow):

    moringa-pipeline start [--as-of YYYY-MM-DD] [--triggered-by schedule]   prints the run ID
    moringa-pipeline step extract|transform|load|publish --run-id ID [--source-dir ...] [--delta ...]
    moringa-pipeline finish --run-id ID           records success or failure, alerts on failure

`load` runs the data-quality checks inside its transaction, as `run` does. Exit codes:
0 done; 1 a temporary problem, worth retrying (database down, a file still arriving, another
step working); 3 permanent, do not retry (a failed critical check, a wrong-shape file, the run
already finished, a configuration error); 4 (`finish`) the run failed.
"""

from __future__ import annotations

import argparse
import sys
import uuid
from datetime import date
from pathlib import Path

import psycopg

from pipeline.config import ConfigError, load_settings
from pipeline.extract import DeliveryPolicy
from pipeline.logging_utils import configure_logging, get_logger
from pipeline.orchestrate import (
    EXIT_PERMANENT,
    EXIT_RETRY,
    EXIT_RUN_FAILED,
    begin_run,
    end_run,
    execute_run,
    run_one_step,
)
from pipeline.orchestrate import STEPS as AVAILABLE_STEPS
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
    run = sub.add_parser("run", help="run the pipeline (all steps in this process)")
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

    start = sub.add_parser("start", help="start a run whose steps run as separate processes; prints its ID")
    start.add_argument("--as-of", type=date.fromisoformat, help="the run's 'today' (default: as for `run`)")
    start.add_argument("--triggered-by", default="manual", choices=["manual", "schedule", "backfill", "test"])

    step = sub.add_parser("step", help="run one step of a started run")
    step.add_argument("step", choices=["extract", "transform", "load", "publish"])
    step.add_argument("--run-id", type=uuid.UUID, required=True)
    step.add_argument("--source-dir", type=Path, help="folder with the source CSVs (default: DATA_DIR)")
    step.add_argument("--delta", type=_parse_sources, default=frozenset(), help="as for `run`")
    step.add_argument("--accept-smaller", type=_parse_sources, default=frozenset(), help="as for `run`")

    finish = sub.add_parser("finish", help="finish a started run: succeeded, or failed and alerted")
    finish.add_argument("--run-id", type=uuid.UUID, required=True)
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
                retention=settings.pipeline.get("retention"),
            )
        except RunInProgressError as exc:
            log.error("run_refused", error=str(exc))
            return 1
    return 0 if outcome.succeeded else 1


def start_command(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    with psycopg.connect(settings.db.conninfo(), autocommit=True) as conn:
        run_id = begin_run(
            conn, as_of=args.as_of or settings.as_of_date or date.today(), triggered_by=args.triggered_by
        )
    print(run_id)  # the only line on stdout: the scheduler passes it to the next tasks
    return 0


def step_command(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)

    def connect() -> psycopg.Connection:
        return psycopg.connect(settings.db.conninfo(), autocommit=True)

    with connect() as conn:
        return run_one_step(
            conn,
            args.run_id,
            args.step,
            source_dir=args.source_dir or settings.data_dir,
            sources=settings.pipeline["sources"],
            hmac_key=settings.pii_hmac_key,
            webhook_url=settings.slack_webhook_url,
            reconnect=connect,
            delivery=DeliveryPolicy.from_settings(settings, args.delta, args.accept_smaller),
            retention=settings.pipeline.get("retention"),
        )


def finish_command(args: argparse.Namespace) -> int:
    settings = load_settings()
    configure_logging(settings.log_level)
    with psycopg.connect(settings.db.conninfo(), autocommit=True) as conn:
        outcome = end_run(conn, args.run_id, settings.slack_webhook_url)
    return 0 if outcome.succeeded else EXIT_RUN_FAILED


COMMANDS = {"run": run_pipeline, "start": start_command, "step": step_command, "finish": finish_command}


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    one_step = args.command != "run"
    try:
        return COMMANDS[args.command](args)
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return EXIT_PERMANENT if one_step else 1
    except (psycopg.OperationalError, RunInProgressError) as exc:
        if not one_step:
            raise
        print(f"temporary problem, retry: {exc}", file=sys.stderr)  # database down, or busy
        return EXIT_RETRY


if __name__ == "__main__":
    sys.exit(main())
