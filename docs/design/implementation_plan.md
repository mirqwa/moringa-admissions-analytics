# Implementation Plan

How the design (`design_document.pdf`, v0.2) will be built, **stage by stage**. Each stage ends with a **gate**: a set of checks that must pass before the next stage starts. A stage is committed only when its gate is green.

> Status: **Stage 1 complete** (GitHub CI run pending first push). Tick the boxes as each stage passes its gate.

---

## How we work

**Rules for every stage**

1. **Build the smallest thing that passes the gate.** No work from later stages leaks in.
2. **Tests are written with the code, not after.** Pure functions (cleaning rules) are written test-first.
3. **Gate = automated checks + a manual check.** Automated checks run with `make test` (and, from Stage 1, in CI). The manual check is a quick SQL query or screen we look at together.
4. **Small commits** in Conventional Commits style (`feat(transform): …`, `test(load): …`). Each commit leaves the tests green.
5. **If a gate fails, fix it in that stage.** We never carry a known failure forward.
6. **Explain as we go.** Every non-obvious line gets a short comment or docstring, so it can be defended in the live review.

**Test layers**

| Layer | What it covers | Speed | Needs Postgres? |
|---|---|---|---|
| Unit | Pure cleaning functions (emails, phones, dates, campaigns, currency, identity) | ms | No |
| Integration | Pipeline stages against a small hand-built fixture (~30 rows per file, one example of every known problem) | seconds | Yes |
| Golden | Full run on the real data; asserts the exact figures below | ~1 min | Yes |
| Manual | SQL spot checks, dashboard walkthrough | minutes | Yes |

Integration and golden tests are marked `@pytest.mark.integration` and skipped when no database is available, so `pytest` still runs on a machine without Docker.

### Golden numbers (expected results on the real data)

These come from the exploratory profiling done during design, using code separate from the pipeline. If the pipeline disagrees with a number, **we investigate which one is wrong** rather than editing the test to match.

| Check | Expected |
|---|---|
| Raw rows: leads / applications / payments / campaigns / program_fees / intakes | 20,000 / 6,000 / 8,990 / 285 / 5 / 7 |
| `dim_person` rows (18,400 from leads + 240 from applications with no lead) | 18,640 |
| `fact_lead` rows / first-touch rows | 20,000 / 18,400 |
| `fact_application` rows | 6,000 |
| Status: Enrolled / Admitted / Rejected / Withdrawn / Applied | 2,704 / 1,112 / 1,676 / 359 / 149 |
| Funnel totals: Admitted stage / Paid stage | 4,175 / 3,063 |
| Payments: 8,990 raw = 8,526 loaded + 284 duplicates + 180 unknown student | reconciles |
| Refund rows / refund total (KES) | 359 / −22,574,113.93 |
| Collected revenue, attributed, net of refunds (KES) | 503,103,698.44 |
| Collected revenue, May 2026 intake (KES) | 107,154,655 (±1) |
| Campaign spend rows / total (KES) | 285 / 7,693,841.96 |
| `FUTURE_DATE` issues / negative journey durations | 20 / 7 |

---

## Stage overview

| # | Stage | Brief tasks | Estimate | Gate in one line |
|---|---|---|---|---|
| 1 | Foundations: database, migrations, CI | 4.1 (part) | 1 h | `docker compose up db migrate` works; CI green |
| 2 | Warehouse schema (DDL) | 1.1 | 1.5 h | All tables and constraints exist; constraint tests pass |
| 3 | Cleaning functions | 2.2 | 2 h | Every cleaning rule has unit tests from real examples |
| 4 | Extract → raw | 2.1 | 0.5 h | Raw counts match files; re-run skips unchanged files |
| 5 | Transform → staging + rejects | 2.1, 2.2 | 1.5 h | Staging + rejects reconcile to source |
| 6 | Load → warehouse (idempotent, incremental) | 2.1 | 1.5 h | Golden numbers pass; second run changes nothing |
| 7 | Data quality, run log, alerts | 2.2, 2.3 | 1 h | Broken fixture fails loudly and raises an alert |
| 8 | Analytical queries and marts | 1.2 | 1.5 h | 5 queries return the golden figures |
| 9 | Dashboard | 3.1, 3.2 | 2.5 h | 3 views, filters, auth, <2 s, empty states |
| 10 | Orchestration and full Docker stack | 2.3, 4.1 | 1 h | One command starts everything; scheduled run works |
| 11 | Performance at 1M rows | 1.3 | 1 h | Before/after plans recorded; views still <2 s |
| 12 | Written deliverables | 3.3, 4.2, 4.3, 5.x | 1.5 h | Every required document complete |
| 13 | Final verification | All | 0.5 h | Fresh clone → README steps → everything works |
| | **Total** | | **~17 h** | |

