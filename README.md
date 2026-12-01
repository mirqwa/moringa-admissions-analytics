# Moringa BI: Admissions Funnel & Revenue

One trusted view of the admissions funnel and its link to revenue, rebuilt automatically every
Monday instead of by hand. Six messy source extracts go through a tested Python pipeline into a
PostgreSQL star schema, and from there to a Dash dashboard served by Flask.

- **Dashboard:** funnel, marketing efficiency and revenue (finance only), with shared filters.
- **Pipeline:** extract → transform → load → 21 data-quality checks → publish, run by an Airflow
  DAG on Mondays at 05:00 (Nairobi), with retries and Slack alerts.
- **Documents:** [data model](docs/data_model.md) · [performance at 1M rows](docs/performance.md)
  · [user guide](docs/user_guide.md) · [governance](docs/governance.md) ·
  [cloud design](docs/cloud_design.md) · [executive summary](docs/exec_summary.md) ·
  [requirements conflict](docs/requirements_conflict.md) ·
  [solution design (PDF)](docs/design/design_document.pdf) ·
  [build plan and log](docs/design/implementation_plan.md) · [demo walkthrough](docs/demo_walkthrough.md)

## Setup and run

**Requirements:** Git and Docker with Compose v2; nothing else is needed to run it. Allow
**about 8 GB of free disk** (the images take about 3.5 GB, mostly Airflow's, and building needs
room to unpack them) and **4 GB of memory** for Docker (the running stack uses about 1 GB).

```bash
git clone <this repository> moringa-bi && cd moringa-bi
cp .env.example .env               # placeholder secrets work locally (APP_ENV=development)
docker compose up --build          # first start downloads about 3 GB: 5-15 minutes
```

This starts the database, applies the migrations, runs the pipeline once (about 20 s), starts
Airflow with the weekly DAG, and serves:

| | URL | Sign in |
|---|---|---|
| Dashboard | http://localhost:8050 | `viewer`, `finance` or `admin`; the password is the `DASHBOARD_*_PASSWORD` value in `.env` (`change-me` from the example) |
| Airflow UI (the weekly DAG, runs, retries, task logs) | http://localhost:8080 | `admin`; the password is `AIRFLOW_ADMIN_PASSWORD` in `.env` (`change-me` from the example) |
| PostgreSQL | localhost:5433 | `POSTGRES_USER` / `POSTGRES_PASSWORD` in `.env` (`moringa` / `change-me` from the example) |

- **Run the pipeline again:** `docker compose run --rm pipeline`. It is idempotent: on the
  same files it changes nothing.
- **Run the weekly DAG now:** `make dag-run`, or **Trigger** in the Airflow UI.
- **Ports:** change `WEB_PORT`, `AIRFLOW_PORT` or `POSTGRES_PORT` in `.env` if they are taken.
  They listen on `127.0.0.1` only (`BIND_ADDRESS`), which keeps the database and Airflow's
  API off the network.
- **Database logins:** the dashboard and the pipeline connect with their own non-superuser
  logins (`WEB_DB_PASSWORD`, `PIPELINE_DB_PASSWORD`), which `migrate` creates. An existing
  `.env` needs these lines from `.env.example`; Compose stops with a clear message without them.
- **Production:** set `APP_ENV=production`. The app and `migrate` then refuse to start until
  every `change-me` is replaced. Sign-in is throttled: 5 failed attempts from one address in
  15 minutes block that address until the window passes.
- **Linux with Docker installed as a snap:** clone under your home folder, not `/tmp`; snap
  Docker can't mount `/tmp`.

**Without Docker for the app** (development: Python 3.10+, Docker only for the database):

```bash
python -m venv .venv && source .venv/bin/activate && make install
make db migrate      # PostgreSQL in Docker on port 5433, then the schema
make pipeline        # one run (moringa-pipeline run; --help for options)
make web             # dashboard on http://localhost:8050
```

