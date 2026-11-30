"""Moringa admissions pipeline: weekly, Monday 05:00 Africa/Nairobi.

    start -> extract -> transform -> load (+ data-quality checks) -> publish -> finish

Each task runs one step of the same pipeline run with `moringa-pipeline` (installed in its own
environment in this image, /opt/moringa, so Airflow's packages and ours never clash). Only the run
ID passes between tasks (XCom); the data passes through the database (raw -> staging -> dw -> mart).

- Retries per step come from config/pipeline.yaml, like the schedule.
- A step's exit code says whether a retry can help: 1 = temporary (database down, a file still
  arriving): Airflow retries; 3 = permanent (failed critical check, wrong-shape file): the task
  fails at once, without retries.
- `finish` runs whatever happened before it: it records the run as succeeded or failed and sends
  the alert (once). The DAG run fails if the pipeline run failed.
- One run at a time (max_active_runs=1): a new `start` treats an unfinished run as abandoned.
"""

from __future__ import annotations

import json
import os
import subprocess
import urllib.request
from datetime import timedelta
from pathlib import Path

import pendulum
import yaml
from airflow.sdk import CronTriggerTimetable, dag, get_current_context, task
from airflow.sdk.exceptions import AirflowFailException

MORINGA = os.environ.get("MORINGA_PIPELINE", "/opt/moringa/bin/moringa-pipeline")
CONFIG = Path(os.environ.get("MORINGA_PROJECT_ROOT", "/opt/moringa/app")) / "config" / "pipeline.yaml"
EXIT_RETRY, EXIT_PERMANENT, EXIT_RUN_FAILED = 1, 3, 4  # pipeline.orchestrate

SETTINGS = yaml.safe_load(CONFIG.read_text())
SCHEDULE = SETTINGS["schedule"]
TIMEZONE = pendulum.timezone(SCHEDULE["timezone"])


def retry_policy(step: str) -> dict:
    """Airflow task retries from config/pipeline.yaml; PIPELINE_RETRY_DELAY_SECONDS overrides delays."""
    policy = SETTINGS["retries"][step]
    delay = os.environ.get("PIPELINE_RETRY_DELAY_SECONDS")
    seconds = int(delay) if delay else policy["delay_seconds"]
    return {"retries": policy["retries"], "retry_delay": timedelta(seconds=seconds)}


def moringa(*args: str) -> str:
    """Run `moringa-pipeline <args>`, return its stdout and map its exit code.

    Its logs (JSON lines on stderr) are printed to the task log; printed rather than passed
    through, because Airflow labels everything a task writes to stderr as an error.
    """
    done = subprocess.run([MORINGA, *args], capture_output=True, text=True)
    for line in done.stderr.splitlines():
        print(line)
    if done.returncode == 0:
        return done.stdout
    if done.returncode in (EXIT_PERMANENT, EXIT_RUN_FAILED):
        raise AirflowFailException(f"moringa-pipeline {args[0]}: exit {done.returncode} (not retried)")
    raise RuntimeError(f"moringa-pipeline {args[0]}: exit {done.returncode} (temporary; retried)")


def alert_without_run(text: str) -> None:
    """The pipeline run never started (database unreachable): post to Slack directly, if configured."""
    url = os.environ.get("SLACK_WEBHOOK_URL")
    print(f"ALERT: {text}")
    if url:
        body = json.dumps({"text": f"*Moringa pipeline run failed*\n{text}"}).encode()
        request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
        urllib.request.urlopen(request, timeout=10).close()


@dag(
    dag_id="moringa_weekly",
    schedule=CronTriggerTimetable(SCHEDULE["cron"], timezone=TIMEZONE),
    start_date=pendulum.datetime(2026, 11, 1, tz=TIMEZONE),
    catchup=False,
    max_active_runs=1,
    tags=["moringa"],
    doc_md=__doc__,
)
def moringa_weekly():
    @task(**retry_policy("connect"))
    def start() -> str:
        dag_run = get_current_context()["dag_run"]
        args = ["start", "--triggered-by", "schedule" if dag_run.run_type == "scheduled" else "manual"]
        if dag_run.logical_date and not os.environ.get("AS_OF_DATE"):
            as_of = pendulum.instance(dag_run.logical_date).in_timezone(TIMEZONE).date()
            args += ["--as-of", as_of.isoformat()]  # the scheduled Monday, also on a retry or re-run
        return moringa(*args).strip().splitlines()[-1]  # the pipeline run's ID

    def step_task(name: str):
        @task(task_id=name, **retry_policy(name))
        def run_step(pipeline_run_id: str) -> str:  # not `run_id`: Airflow's own, reserved
            moringa("step", name, "--run-id", pipeline_run_id)
            return pipeline_run_id

        return run_step

    @task(trigger_rule="all_done", **retry_policy("notify"))
    def finish() -> None:
        pipeline_run_id = get_current_context()["ti"].xcom_pull(task_ids="start")
        if not pipeline_run_id:
            alert_without_run("The run could not start (database unreachable?): see the start task's log.")
            raise AirflowFailException("the pipeline run never started")
        moringa("finish", "--run-id", pipeline_run_id)

    pipeline_run_id = start()
    extracted = step_task("extract")(pipeline_run_id)
    published = step_task("publish")(step_task("load")(step_task("transform")(extracted)))
    published >> finish()


moringa_weekly()