The estimate is above the brief's 8–12 hours. Stages 1–10 are the **core slice** (working, tested, documented). If time runs short, Stage 11 scales down (fewer tuning variants) and Stage 12 documents are kept brief, and we record what was cut in the README's *Known limitations*. We never skip a gate to save time.

---

## Stage 1: Foundations: database, migrations, CI

**Goal:** a Postgres database that anyone can start with one command, a way to apply schema changes in order, and CI that runs on every push from the first real commit.

**Build**
- `docker-compose.yml` with `db` (postgres:16, healthcheck, named volume) and `migrate` services only.
- `sql/ddl/000_schemas.sql`: create the schemas `raw`, `staging`, `dw`, `mart`, `ops`, `pii`.
- `src/pipeline/migrate.py` (`moringa-migrate`): apply numbered `sql/ddl/*.sql` files in order, record each in `ops.schema_migrations`, skip ones already applied.
- `src/pipeline/config.py`: read settings from environment variables and `config/pipeline.yaml`; fail with a clear message if a required setting is missing.
- `tests/conftest.py`: a `db` fixture that creates a throw-away test database and runs the migrations.
- `.github/workflows/ci.yml`: ruff → pytest, with a Postgres service container.

**Gate**
- [x] `docker compose up db migrate` exits 0 and all six schemas exist (`\dn`).
- [x] Running `migrate` a second time applies nothing.
- [x] Unit test: config fails clearly when `POSTGRES_PASSWORD` is unset.
- [x] `make lint` and `make test` pass locally (11 tests: 6 unit, 5 integration, none skipped).
- [ ] CI passes on GitHub. *Workflow written and its YAML validated; confirm on the first push.*

**Notes from the build**
- The database is exposed on host port **5433** because 5432 is taken by a local Postgres; containers still use `db:5432`.
- The migration runner lives in the package (`pipeline.migrate`) rather than `scripts/`, so the Docker image can run it.
- Prefect **3** is pinned (current release); the design document says Prefect 2. Same approach, to be corrected in the design doc at Stage 10.
- Extra safety beyond the plan: an applied migration that is later edited is refused (checksum), a failing migration rolls back completely, and an advisory lock prevents two migrators running at once. Each has a test.

**Commits:** `build: add postgres service and migration runner`, `feat(config): load settings from env and yaml`, `ci: lint and test on every push`

---

## Stage 2: Warehouse schema (Task 1.1)

**Goal:** the complete star schema from design section 7 as DDL, with every constraint enforced by the database.

**Build**
- `sql/ddl/010_dimensions.sql`: `dim_date`, `dim_person`, `dim_program` (SCD2, `EXCLUDE` constraint against overlapping validity ranges, which needs the `btree_gist` extension), `dim_intake`, `dim_campaign`.
- `sql/ddl/020_facts.sql`: `fact_lead`, `fact_application`, `fact_payment`, `fact_campaign_spend`, with a **grain comment on each** (`COMMENT ON TABLE`), primary and foreign keys, `CHECK` constraints and indexes.
- `sql/ddl/030_ops.sql`: `pipeline_run`, `step_log`, `rejects`, `dq_result`, `alert`, `erasure_suppression`, `pii_access_log`.
- `sql/ddl/040_pii.sql`: `pii.person_contact`.
- `sql/ddl/050_roles.sql`: database roles `bi_pipeline`, `bi_viewer`, `bi_finance`, `pii_admin` and their grants.
- Seed `dim_date` (2025-01-01 to 2027-12-31) and unknown/"no campaign" members.
- `docs/data_model.md`: Mermaid ER diagram, naming conventions, data dictionary.