**One step per process.** A scheduler whose tasks are separate processes runs a pipeline run
as `moringa-pipeline start` (prints the run ID), then `step extract|transform|load|publish
--run-id <ID>`, then `finish --run-id <ID>`. The steps share only the run ID and the database;
each holds the run lock while it works, and `load` runs the data-quality checks inside its
transaction, as `run` does. **Exit codes tell the scheduler what to do:** 0 done, 1 temporary
(retry), 3 permanent (don't retry: a failed critical check or a wrong-shape file), and 4 when
`finish` records a failed run, which it alerts once.

**Dependencies are locked.** `requirements/runtime.lock` (what the image installs) and
`requirements/dev.lock` (plus pytest and ruff, what CI installs) pin every package, including
indirect ones, to an exact version **with hashes**, so every build installs the same, verified
files. `pyproject.toml` keeps the version ranges.
- **After changing `pyproject.toml`:** run `make lock` (it resolves for Python 3.12, the
  version of the image and CI, inside the official image), run the tests, and commit the locks.
- **Updates** arrive as Dependabot pull requests each Monday (Python packages, GitHub Actions,
  the base image), so CI tests every update before it's merged.
- **CI runs `pip-audit`** on the runtime lock, and fails on any package with a known
  vulnerability.
- `make install` (Python 3.10+) installs from the ranges, for quick local development. For
  exactly what CI runs, use Python 3.12 and run
  `pip install --require-hashes -r requirements/dev.lock && pip install --no-deps -e .`.

## Testing

```bash
python -m venv .venv && source .venv/bin/activate && make install   # once (Python 3.10+)
make test            # the suite; needs the database running (docker compose up, or make db migrate)
make lint            # ruff
make smoke           # against the running stack (docker compose up)
```

The suite has 404 tests: unit tests for every cleaning rule, and integration tests that run the
real pipeline against throw-away databases and assert the final tables. They also cover the
marts' golden figures, the dashboard's roles and speed, retries and alerts when steps run as separate processes, erasure, and the 1M-row generator.
- Integration tests need the database (`make db`). If it can't be reached they are skipped
  with a printed reason, never silently.
- CI (`.github/workflows/ci.yml`) runs lint and the full suite against a Postgres service on
  every push, then builds the image and smoke-tests the whole compose stack, including a
  second, idempotent run.
- `make smoke` (`scripts/smoke_stack.py`, also run in CI) checks the running stack from the
  outside: Airflow has the weekly DAG, active, on the configured schedule, and over real HTTP a
  viewer is refused revenue (403, no tab) while finance gets it. The test suite can't check
  these, because it uses Flask's test client and no Airflow.
- `make dag-check` checks the DAG inside the Airflow image: it imports cleanly, has the right
  shape and schedule, takes its retries from `config/pipeline.yaml`, and treats exit code 3
  as "fail, don't retry". `make dag-run` triggers a whole run through Airflow's API and waits.
  Both run in CI.

## Architecture

```mermaid
flowchart LR
    F[CSV extracts<br/>data/raw] --> E[extract] --> R[(raw<br/>file versions)]
    R --> T[transform<br/>clean · identify · pseudonymise] --> S[(staging)]
    T -. bad rows + reason .-> J[(ops.rejects)]
    T -. contact details .-> P[(pii.person_contact)]
    S --> L[load: upsert] --> W[(dw star schema)]
    W --> C{21 data-quality<br/>checks}
    C -- critical fails --> X[roll back load<br/>alert Slack · red banner]
    C -- pass --> M[publish: refresh marts] --> K[(mart.*<br/>materialised views)]
    K --> D[Flask + Dash<br/>data-access layer] --> U[users by role]
    O[Airflow DAG<br/>Mon 05:00 EAT] -. one task per step .-> E
```

- **raw:** a copy of every distinct file version, as received. A version that is no longer
  current for any record is removed 24 months later (retention, `config/pipeline.yaml`).
- **staging:** cleaned rows plus pseudonymous person hashes. Rejected rows go to `ops.rejects`
  with a reason code.
- **dw:** the star schema: four facts (lead, application, payment, campaign spend) and five
  conformed dimensions (date, person, program as SCD Type 2, intake, campaign).
- **load:** dimensions, facts and the data-quality checks run in **one transaction**, so the
  dashboard sees the previous good state or the new one, never a mix.
- **mart:** six materialised views pre-aggregated for the dashboard, refreshed
  `CONCURRENTLY` only after the checks pass.
- **ops:** run log, step log with row counts, check results, alerts, the erasure register and
  the PII access log.
- **Logs:** one JSON line per step with the run ID and row counts, and no personal data.
  [`docs/sample_run.log`](docs/sample_run.log) is a complete first run.

```
src/pipeline/   extract.py · transform/ (pure cleaning functions) · load.py · quality.py · publish.py
                orchestrate.py (one run, in one process or one step per process) · cli.py · migrate.py
airflow/        Dockerfile · dags/moringa_weekly.py (the weekly DAG) · tests/check_dag.py
src/webapp/     app.py (Flask factory) · auth.py · data_access.py (all SQL) · dashboard.py · views/
sql/ddl/        numbered migrations (schema, roles, marts, tuning, erasure)
sql/queries/    the five analytical queries (Task 1.2) · sql/perf/: plans before/after tuning
config/         pipeline.yaml (schedule, retries) · alias tables · fx_rates.csv
scripts/        generate_scale_data.py · benchmark_queries.py
```

## Key design decisions

| Decision | Why | Rejected |
|---|---|---|
| Layers in PostgreSQL; cleaning in Python, aggregation in SQL | Three campaign-name formats and four date formats are clearer as unit-tested functions; aggregation belongs in SQL | All-SQL/dbt (harder to test the parsing); transforming in memory (no staging, no audit) |
| One fact per business process, conformed dimensions | Each question combines facts at a known grain, stated in each table's comment | One wide table (double-counts people across stages) |
| Program as **SCD Type 2**, fee version chosen by the **intake start date** | The March 2026 rename also changed the fee (200,000 → 210,000); both versions must remain | Type 1 (loses the old fee); two separate programs (breaks the trend) |
| **First-touch** attribution; latest record for person details | Matches "time from first contact" and what cost per lead measures | Last-touch (rewards retargeting); multi-touch (hard to explain) |
| Idempotent upserts on natural keys, file hashes, and the newest-**delivered** file version wins | Re-runs change nothing; a delta file merges; a re-sent older file becomes current again | Truncate and reload (no incremental loads; loses history) |
| Checks **inside** the load transaction; publish only after they pass | A critical failure rolls back, and leadership never sees bad data | Checking after publishing (the bad numbers are already on screen) |
| **Airflow 3** DAG, one task per step, each a `moringa-pipeline step` command | The standard scheduler most data teams already run; per-task retries, logs and a UI; exit codes decide what is retried | Prefect (lighter, less widely run); cron (no retries or visibility) |
| Marts as materialised views; Q1 and Q4 tuned by query rewrites, **no new indexes** | Measured at 1M rows: rewrites −23% and −27%; indexes < 7% ([performance](docs/performance.md)) | Partitioning (useful only at around 100M rows) |
| Dash inside a Flask factory; all SQL in `data_access.py`; cache keyed by run | One place to review queries; a new run invalidates the cache by itself | SQL in callbacks |
| Finance access enforced in the app **and** the database (`SET LOCAL ROLE`) | Hiding a tab isn't access control | App-only checks |
| Keyed **HMAC-SHA256** pseudonymisation; contact details in one restricted schema | Deterministic (de-duplication works) but not reversible without the key | Plain or salted hash (reversible by guessing); encryption in the warehouse (analysts would need keys) |

**Clarifications.** Moringa asked me to proceed with my own assumptions:
- **C-1:** missing campaign months are "not recorded", not zero. They are marked on the
  Marketing view and raise a data-quality warning.
- **C-2:** the 180 payments matching no student (KES 11.7M) count in no intake. They are shown
  as *unattributed*.
- **C-3:** outstanding fees apply to **enrolled** students only, at the fee in effect on the
  intake start date. Withdrawn students owe nothing.
- **C-4:** first-touch attribution for the roughly 450 people who came through several
  channels.

## Data cleaning rules

**Whole files are checked first, at extract** (`src/pipeline/extract.py`), before any row is
stored. The expected columns come from the `raw` table definitions (`sql/ddl/060_raw.sql`).

| A file is refused if… | Kind | Retried? |
|---|---|---|
| it is missing or empty, or a line has the wrong number of fields (cut off mid-copy) | not ready | yes: it may still be arriving |
| it has **fewer than half the rows of the last full export** of the same source (`extract.min_row_ratio` in `config/pipeline.yaml`) | not ready | yes |
| its header has a missing, extra, renamed or duplicate column, or it isn't UTF-8 | rejected | no: the alert goes out at once |

A refused file stops the run before anything reaches staging. A **delta file** (only new or
changed rows) is expected to be small: declare it with `--delta leads` (both
`moringa-pipeline run` and `moringa-pipeline step extract`). It is then not size-checked, and it never
becomes the reference for the next check. For a full export that genuinely shrank, confirm with
the source owner, then use `--accept-smaller leads`.

**Then rows and fields are cleaned, in transform.** Every rule is a pure function in `src/pipeline/transform/` with unit tests, and the alias
tables are CSV files in `config/` that the business can review. **Nothing is guessed.** A value
that can't be trusted is set to NULL and logged, or the row is quarantined in `ops.rejects` with
a reason code. Each file is reconciled: raw = staged + merged + quarantined + suppressed.

| Field | Rule |
|---|---|
| Email | Trim, lower-case, remove `+tag` (`Jane.Doe+web@X.com` → `jane.doe@x.com`). Malformed → ignored for identity (`BAD_EMAIL`) |
| Phone | Digits only, drop a leading `254` or `0`; a valid 9-digit Kenyan mobile → `+254XXXXXXXXX`, otherwise ignored (`BAD_PHONE`) |
| Person | Normalised email; otherwise the phone, linked to an email only if exactly one email uses that phone; neither → `MISSING_IDENTITY` |
| Dates | ISO, `DD/MM/YYYY`, `DD-MM-YYYY` (or `MM-DD` when the second number is > 12), `D Mon YYYY`; ambiguous dates are read day-first. After the run's as-of date → set to NULL and logged (`FUTURE_DATE`, 20 applications) |
| Program | `config/program_aliases.csv` maps each spelling to a lineage (SE, DS, CYB, UX); the version comes from the date. Unknown → `UNMAPPED_PROGRAM` |
| Channel and campaign | 20 source spellings → 9 channels; a parser reads the three campaign-name formats as (channel, program, month); a missing year → the latest spend month on or before the lead; offline names → unpaid campaigns |
| Status, type, currency | Trim and case-fold to the accepted values; anything else → `INVALID_STATUS` and similar |
| Spend | Currency from the symbol (`$`, `USD`, `Ksh`, `KSh.`), else from the column; separators removed |
| Money | KES = amount × rate from `config/fx_rates.csv` (USD = 129, dated rows supported); the rate is stored on every fact row |
| Duplicate leads | Every record is kept (`DUPLICATE_LEAD`, 1,600 records): `is_first_touch` drives attribution and `is_latest` drives person details (Q5) |
| Duplicate transactions | An exact repeat of an ID is merged (`DUPLICATE_TXN`, 284 rows, KES 18.25M); the same ID with different values → both quarantined (`CONFLICTING_TXN`) |
| Unknown payments | No matching application, lead or email → `UNKNOWN_STUDENT` (180 rows), reported as unattributed |
| Refunds | Stored negative; they reduce collected revenue and are never counted as payments |

**Data-quality checks** (`src/pipeline/quality.py`, results in `ops.dq_result`):
- **Critical:** keys not null and unique (pandera on staging, plus database constraints);
  referential integrity (foreign keys plus two cross-fact checks); accepted values;
  reconciliation of rows (source → staging → warehouse) and of money. Also any problem that
  would leave published figures wrong even in one row: **payment copies that disagree**
  (`CONFLICTING_TXN`), and **applications for an intake missing from `intakes.csv`**.
- **Graded:** reject rate per file (warning above 5%, critical above 20%); freshness of leads
  and payments (warning after 7 days, critical after 14).
- **Warnings:** business sanity checks (enrolled with no payment, overpaid, negative durations,
  missing campaign months, **refunds larger than payments**, and an application's **status
  moving back a stage** between deliveries, such as enrolled → applied). For the last one, the
  load keeps the old status in `fact_application.previous_status` as an audit trail.
- **The calendar extends itself:** the load adds any missing days to `dim_date` (seeded for
  2025–2027), so a 2028 date never blocks a load.

## Orchestration

**Why Airflow.** It is the scheduler most data teams already run and know, so the pipeline
is easy to operate and hand over: one DAG (`airflow/dags/moringa_weekly.py`), one task per step,
retries per task, every task's log in the UI. The cost is weight (four services, its own metadata
database), kept apart from the warehouse. Monday 05:00 (Nairobi) puts fresh numbers out before
the Monday meeting.

