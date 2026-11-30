"""The weekly Prefect flow (design decision 9.1): the same steps as the CLI, with retries and a schedule.

    moringa-flow run [--as-of YYYY-MM-DD] [--delta leads]   # one run now (`docker compose run pipeline`)
    moringa-flow serve                      # wait for the schedule: Monday 05:00 Africa/Nairobi

Each step of `PipelineRun` becomes a Prefect task with the retry policy from
config/pipeline.yaml. Only temporary problems are retried (a file still arriving,
the database restarting); a file with the wrong shape or a failed critical check
would fail the same way again. In Docker the flow talks to the `prefect-server`
service, which holds the schedule and shows every run in its UI (a temporary
in-process server can run a flow but cannot schedule one).

How a failure surfaces (design section 9):
1. the run is recorded as failed in ops.pipeline_run (the dashboard banner turns red);
2. the alert is sent by a `notify` task, retried if Slack does not answer;
3. the flow ends Failed in Prefect. Its on_failure hook alerts only for failures
   that happened before a run could be recorded (e.g. the database unreachable),
   since the others were already alerted in step 2.
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import date
from typing import Any

import psycopg
from prefect import flow, task
from prefect.cache_policies import NONE
from prefect.schedules import Cron

from pipeline.alerts import post_to_slack
from pipeline.config import Settings, load_settings
from pipeline.extract import DeliveryPolicy, FileRejectedError
from pipeline.logging_utils import configure_logging, get_logger
from pipeline.orchestrate import ALERT_TITLE, PipelineRun
from pipeline.quality import DataQualityError

log = get_logger("pipeline.flow")


class RunFailed(RuntimeError):
    """The run failed and was recorded and alerted: the on_failure hook must not alert again."""


class AlertNotDelivered(RuntimeError):
    pass


# =============================================================================
# Retry policy
# =============================================================================


def retry_policy(settings: Settings, step: str) -> dict[str, int]:
    policy = settings.pipeline["retries"][step]
    delay = os.environ.get("PIPELINE_RETRY_DELAY_SECONDS")
    return {
        "retries": int(policy["retries"]),
        "retry_delay_seconds": int(delay) if delay is not None else int(policy["delay_seconds"]),
    }


# Failures that a retry would repeat exactly: a file with the wrong shape (header,
# duplicate columns, encoding) and a load stopped by a critical data-quality check.
PERMANENT_FAILURES = (FileRejectedError, DataQualityError)


def _retry_if_transient(task, task_run, state) -> bool:
    """Retry temporary problems (a file still arriving, the database restarting) only."""
    try:
        state.result()
    except PERMANENT_FAILURES:
        return False
    except Exception:
        return True
    return True


# =============================================================================
# Tasks: thin wrappers around PipelineRun's steps. cache_policy=NONE: never
# skip a step because "the inputs look the same" (the inputs are the database).
# =============================================================================


@task(name="connect", cache_policy=NONE)
def connect(conninfo: str) -> psycopg.Connection:
    return psycopg.connect(conninfo, autocommit=True, connect_timeout=10)


@task(name="extract", cache_policy=NONE, retry_condition_fn=_retry_if_transient)
def extract(run: PipelineRun) -> None:
    run.extract()


@task(name="transform", cache_policy=NONE)
def transform(run: PipelineRun) -> None:
    run.transform()


@task(name="load", cache_policy=NONE, retry_condition_fn=_retry_if_transient)
def load(run: PipelineRun) -> None:
    run.load()


@task(name="publish", cache_policy=NONE)
def publish(run: PipelineRun) -> None:
    run.publish()


@task(name="notify", cache_policy=NONE)
def notify(run: PipelineRun) -> None:
    if not run.alert():
        raise AlertNotDelivered("the alert webhook did not accept the message")


STEP_TASKS = (("extract", extract), ("transform", transform), ("load", load), ("publish", publish))


# =============================================================================
# Flow
# =============================================================================


def _alert_on_flow_failure(flow, flow_run, state) -> None:
    """on_failure hook: alert for failures that happened before a run was recorded."""
    try:
        state.result()
    except RunFailed:
        return  # already recorded on the run and alerted by the notify task
    except Exception as exc:
        message = (
            f"Flow run {flow_run.name} failed before the pipeline run could start: "
            f"{type(exc).__name__}: {exc}"
        )
    else:
        return
    log.error("alert", severity="critical", title=ALERT_TITLE, message=message, delivered_via="hook")
    webhook = os.environ.get("SLACK_WEBHOOK_URL")
    if webhook:
        post_to_slack(webhook, f":red_circle: *{ALERT_TITLE}*\n{message}")


@flow(name="moringa-weekly", on_failure=[_alert_on_flow_failure])
def weekly_pipeline(
    as_of: date | None = None,
    triggered_by: str = "schedule",
    delta: list[str] | None = None,
    accept_smaller: list[str] | None = None,
) -> dict[str, Any]:
    settings = load_settings()
    configure_logging(settings.log_level)
    conninfo = settings.db.conninfo()
    conn = connect.with_options(**retry_policy(settings, "connect"))(conninfo)

    run = PipelineRun(
        conn,
        as_of=as_of or settings.as_of_date or date.today(),
        source_dir=settings.data_dir,
        sources=settings.pipeline["sources"],
        hmac_key=settings.pii_hmac_key,
        triggered_by=triggered_by,
        webhook_url=settings.slack_webhook_url,
        reconnect=lambda: psycopg.connect(conninfo, autocommit=True, connect_timeout=10),
        delivery=DeliveryPolicy.from_settings(settings, delta or (), accept_smaller or ()),
    )
    try:
        with run:
            try:
                for step, step_task in STEP_TASKS:
                    step_task.with_options(**retry_policy(settings, step))(run)
            except Exception as exc:
                outcome = run.fail(exc, alert=False)
                try:
                    notify.with_options(**retry_policy(settings, "notify"))(run)
                except Exception as alert_exc:  # noqa: BLE001 (the run failure matters more)
                    log.error("alert_not_delivered", error=str(alert_exc))
                raise RunFailed(f"failed at step '{outcome.failed_step}': {outcome.error}") from exc
            return run.succeed().row_counts
    finally:
        run.conn.close()


# =============================================================================
# Command line
# =============================================================================


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="moringa-flow")
    sub = parser.add_subparsers(dest="command", required=True)
    once = sub.add_parser("run", help="run the weekly flow once, now")
    once.add_argument("--as-of", type=date.fromisoformat)
    once.add_argument("--triggered-by", default="manual", choices=["manual", "schedule", "backfill", "test"])
    once.add_argument("--delta", default="", help="sources delivered as delta files, comma-separated")
    once.add_argument("--accept-smaller", default="", help="sources whose full export really shrank")
    sub.add_parser("serve", help="serve the weekly schedule (Monday 05:00 Africa/Nairobi)")
    args = parser.parse_args(argv)

    if args.command == "run":
        state = weekly_pipeline(
            as_of=args.as_of,
            triggered_by=args.triggered_by,
            delta=[s for s in args.delta.split(",") if s],
            accept_smaller=[s for s in args.accept_smaller.split(",") if s],
            return_state=True,
        )
        return 0 if state.is_completed() else 1

    schedule = load_settings().pipeline["schedule"]
    weekly_pipeline.serve(
        name="weekly",
        schedules=[Cron(schedule["cron"], timezone=schedule["timezone"])],
        parameters={"triggered_by": "schedule"},
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