**Gate**
- [ ] Migrations apply cleanly to an empty database.
- [ ] Constraint tests (integration). Each must be **rejected** by the database:
  - an overlapping SCD2 program version;
  - a refund with a positive amount;
  - an application status outside the 5 accepted values;
  - a fact row pointing to a missing dimension key.
- [ ] Role test: `bi_viewer` cannot read `pii.person_contact` or revenue tables.
- [ ] Manual: the Mermaid diagram renders and matches the DDL.

**Commits:** one per migration file, plus `docs(model): add ER diagram and data dictionary`

---

## Stage 3: Cleaning functions (Task 2.2)

**Goal:** every rule in design section 6 as a small, pure, tested function. This is where most of the logic lives, so it is written **test-first**.

**Build** (`src/pipeline/transform/`)
- `normalise.py`: `normalise_email` (trim, lower-case, strip `+tag`), `normalise_phone` (E.164), `parse_date` (ISO, `DD/MM/YYYY`, `DD-MM-YYYY`, `MM-DD-YYYY` when the second number is >12, `D Mon YYYY`), `normalise_status`, `normalise_currency`, `normalise_payment_type`.
- `aliases.py` + `config/program_aliases.csv`, `config/channel_aliases.csv`: program → lineage, source → channel.
- `campaigns.py`: parse the three campaign-name formats → (channel, program, month), resolving missing years against the spend window; offline campaigns; "No campaign".
- `currency.py`: parse spend text (`Ksh 50,500`, `$387`, …); convert to KES using `config/fx_rates.csv`.
- `identity.py`: build identity keys and group records into people (email first, phone fallback).

**Gate**
- [ ] Unit tests use **real problem values copied from the data**, for example:
  - `ULE.KIMANI7@MAILBOX.EXAMPLE` and `ule.kimani7+web@mailbox.example` → the same email.
  - All 6 phone formats → `+254…`.
  - `11-25-2025` → 25 Nov; `05/03/2026` → 5 Mar (day-first); `1 Dec 2025` → 1 Dec.
  - `FB_Jan_DS`, `facebook-data-science-2026-01`, `Facebook January - Data Science` → the same (channel, program, month).
  - `KSh. 39,000` → 39,000 KES; `$387` → 49,923 KES.
  - `' Enrolled '`, `ENROLLED` → `enrolled`; `CYBER`, `Cyber Security` → Cybersecurity.
- [ ] Unknown inputs (unmapped program, unparseable date) return an explicit "invalid" result, never a silent guess.
- [ ] Every distinct raw value in the real files maps successfully (a test loops over the real distinct values of program, source, status, currency and spend format).
- [ ] `make test` runs the unit tests in under 5 s, with no database.

**Commits:** one per module (`feat(transform): normalise emails with plus-addressing`, …), each including its tests.

---

## Stage 4: Extract → raw (Task 2.1)

**Goal:** copy each source file into the `raw` schema exactly as received, with lineage columns, and skip files already loaded.

**Build**
- `extract.py`: read each CSV **as text** (no type inference); add `_run_id`, `_source_file`, `_file_hash` (SHA-256), `_row_num`, `_loaded_at`; append to `raw.<name>`.
- Skip a file when `(file name, hash)` is already in a successful run.
- `logging_utils.py`: JSON logs with `run_id`, `step`, `rows_in`, `rows_out`, `duration_ms`.
- `cli.py`: `moringa-pipeline run --steps extract`.

**Gate**
- [ ] Integration: raw row counts equal the golden raw counts.
- [ ] Integration: values are byte-for-byte identical to the file (e.g. `"Ksh 50,500"` is still text, and leading zeros in phones are preserved).
- [ ] Integration: a second run on the same files skips all of them; a run on a changed file loads only that file.
- [ ] Manual: log output shows one JSON line per file with row counts.

**Commits:** `feat(extract): load source files into raw with lineage`, `feat(logging): structured logs with run id and row counts`