**How the DAG runs the pipeline.** `start → extract → transform → load (+ checks) → publish →
finish`. Each task runs `moringa-pipeline step <name> --run-id <ID>` from the pipeline's own
environment in the Airflow image, so Airflow's packages and ours never clash. Only the run ID
passes between tasks; the data passes through the database. One run at a time
(`max_active_runs=1`); `finish` runs whatever happened before it.

**Retry policy** (`config/pipeline.yaml`): connect 3 × 30 s · extract 3 × 5 min · transform
0 · load 2 × 2 min · publish 2 × 2 min · notify 3 × 30 s.
- Temporary problems are retried: the database restarting, or a file missing, cut off or too
  small because it is still being copied. A connection lost mid-run reconnects and finishes the
  same run.
- Deterministic failures are not retried, because they would fail the same way: a file with
  the wrong header, duplicate columns or a non-UTF-8 encoding, and a failed critical check.
  The step exits with code 3 and the task fails at once (`AirflowFailException`); exit 1
  (temporary) is retried.
- Overlapping runs are refused by an advisory lock.

**How a failure surfaces:**
1. The run is recorded as failed in `ops.pipeline_run`, with the step and error.
2. A Slack message goes to `SLACK_WEBHOOK_URL`. Without a webhook, the alert is logged and
   stored in `ops.alert`.
