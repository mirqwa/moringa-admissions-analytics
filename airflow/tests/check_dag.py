"""Checks of the DAG itself, run inside the Airflow image (Airflow is not in the test environment):

    docker compose exec -T airflow-scheduler python - < airflow/tests/check_dag.py     (make dag-check)

1. The DAG file imports without errors.
2. Shape: start -> extract -> transform -> load -> publish -> finish; finish runs whatever
   happened (trigger rule all_done); one run at a time; no catch-up; the configured schedule.
3. Retries per task are the ones in config/pipeline.yaml.
4. Exit codes: 1 is raised as a retryable error; 3 and 4 as AirflowFailException (never retried).
"""

from __future__ import annotations

import os
import stat
import sys
import tempfile
from pathlib import Path

from airflow.dag_processing.dagbag import DagBag
from airflow.sdk.exceptions import AirflowFailException

DAGS = Path(os.environ.get("AIRFLOW__CORE__DAGS_FOLDER", "/opt/airflow/dags"))

bag = DagBag(dag_folder=str(DAGS))  # examples are off (AIRFLOW__CORE__LOAD_EXAMPLES)
assert not bag.import_errors, bag.import_errors
dag = bag.get_dag("moringa_weekly")
assert dag is not None, sorted(bag.dag_ids)
sys.path.insert(0, str(DAGS))
import moringa_weekly as module  # noqa: E402 (the DAG file, for its helpers)

# 2. shape
order = ["start", "extract", "transform", "load", "publish", "finish"]
assert sorted(dag.task_ids) == sorted(order), dag.task_ids
for upstream, downstream in zip(order[:-1], order[1:], strict=True):
    assert upstream in dag.get_task(downstream).upstream_task_ids, (upstream, downstream)
assert dag.get_task("finish").trigger_rule == "all_done"
assert dag.max_active_runs == 1 and dag.catchup is False
assert dag.timetable.expression == module.SCHEDULE["cron"], dag.timetable.expression
assert str(dag.timetable.timezone.name) == module.SCHEDULE["timezone"], dag.timetable.timezone

# 3. retries from config/pipeline.yaml
policy = module.SETTINGS["retries"]
expected = {"start": "connect", "extract": "extract", "transform": "transform", "load": "load"}
expected |= {"publish": "publish", "finish": "notify"}
override = os.environ.get("PIPELINE_RETRY_DELAY_SECONDS")
for task_id, key in expected.items():
    task = dag.get_task(task_id)
    delay = int(override) if override else policy[key]["delay_seconds"]
    assert task.retries == policy[key]["retries"], (task_id, task.retries)
    assert task.retry_delay.total_seconds() == delay, (task_id, task.retry_delay)

# 4. exit codes, with a stand-in for moringa-pipeline
with tempfile.TemporaryDirectory() as tmp:
    fake = Path(tmp) / "moringa-pipeline"
    fake.write_text('#!/bin/sh\necho "log line" >&2\necho "out-$EXIT"\nexit "$EXIT"\n')
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    module.MORINGA = str(fake)

    def outcome(code: int) -> str:
        os.environ["EXIT"] = str(code)
        try:
            return module.moringa("step", "load")
        except AirflowFailException:
            return "fail, no retry"
        except RuntimeError:
            return "error, retried"

    assert outcome(0) == "out-0\n"
    assert outcome(1) == "error, retried"
    assert outcome(2) == "error, retried"  # anything unexpected is treated as temporary
    assert outcome(3) == "fail, no retry"
    assert outcome(4) == "fail, no retry"

print("DAG CHECKS OK: imports, shape, schedule, retries from config, exit codes")