---

## Stage 5: Transform → staging + rejects (Tasks 2.1, 2.2)

**Goal:** apply the Stage 3 functions to the newest raw batch, write clean typed tables to `staging`, and send every problem row to `ops.rejects` with a reason code.

**Build**
- `transform/pipeline.py`: raw → DataFrames → cleaning functions → `staging.leads`, `staging.applications`, `staging.payments`, `staging.campaign_spend`, `staging.persons`.
- Duplicate handling: exact transaction duplicates are merged (`DUPLICATE_TXN`); same ID with different values are quarantined (`CONFLICTING_TXN`).
- Resolution: applications via `lead_id` then email; payments via `application_id` then email; otherwise `UNKNOWN_STUDENT`.
- Future dates → field set to NULL and logged `FUTURE_DATE`.
- pandera schemas for each staging table (types, not-null, accepted values).

**Gate**
- [ ] Integration (fixture): each seeded problem row ends up where the design says (merged, quarantined or fixed) with the right reason code.
- [ ] Golden: rejects contain 284 `DUPLICATE_TXN`, 180 `UNKNOWN_STUDENT`, 20 `FUTURE_DATE`.
- [ ] Golden: per-file reconciliation: raw rows = staging rows + merged + quarantined (payments 8,990 = 8,526 + 284 + 180).
- [ ] Golden: 18,640 people in `staging.persons`.
- [ ] pandera validation passes on real data; a deliberately broken DataFrame fails it.
- [ ] Manual: browse `ops.rejects` and check that a few reasons and raw records make sense.

**Commits:** `feat(transform): build staging tables from raw`, `feat(transform): quarantine problem rows with reason codes`, `feat(quality): pandera schemas for staging`

---

## Stage 6: Load → warehouse (Task 2.1)

**Goal:** fill the star schema from staging, idempotently, with incremental upserts, inside one transaction.

**Build**
- `load.py`:
  - dimensions: upsert people (by `person_hash`), intakes and campaigns; SCD2 merge for programs (close the old version, open the new one);
  - facts: `INSERT … ON CONFLICT (natural key) DO UPDATE … WHERE (row) IS DISTINCT FROM (excluded)`;
  - `pii.person_contact` filled from staging (the only place names, emails and phones are stored).
- Person hash: HMAC-SHA256 with `PII_HMAC_KEY`.
- The whole load runs in one transaction.

**Gate**
- [ ] Golden: every warehouse number in the golden table matches.
- [ ] **Idempotency:** run twice; a table-by-table checksum (row count + hash of all rows) is identical after both runs.
- [ ] **Incremental:** load a fixture file containing 1 changed lead (new `updated_at`) and 1 new lead; exactly 1 row is updated and 1 inserted, and nothing else changes.
- [ ] **SCD2:** a fixture fee change produces a closed old version and a new current version, with no overlap.
- [ ] **Atomic:** an error injected half-way through the load leaves the warehouse exactly as before.
- [ ] Manual: `SELECT * FROM dw.dim_program` shows the SE → Full-Stack SE history.

**Commits:** `feat(load): upsert dimensions with SCD2 programs`, `feat(load): idempotent fact upserts`, `test(load): idempotency and incremental loads`

---

## Stage 7: Data quality, run log and alerts (Tasks 2.2, 2.3)

**Goal:** the pipeline checks itself, records every run, and fails loudly when something critical breaks.

**Build**
- `quality.py`: SQL checks from design section 9 (not-null and unique keys, referential integrity, accepted values, row-count reconciliation, freshness, sanity checks). Results go to `ops.dq_result` with a severity.
- A critical failure rolls back the load transaction and marks the run failed.
- `ops.pipeline_run` + `ops.step_log`: start and end, status, row counts per step.
- `alerts.py`: post to `SLACK_WEBHOOK_URL` if set; otherwise write to `ops.alert` and the log.
- `cli.py`: full run (`extract → transform → load → checks`), exit code ≠ 0 on failure.