3. The dashboard shows a **red banner**: "Last refresh failed at …: showing data from …".
4. The DAG run is marked failed in the Airflow UI, with the failed task's log. `finish` sends
   the alert once. If the run could not even start (database unreachable), `finish` posts to
   Slack directly.

**Backfilling 12 months safely.**
1. Pause the DAG in Airflow and backfill into a copy of the warehouse, not production.
2. Run once per month, oldest first, with that month's extracts:
   `moringa-pipeline run --source-dir <month folder> --as-of <month end> --triggered-by backfill`.
   Each run is idempotent, so a failed month is simply re-run.
3. After each month, compare its reconciliation and check results with Finance's totals for
   that month.
4. Switch the dashboard over only after sign-off, then unpause the DAG.

The raw layer keeps every file version until 24 months after it was superseded, and the
daily backups keep older states, so any month in that window can be replayed later.

## Release and rollback

- **Every push:** CI runs lint and tests, builds the image and smoke-tests the stack. The
  image is tagged with the Git SHA.
- **dev → staging → production:** the **same image tag** is promoted unchanged. Staging runs
  on a recent copy of production data. The `migrate` service applies new migrations first,
  then the pipeline runs and the CI smoke checks are repeated before promotion.
- **Migrations are forward-only and backward-compatible:** add first, remove later. An edited
  migration is refused by checksum, so the previous image always works with the new schema.
