"""Measure the five analytical queries, the mart refresh and the dashboard on the perf database.

    python scripts/benchmark_queries.py --label before     # plans and timings -> sql/perf/before/
    python scripts/benchmark_queries.py --label after

For each query in sql/queries/ (Q1-Q5): one warm-up run, then `--runs` runs of
EXPLAIN (ANALYZE, BUFFERS). The plan of the MEDIAN run is saved as
sql/perf/<label>/<query>.txt, with every run's time in its header. Warm runs are
what the weekly job and an analyst see; the warm-up keeps one cold cache from
deciding the result.

Also measured:
- the weekly publish step: REFRESH MATERIALIZED VIEW CONCURRENTLY of every mart;
- the dashboard: every callback through the real Flask app, signed in as finance,
  with the result cache cleared before each call (the first view after a run).

Everything goes to sql/perf/<label>/summary.md (a table) and summary.json.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from psycopg import sql

from pipeline.config import PROJECT_ROOT, load_settings
from pipeline.publish import MARTS

QUERIES = PROJECT_ROOT / "sql" / "queries"
OUT = PROJECT_ROOT / "sql" / "perf"
TABLES = (
    "dw.dim_person",
    "dw.fact_lead",
    "dw.fact_application",
    "dw.fact_payment",
    "mart.mart_person_journey",
)

# Each dashboard callback, by its outputs (as in tests/integration/test_webapp.py).
CALLBACKS = {
    "funnel tiles": [("funnel-tiles", "children")],
    "funnel chart": [("funnel-chart", "children")],
    "funnel by channel": [("funnel-channel-chart", "children")],
    "time to convert": [("funnel-time-chart", "children")],
    "funnel table": [("funnel-table", "children")],
    "marketing by channel": [
        ("marketing-cpl-chart", "children"),
        ("marketing-cpe-chart", "children"),
        ("marketing-unpaid", "children"),
    ],
    "marketing trend": [("marketing-trend-chart", "children")],
    "revenue": [("revenue-tiles", "children"), ("revenue-chart", "children")],
    "reconciliation": [("revenue-reconciliation", "children")],
}


def explain(conn: psycopg.Connection, query: str) -> tuple[float, str]:
    rows = conn.execute(f"EXPLAIN (ANALYZE, BUFFERS) {query}").fetchall()
    plan = "\n".join(r[0] for r in rows)
    return float(re.search(r"Execution Time: ([\d.]+) ms", plan).group(1)), plan


def bench_queries(conn: psycopg.Connection, runs: int, out: Path) -> dict[str, dict]:
    results = {}
    for path in sorted(QUERIES.glob("q*.sql")):
        query = path.read_text()
        explain(conn, query)  # warm-up
        timed = [explain(conn, query) for _ in range(runs)]
        ordered = sorted(timed, key=lambda t: t[0])
        median_ms, plan = ordered[len(ordered) // 2]
        times = [round(t, 1) for t, _ in timed]
        header = f"-- {path.name}: median {median_ms:.1f} ms of {runs} runs {times}\n"
        (out / f"{path.stem}.txt").write_text(header + plan + "\n")
        results[path.stem] = {"median_ms": round(median_ms, 1), "runs_ms": times}
        print(f"  {path.stem:<28} median {median_ms:9.1f} ms   {times}")
    return results


def bench_refresh(conn: psycopg.Connection, runs: int) -> dict[str, float]:
    results = {}
    for mart in MARTS:
        stmt = sql.SQL("REFRESH MATERIALIZED VIEW CONCURRENTLY mart.{}").format(sql.Identifier(mart))
        times = []
        for _ in range(runs):
            t0 = time.perf_counter()
            conn.execute(stmt)
            times.append((time.perf_counter() - t0) * 1000)
        results[mart] = round(statistics.median(times), 1)
        print(f"  refresh {mart:<20} median {results[mart]:9.1f} ms")
    results["total"] = round(sum(results.values()), 1)
    return results


def bench_dashboard(database_url: str, runs: int) -> dict[str, float]:
    from webapp import data_access
    from webapp.app import create_app

    password = "benchmark"
    app = create_app(
        {
            "DATABASE_URL": database_url,
            "SECRET_KEY": "benchmark",
            "USER_ENV": {"DASHBOARD_FINANCE_PASSWORD": password},
            "TESTING": True,
        }
    )
    client = app.test_client()
    token = re.search(r'name="csrf_token" value="([^"]+)"', client.get("/login").get_data(as_text=True))
    login = {"username": "finance", "password": password, "csrf_token": token.group(1)}
    assert client.post("/login", data=login).status_code == 302, "benchmark login failed"

    results = {}
    for name, outputs in CALLBACKS.items():
        body = {
            "output": outputs[0][0] + "." + outputs[0][1]
            if len(outputs) == 1
            else ".." + "...".join(f"{i}.{p}" for i, p in outputs) + "..",
            "outputs": [{"id": i, "property": p} for i, p in outputs],
            "inputs": [{"id": "filters", "property": "data", "value": {}}],
            "changedPropIds": ["filters.data"],
            "state": [],
        }
        if len(outputs) == 1:
            body["outputs"] = body["outputs"][0]
        times = []
        for _ in range(runs):
            with app.app_context():
                data_access.cache.clear()  # cold: the first view after a pipeline run
            t0 = time.perf_counter()
            response = client.post("/dashboard/_dash-update-component", json=body)
            times.append((time.perf_counter() - t0) * 1000)
            assert response.status_code == 200, (name, response.status_code)
        results[name] = round(statistics.median(times), 1)
        print(f"  dashboard {name:<22} median {results[name]:9.1f} ms")
    data_access._engine.dispose()
    return results


def write_summary(out: Path, label: str, meta: dict, queries: dict, refresh: dict, dashboard: dict) -> None:
    query_rows = queries.items()
    lines = [
        f"# Benchmark: {label}",
        "",
        f"{meta['measured_at']} · PostgreSQL {meta['server_version']} · database `{meta['database']}`",
        "",
        "| Table | Rows |",
        "|---|---:|",
        *[f"| {t} | {n:,} |" for t, n in meta["rows"].items()],
        "",
        "| Query | Median (ms) | Runs (ms) |",
        "|---|---:|---|",
        *[f"| {q} | {r['median_ms']:,.1f} | {', '.join(map(str, r['runs_ms']))} |" for q, r in query_rows],
        "",
        "| Mart refresh (CONCURRENTLY) | Median (ms) |",
        "|---|---:|",
        *[f"| {m} | {t:,.1f} |" for m, t in refresh.items()],
        "",
        "| Dashboard callback (cold cache) | Median (ms) |",
        "|---|---:|",
        *[f"| {c} | {t:,.1f} |" for c, t in dashboard.items()],
        "",
    ]
    (out / "summary.md").write_text("\n".join(lines))
    payload = {"meta": meta, "queries": queries, "refresh_ms": refresh, "dashboard_ms": dashboard}
    (out / "summary.json").write_text(json.dumps(payload, indent=2) + "\n")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--label", required=True, help="e.g. before or after: the folder under sql/perf/")
    parser.add_argument("--database", default="moringa_perf")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PERF_POSTGRES_PORT", 5434)))
    parser.add_argument("--runs", type=int, default=5)
    parser.add_argument("--skip-dashboard", action="store_true")
    args = parser.parse_args(argv)

    os.environ["POSTGRES_PORT"] = str(args.port)  # real environment variables win over .env
    settings = load_settings()
    out = OUT / args.label
    out.mkdir(parents=True, exist_ok=True)

    with psycopg.connect(settings.db.conninfo(database=args.database), autocommit=True) as conn:
        meta = {
            "label": args.label,
            "database": args.database,
            "measured_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
            "server_version": conn.execute("SHOW server_version").fetchone()[0],
            "rows": {
                t: conn.execute(sql.SQL("SELECT count(*) FROM {}").format(sql.SQL(t))).fetchone()[0]
                for t in TABLES
            },
        }
        print(f"Benchmark '{args.label}' on {args.database}: {meta['rows']['dw.fact_lead']:,} lead records")
        queries = bench_queries(conn, args.runs, out)
        refresh = bench_refresh(conn, max(1, args.runs // 2))

    dashboard = {}
    if not args.skip_dashboard:
        dashboard = bench_dashboard(settings.db.url(database=args.database), args.runs)

    write_summary(out, args.label, meta, queries, refresh, dashboard)
    print(f"\nSaved to {out.relative_to(PROJECT_ROOT)}/")
    return 0


if __name__ == "__main__":
    sys.exit(main())