**Gate**
- [ ] Golden: a clean run passes all critical checks. The expected warnings appear (15 missing campaign-months, 7 negative durations).
- [ ] Integration: a **broken fixture** (a payment pointing to a deleted application, or an unknown status) makes the run fail with exit code ≠ 0; the warehouse is unchanged; an alert row is written; the alert payload names the failed check.
- [ ] Integration: a stub Slack webhook (local HTTP test server) receives the alert JSON.
- [ ] Freshness check flags a run whose `as_of` date is 20 days after the newest data.
- [ ] Manual: `ops.pipeline_run` shows the success and the failure, with row counts.

**Commits:** `feat(quality): sql data-quality checks with severities`, `feat(ops): pipeline run log`, `feat(alerts): slack webhook with fallback`

---

## Stage 8: Analytical queries and marts (Task 1.2)

**Goal:** the five required queries in plain SQL, and the marts the dashboard reads. The metric definitions in design section 5 are implemented exactly here.

**Build**
- `sql/queries/q1_funnel.sql` … `q5_duplicate_leads.sql` (CTEs and window functions: `ROW_NUMBER`, rolling `AVG … ROWS BETWEEN 2 PRECEDING`, `percentile_cont`).
- `sql/ddl/060_marts.sql`: materialised views `mart_funnel`, `mart_marketing`, `mart_revenue`, `mart_person_journey`, `mart_reconciliation`, each with a unique index (needed for `REFRESH … CONCURRENTLY`).
- Refresh step added to the pipeline after the checks pass.

**Gate**
- [ ] Golden: Q1 totals give 18,400 leads → 6,000 applications → 4,175 admitted → 3,063 paid.
- [ ] Golden: Q3 for May 2026 = 107,154,655 KES collected; total attributed = 503,103,698.44.
- [ ] Q2: spend total equals 7,693,841.96 KES; unpaid channels show NULL cost, not 0; rolling average checked by hand for one channel.
- [ ] Q4: medians and P90s are non-negative; 7 excluded people are counted.
- [ ] Q5: returns one survivor per duplicated email, the one with the latest `updated_at` (checked against a fixture).
- [ ] Marts equal the corresponding queries (a test compares them row by row).
- [ ] Manual: read each query top to bottom; it should be explainable line by line.

**Commits:** one per query, then `feat(mart): materialised views for dashboard`

---

## Stage 9: Dashboard (Tasks 3.1, 3.2)

**Goal:** a Flask app with Dash inside it that a department head can use without help.

**Build** (in this order, checking each in the browser)
1. `create_app()` Flask factory, health endpoint, Dash mounted at `/dashboard/`.
2. `data_access.py`: one named function per chart, parameterised SQL against marts only, cached by (function, filters, latest run_id).
3. Header on every page: "Data last refreshed" + pipeline status from `ops.pipeline_run`.
4. Shared filters (intake, program, date range) stored in `dcc.Store`.
5. Views: Admissions funnel → Marketing efficiency → Revenue.
6. Loading states (`dcc.Loading`), empty states ("No data for these filters").
7. Flask-Login with `viewer` / `finance` / `admin`; the Revenue tab and its callbacks are blocked for non-finance users; matching database role per user.

**Gate**
- [ ] Unit: each `data_access` function returns the expected columns for a sample filter (against the test database).
- [ ] Integration (Flask test client): `/dashboard/` redirects to login when logged out; a `viewer` gets 403 on revenue callbacks; a `finance` user gets data.
- [ ] Golden: funnel totals and May 2026 revenue on screen match Stage 8.
- [ ] Each view renders in **<2 s** (timed in the browser and in a test that times the data calls).
- [ ] Manual walkthrough: every chart has a title, labelled axes and units; a filter combination with no data shows the empty message; the pipeline-failed banner shows when the last run failed.
- [ ] No SQL outside `data_access.py` (checked with a `grep` in CI).

**Commits:** one per numbered build step above.

---

## Stage 10: Orchestration and full Docker stack (Tasks 2.3, 4.1)

**Goal:** `docker compose up` starts the database, runs the pipeline and serves the dashboard; the weekly schedule and retries work.