- **Rolling back the code:** redeploy the previous image tag.
- **Rolling back data:** a bad load never publishes, because the checks roll it back. For
  anything that got through, re-run the pipeline on the previous file versions from raw, or
  restore the backup taken before the run.
- **Backups:** the `backup` service takes a `pg_dump` at start and then daily, keeping the
  newest 14 (`BACKUP_KEEP`, `BACKUP_INTERVAL_SECONDS`). `make backups` lists them, `make backup`
  takes one now, and `make restore FILE=<dump> CONFIRM=yes` restores the live database in one
  transaction. Dumps contain personal data, so each backup also saves the **erasure register**
  (HMACs only, merged and never shrunk), and **every restore re-applies it**: an old backup
  can't bring back someone erased since. `make backup-selftest`, also run in CI, proves both
  on throw-away databases.

## Known limitations and next steps (in priority order)

Ranked by risk: people's personal data and access first (1–2), then whether the numbers can be
trusted (3–7), then upkeep (8–10), then scale, which the measurements show is not needed yet
(11–14).

1. **Apply the erasure suppression list at extract as well as at transform.** Today, if a
   source system still sends an erased person, raw stores the file as received; the transform
   drops them, so they never reach the warehouse ([governance §5](docs/governance.md)).
2. **SSO instead of demo accounts.** There are three shared accounts with passwords in `.env`;
   `webapp/auth.py: authenticate()` is the hook for an OIDC provider.
