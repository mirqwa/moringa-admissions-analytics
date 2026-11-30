"""Smoke-test the running stack from the outside, as a user and an operator would.

    python scripts/smoke_stack.py                  # against docker compose up on this machine
    python scripts/smoke_stack.py --web http://localhost:8046 --airflow http://localhost:8046

Standard library only, so it runs on a bare CI machine. It checks what the unit and
integration tests cannot, because they use Flask's test client and no Airflow:

1. The schedule is really registered: Airflow's API knows the `moringa_weekly` DAG, unpaused,
   with the cron from config/pipeline.yaml (the DAG processor reads it from airflow/dags/).
2. Roles over real HTTP, against gunicorn as deployed: each user signs in through the login
   form (with its CSRF token), loads the dashboard and asks for the revenue view.
   viewer: no Revenue tab, 403 on revenue. finance: the tab, and KES 503.1M collected.
   Both see 18,400 leads on the funnel.

Passwords come from the environment or the .env file (DASHBOARD_<ROLE>_PASSWORD,
AIRFLOW_ADMIN_PASSWORD).
Exit code 0 when every check passes, 1 otherwise.
"""

from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FUNNEL_LEADS = "18,400"  # golden figure: people in the funnel (real data, as of 2026-11-20)
REVENUE_COLLECTED = "KES 503.1M"  # golden figure: collected, all intakes

FUNNEL_TILES = [("funnel-tiles", "children")]
REVENUE = [("revenue-tiles", "children"), ("revenue-chart", "children")]


def env_value(name: str, env_file: Path) -> str | None:
    if os.environ.get(name):
        return os.environ[name]
    if env_file.is_file():
        for line in env_file.read_text().splitlines():
            if line.startswith(f"{name}="):
                return line.split("=", 1)[1].strip()
    return None


def expected_schedule() -> tuple[str, str]:
    text = (ROOT / "config" / "pipeline.yaml").read_text()
    cron = re.search(r'^\s*cron:\s*"([^"]+)"', text, re.M).group(1)
    timezone = re.search(r"^\s*timezone:\s*(\S+)", text, re.M).group(1)
    return cron, timezone


# ----------------------------------------------------------------------------- Airflow


def airflow_token(api: str, password: str | None) -> str:
    """Airflow 3's REST API takes a bearer token, issued for the admin's user name and password."""
    request = urllib.request.Request(
        f"{api}/auth/token",
        data=json.dumps({"username": "admin", "password": password or ""}).encode(),
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        return json.load(response)["access_token"]


def check_schedule(api: str, password: str | None, timeout: float) -> list[str]:
    """The DAG processor registers the DAG shortly after start: retry until then."""
    cron, timezone = expected_schedule()
    deadline, last = time.monotonic() + timeout, "no answer"
    while time.monotonic() < deadline:
        try:
            request = urllib.request.Request(
                f"{api}/api/v2/dags/moringa_weekly",
                headers={"Authorization": f"Bearer {airflow_token(api, password)}"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                dag = json.load(response)
            summary = dag.get("timetable_summary") or ""
            if cron in summary and not dag.get("is_paused"):
                return [f"ok    Airflow: DAG 'moringa_weekly' active, scheduled '{cron}' ({timezone})"]
            last = f"paused={dag.get('is_paused')}, timetable={summary!r}"
        except (urllib.error.URLError, OSError, ValueError, KeyError) as exc:
            last = str(exc)
        time.sleep(3)
    return [f"FAIL  Airflow: no active 'moringa_weekly' DAG scheduled '{cron}' after {timeout:.0f}s: {last}"]


# ----------------------------------------------------------------------------- dashboard


class Browser:
    """A cookie-keeping HTTP client; a 4xx/5xx answer is returned, not raised."""

    def __init__(self, base: str):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar())
        )

    def request(self, path: str, data: bytes | None = None, headers: dict | None = None):
        request = urllib.request.Request(self.base + path, data=data, headers=headers or {})
        try:
            with self.opener.open(request, timeout=30) as response:
                return response.status, response.geturl(), response.read().decode()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.geturl(), exc.read().decode(errors="replace")

    def sign_in(self, user: str, password: str) -> bool:
        _, _, page = self.request("/login")
        token = re.search(r'name="csrf_token" value="([^"]+)"', page)
        if not token:
            return False
        form = urllib.parse.urlencode({"username": user, "password": password, "csrf_token": token.group(1)})
        status, url, _ = self.request("/login", data=form.encode())
        return status == 200 and url.rstrip("/").endswith("/dashboard")

    def callback(self, outputs: list[tuple[str, str]]):
        """POST a Dash callback request exactly as the browser does."""
        outs = [{"id": i, "property": p} for i, p in outputs]
        body = {
            "output": f"{outputs[0][0]}.{outputs[0][1]}"
            if len(outputs) == 1
            else ".." + "...".join(f"{i}.{p}" for i, p in outputs) + "..",
            "outputs": outs[0] if len(outs) == 1 else outs,
            "inputs": [{"id": "filters", "property": "data", "value": {}}],
            "changedPropIds": ["filters.data"],
            "state": [],
        }
        status, _, text = self.request(
            "/dashboard/_dash-update-component",
            data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"},
        )
        return status, text


def mark(ok: bool, text: str) -> str:
    return f"{'ok  ' if ok else 'FAIL'}  {text}"


def check_role(base: str, user: str, password: str | None) -> list[str]:
    if not password:
        return [f"FAIL  {user}: no DASHBOARD_{user.upper()}_PASSWORD in the environment or .env"]
    browser = Browser(base)
    if not browser.sign_in(user, password):
        return [f"FAIL  {user}: could not sign in through /login"]
    results = [f"ok    {user}: signed in through the login form"]
    finance = user == "finance"

    _, _, layout = browser.request("/dashboard/_dash-layout")
    has_tab = "revenue-chart" in layout
    results.append(mark(has_tab == finance, f"{user}: Revenue tab {'present' if has_tab else 'absent'}"))

    status, text = browser.callback(FUNNEL_TILES)
    ok = status == 200 and FUNNEL_LEADS in text
    results.append(mark(ok, f"{user}: funnel answers {status}, shows {FUNNEL_LEADS} leads: {ok}"))

    status, text = browser.callback(REVENUE)
    if finance:
        ok = status == 200 and REVENUE_COLLECTED in text
        results.append(mark(ok, f"{user}: revenue answers {status} with {REVENUE_COLLECTED}: {ok}"))
    else:
        ok = status == 403
        results.append(mark(ok, f"{user}: revenue refused with {status} (expected 403)"))
    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--web", default=f"http://localhost:{os.environ.get('WEB_PORT', '8050')}")
    parser.add_argument("--airflow", default=f"http://localhost:{os.environ.get('AIRFLOW_PORT', '8080')}")
    parser.add_argument("--env-file", type=Path, default=ROOT / ".env")
    parser.add_argument("--timeout", type=float, default=120, help="seconds to wait for the schedule")
    args = parser.parse_args(argv)

    lines = check_schedule(args.airflow, env_value("AIRFLOW_ADMIN_PASSWORD", args.env_file), args.timeout)
    for user in ("viewer", "finance"):
        lines += check_role(args.web, user, env_value(f"DASHBOARD_{user.upper()}_PASSWORD", args.env_file))
    print("\n".join(lines))
    failed = sum(line.startswith("FAIL") for line in lines)
    print(f"\n{len(lines) - failed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
