"""Trigger the weekly DAG through Airflow's REST API and wait for it (make dag-run; CI).

    python scripts/run_dag.py                       # against docker compose up on this machine
    python scripts/run_dag.py --timeout 900

Standard library only. Prints each task's state and number of tries; exit code 0 if the DAG run
succeeded, 1 otherwise. The admin password comes from the environment or .env.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

from smoke_stack import airflow_token, env_value

ROOT = Path(__file__).resolve().parents[1]
DAG = "moringa_weekly"


def call(api: str, token: str, method: str, path: str, body: dict | None = None) -> dict:
    request = urllib.request.Request(
        f"{api}/api/v2{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.load(response)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--airflow", default=f"http://localhost:{os.environ.get('AIRFLOW_PORT', '8080')}")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--timeout", type=float, default=600)
    args = parser.parse_args(argv)
    password = env_value("AIRFLOW_ADMIN_PASSWORD", args.env_file)

    token = airflow_token(args.airflow, password)
    run = call(args.airflow, token, "POST", f"/dags/{DAG}/dagRuns", {"logical_date": None})
    run_id = run["dag_run_id"]
    quoted = urllib.parse.quote(run_id, safe="")
    print(f"triggered {DAG}: {run_id}")

    deadline, state = time.monotonic() + args.timeout, run["state"]
    while time.monotonic() < deadline and state not in ("success", "failed"):
        time.sleep(5)
        token = airflow_token(args.airflow, password)  # tokens expire; a run can take minutes
        state = call(args.airflow, token, "GET", f"/dags/{DAG}/dagRuns/{quoted}")["state"]

    instances = call(args.airflow, token, "GET", f"/dags/{DAG}/dagRuns/{quoted}/taskInstances")
    for ti in sorted(instances["task_instances"], key=lambda t: t.get("start_date") or "~"):
        print(f"  {ti['task_id']:<10} {ti['state'] or 'none':<16} tries: {ti.get('try_number')}")
    print(f"DAG run {run_id}: {state}")
    return 0 if state == "success" else 1


if __name__ == "__main__":
    sys.exit(main())