3. **Week-over-week anomaly checks**, such as funnel rates or revenue moving more than a set
   %: the checks today validate each run on its own.
4. **Retention for contact details and run logs:** superseded raw file versions (24 months)
   and old rejects (12 months) are removed automatically after each run; deleting contact
   details 24 months after a person's last activity, and run logs after 12 months, is still
   only proposed in the governance doc.
5. **Dated exchange rates:** one static rate (USD = 129) is used; the rate table already
   supports dated rows.
6. **Deletions in the sources are not propagated:** a row missing from a later full export is
   kept, not deleted (only erasure deletes). Now that full and delta files are told apart,
   full exports could drive deletions, after agreeing the rule with the source owners.
7. **Email typos create a second person** (`jane@gmal.com` vs `jane@gmail.com`): HMAC
   identity matches exact normalised values only. Fuzzy matching would have to run on contact
   details inside the `pii` schema, a larger change.
8. **Replace the last two `dash_table.DataTable`s** (the sortable funnel and reconciliation
   tables), which Dash has deprecated, with `dash-ag-grid`; every other table is plain HTML.
9. **A smaller Airflow image:** it is the official Airflow image (2.4 GB) plus the pipeline's
   own environment. A slimmer base, or the pipeline as its own image run by Airflow's Docker
   operator, would cut it.
10. **Cohort retention** needs progression or attendance data, which the extracts don't
   include.
11. **Scale:** at 10× volume, refresh `mart_person_journey` for recent intakes only and
    partition `fact_lead` by month. Timings are from a laptop with default PostgreSQL settings.
12. **Transform only what changed:** at 10× volume a re-run on unchanged files still takes
    about 33 s, mostly the Python transform of every source. Skipping sources whose current
    file versions are unchanged since the last run would make that near zero.
13. **A source registry:** adding a source file today means editing the raw table, the
    expected columns, the transform and the load. One declared list of sources (file, keys,
    columns, target) would drive them, with the upserts generated from it.
14. **Compress the dashboard's JavaScript:** a browser's first visit downloads 6.9 MB
    uncompressed, which adds about 1 s on the 1M-row database (2.1–2.4 s for the funnel tab;
    later visits take 1.5 s). Turning on Dash's compression (`flask-compress`) or serving the
    assets from a CDN would cut it.

## About the commit history

- **26–27 Nov:** the scaffold, source data, solution design, build plan and Stage 1 were
  committed as they were made.
- **27 Nov:** Stages 2–13 were built in one session in a local working copy, each stage behind
  a test gate ([build plan and log](docs/design/implementation_plan.md)).
- **28 Nov:** a review of the pipeline and dashboard produced three improvements.
- **29–30 Nov:** that work was brought into this repository one component at a time, through
  **pull requests #1–#12**. Each passed CI before it was merged with a merge commit: lint, the
  full test suite and, from #6 on, a Docker smoke test of the whole stack. PRs #10–#12 are the
  28 Nov review improvements.

All dates are real. Each PR's description records what it brought in and how it was tested.
CI also found a problem the local setup could not: pandas 3 on Python 3.12 (PR #5).

## Use of AI tools

The design decisions were mainly mine: what to build and in what order, how to model and
clean the data, how to handle the ambiguous cases, which orchestrator to use (I switched from
Prefect to Airflow, which I know well enough to operate and explain), and how the work should be
reviewed (one pull request at a time, with real dates). I used Claude Code (Anthropic's coding
assistant) mainly to implement them: it wrote most of the code and tests, drafted the documents
from my decisions, and ran the checks and pull requests.

I verified the results myself:
- **Golden figures as gates.** Each stage had to match figures recomputed independently from
  the raw files, such as the May 2026 revenue and the 6% gap, before the next started. This
  caught two wrong figures from early profiling.
- **Tests and CI on every push:** 404 tests, the whole stack from a fresh checkout, a full
  Airflow run, and a backup-and-restore test.
- **Measurement, not claims:** timings at 1M rows, and the dashboard timed in a browser. One
  version was over 2 seconds and was fixed.
- **Hands-on checks:** I tested the running product step by step, checked both roles in the
  browser, and went through the data, pipeline stages and validation rules until I could
  explain each one.