**Build**
- `flows/weekly.py`: Prefect flow wrapping the pipeline steps as tasks, with the retry policy from design section 9 and an `on_failure` hook that calls `alerts.py`. Schedule: Monday 05:00 Africa/Nairobi.
- `Dockerfile` (one image, multi-stage, non-root user) used by `pipeline` and `web`.
- Full `docker-compose.yml`: `db` → `migrate` → `pipeline` (runs once, then serves the schedule) → `web` (gunicorn).
- CI: add the `docker build` step.

**Gate**
- [ ] From a fresh clone: `cp .env.example .env && docker compose up --build` → dashboard reachable with data, without any other step.
- [ ] `docker compose run pipeline` a second time: success, no data changes (idempotency again, now in containers).
- [ ] Forced failure (stop `db` during a run): Prefect retries as configured, then marks the run failed and fires the alert hook.
- [ ] CI: lint + tests + Docker build all green.

**Commits:** `feat(flows): prefect weekly flow with retries`, `build: dockerfile and full compose stack`, `ci: add docker build`

---

## Stage 11: Performance at 1M rows (Task 1.3)

**Goal:** prove the design holds at 1M+ rows and document the tuning.

**Build**
- `scripts/generate_scale_data.py`: seeded synthetic data (≥1M leads with proportional applications and payments) loaded into a separate `perf` database.
- Run all five queries with `EXPLAIN (ANALYZE, BUFFERS)`; pick the slowest **by measurement**.
- Tune: indexes first, then a materialised view if still needed.
- `docs/performance.md`: before/after plans, timings, and the 5–8 line explanation of trade-offs (write cost, storage, refresh, staleness).

**Gate**
- [ ] `perf` database has ≥1,000,000 rows in the largest fact.
- [ ] Before and after plans are saved in `sql/perf/` and the improvement is reported with numbers.
- [ ] Dashboard pointed at `perf`: every view still renders in <2 s.

**Commits:** `feat(scripts): generate 1M-row scale dataset`, `perf: tune slowest query`, `docs(perf): record plans and trade-offs`

---

## Stage 12: Written deliverables (Tasks 3.3, 4.2, 4.3, 5.1–5.3)

**Goal:** every document the brief asks for, written from what was actually built.

| Document | Source material |
|---|---|
| `docs/user_guide.md` | Design section 5 definitions, copied from the mart SQL comments |
| `docs/governance.md` | Design section 12 + erasure runbook (~200 words) + one concrete SQL example |
| `docs/cloud_design.md` | Under 300 words, with a rough monthly cost |
| `docs/exec_summary.md` | Findings from the real dashboard, in plain language |
| `docs/requirements_conflict.md` | The 6% analysis (150–250 words) |
| `README.md` | Setup, architecture, decisions (incl. clarifications C-1–C-4), data cleaning rules, orchestration, release and rollback, limitations, AI-use note |

**Gate**
- [ ] Every item in the brief's submission checklist ticks off against a file.
- [ ] Word limits respected (checked with `wc -w`).
- [ ] Every metric definition in the user guide matches the SQL (checked side by side).
- [ ] Manual: read the exec summary as a non-technical reader, looking for any jargon.

**Commits:** one per document.

---

## Stage 13: Final verification

**Goal:** prove the submission works on a clean machine, exactly as a reviewer will run it.

- [ ] Fresh clone into a new folder; follow **only** the README, step by step.
- [ ] `docker compose up --build` → dashboard with data; log in as viewer and as finance.
- [ ] `make test` passes; CI passes on the final commit.
- [ ] `git log` reads as a clear story; no secrets in history (`git log -p | grep -i -E "password|secret|key="` reviewed).
- [ ] Rehearse the 25-minute demo: one stakeholder question traced from source data → pipeline → warehouse → chart.
- [ ] Optional: record the 5-minute screen recording.

---

## Progress log

| Date | Stage | Result | Notes |
|---|---|---|---|
| 2026-11-27 | 0: Scaffold, data, design | ✅ | 3 commits; clarifications C-1–C-4 adopted |
| 2026-11-27 | 1: Foundations | ✅ (CI on GitHub pending) | 11 tests green; DB on port 5433 |
