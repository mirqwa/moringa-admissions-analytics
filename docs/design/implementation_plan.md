# Implementation Plan

How the design (`design_document.pdf`, v0.3 after the build) will be built, **stage by stage**. Each stage ends with a **gate**: a set of checks that must pass before the next stage starts. A stage is committed only when its gate is green.

> Status: **Stage 13 verified on the working tree; commits, push and the GitHub CI run are pending (user's call)** (GitHub CI run and Stage 2 diagram render check pending). Tick the boxes as each stage passes its gate.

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
| Collected revenue, May 2026 intake (KES) | 107,154,654.87 *(profiling said 107,154,655 ±1; exact value confirmed in Stage 5)* |
| Campaign spend rows / total (KES) | 285 / **8,890,330.00** *(corrected in Stage 5: profiling misread `KSh. 39,000` as 0.39 KES in 42 rows)* |
| `FUTURE_DATE` issues / negative journey durations | 20 / **0** *(corrected in Stage 5: profiling skipped the phone fallback; with it, all 7 apparent negatives belong to people whose first lead came earlier)* |
| Rejects: `DUPLICATE_LEAD` (flagged) | 1,600 (20,000 lead records − 18,400 people) |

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
- [x] Migrations apply cleanly to an empty database, and to the running Docker database (re-run applies nothing).
- [x] Constraint tests (integration). Each is **rejected** by the database:
  - [x] an overlapping SCD2 program version (`ExclusionViolation`);
  - [x] a refund with a positive amount, and a wrong KES conversion;
  - [x] an application status outside the 5 accepted values (including un-normalised `'Enrolled '`);
  - [x] a fact row pointing to a missing dimension key, and a payment for an unknown application;
  - [x] extra: decided application with no decision date; decision before application; two first-touch leads for one person; spend month not on the 1st; unknown reject reason; malformed person hash.
- [x] Role tests: `bi_viewer` cannot read `pii.person_contact`, `ops.rejects` or `dw.fact_payment`; `bi_finance` can read payments; contact details only via `pii.reidentify()`, which logs who/when/why and refuses a reason shorter than 10 characters.
- [x] Structure tests: every `dw` table states its grain; every foreign-key column is indexed; `dim_date` covers 2025-01-01 to 2027-12-31 (1,095 days).
- [x] Extra: a test fails if the ER diagram in `docs/data_model.md` drifts from the database (9 tables, 79 columns).
- [ ] Manual: view the Mermaid diagram (GitHub or VS Code preview) and confirm it renders. *Rendering it locally was blocked by a tool permission; the drift test confirms its content.*

Result: **44 tests pass** (6 unit, 38 integration), none skipped.

**Notes from the build** (deviations from the design, all recorded in `docs/data_model.md`)
- No `bi_pipeline` role: the pipeline connects as the database owner, which already owns every table. Roles are `bi_viewer`, `bi_finance` (inherits viewer) and `pii_admin`.
- `expected_fee_kes` is **not stored** on `fact_application`; the revenue mart calculates it from the program version and status, so it can't go stale.
- Reason codes are a reference table (`ops.reason_code`) with descriptions, not a hard-coded list.
- `fact_application.lead_id` is not a foreign key (127 point to leads that don't exist); `has_matching_lead` flags them. `fact_payment.application_id` **is** a foreign key.
- Program validity is half-open: `valid_from` inclusive, `valid_to` exclusive.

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
- [x] Unit tests use **real problem values copied from the data**, for example:
  - `ULE.KIMANI7@MAILBOX.EXAMPLE` and `ule.kimani7+web@mailbox.example` → the same email.
  - All 6 phone formats → `+254…` (plus Safaricom `01…` numbers).
  - `12-13-2025` → 13 Dec; `01/12/2025` → 1 Dec (ambiguous, day-first); `1 Dec 2025` → 1 Dec.
  - `FB_Jan_DS`, `facebook-data-science-2026-01`, `Facebook January - Data Science` → the same (channel, program, month).
  - `KSh. 39,000` → 39,000 KES; `$387` → USD; 387.60 USD → 50,000.40 KES.
  - `' Enrolled '`, `ENROLLED` → `enrolled`; `CYBER`, `Cyber Security` → CYB.
- [x] Unknown inputs (unmapped program, unparseable date, unknown campaign format, conflicting currency) raise `CleaningError` with a reason code, never a silent guess.
- [x] Every distinct raw value in the real files cleans successfully: programs, sources, statuses, payment types, currencies, emails, phones, all dates, amounts, spend, and every lead campaign.
- [x] Extra: lead campaigns split exactly as profiling found (10,995 paid / 2,949 offline / 6,056 none); every paid campaign joins to a campaign in the marketing sheet; campaign channel always equals the lead's source channel; the sheet has 25 campaigns × 12 months minus 15 missing.
- [x] Extra: every reason code the code can raise exists in `ops.reason_code` (static check).
- [x] Unit tests run in **0.5 s** with no database (144 unit tests). Full suite: **182 passed**.

**Notes from the build**
- Tests were written **alongside** each module rather than strictly before it.
- New reason codes `BAD_EMAIL` and `BAD_PHONE` (migration `031_reason_codes_contact.sql`, applied). They are *flagged*, not quarantined: Stage 5 drops the bad field and keeps the row if the person can still be identified.
- Offline campaigns (Open Day, Referral Program, …) are listed in `config/offline_campaigns.csv`, so a new free-text campaign is quarantined rather than silently treated as offline.
- A month without a year resolves to the latest such month on or before the lead's created month. This needs no spend window, unlike the design's wording; the result is the same on this data.
- Identity: an email-less record joins an emailed person only if its phone belongs to exactly one email; a phone shared by several emails is never merged (no guessing).
- Program aliases include campaign-code tokens (`cs` → Cybersecurity, `ux` → UI/UX), all in `config/program_aliases.csv`.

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
- [x] Integration: raw row counts equal the golden raw counts (20,000 / 6,000 / 8,990 / 285 / 5 / 7).
- [x] Integration: values are identical to the file. Every row of all six files is compared in full; spot checks confirm `"Ksh 50,500"` stays text, `0109 428 614` keeps its leading zero, `'Enrolled '` keeps its trailing space, and both copies of duplicate T-88122 are kept.
- [x] Integration: a second run skips every file; a changed file is loaded as a new batch beside the old one (append-only), and only that file is loaded.
- [x] Extra: a header with a missing, extra, renamed or duplicated column fails loudly and loads nothing; reordered columns are accepted; a row with the wrong number of fields rolls back the whole file; a missing file fails.
- [x] Extra: even if the skip check were bypassed, the database refuses to load the same file version twice (primary key on file hash + row number).
- [x] CLI: `moringa-pipeline run --steps extract` writes JSON log lines, all carrying the same `run_id`, with `rows_in`, `rows_out` and `duration_ms` per file; it exits 1 and marks the run `failed` on error; an unknown step is refused.
- [x] Manual: run twice against the Docker database. Run 1 loaded all six files in 0.6 s; run 2 skipped all six. `ops.source_file` and `ops.pipeline_run` show both runs.

Result: **205 tests pass** (144 unit, 61 integration), none skipped.

**Notes from the build**
- The raw tables' columns are the single definition of each file's expected header (`sql/ddl/060_raw.sql`); the extractor reads them from the database rather than keeping a second list in code.
- New table `ops.source_file` registers each loaded file version (hash, row count, run).
- `pipeline/runs.py` creates and finishes `ops.pipeline_run` rows and writes `ops.step_log`. This was planned for Stage 7, but extract needs a run ID, so the minimal version came now; Stage 7 adds data-quality results and alerts.
- Each file loads in its own transaction, so a failure in one file leaves earlier files loaded. That is safe because re-running skips them.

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
- [x] Unit (fixture with one example of every problem): each row ends up where the design says (staged, merged, fixed, flagged or quarantined) with the right reason code. 24 tests cover leads, people, applications, payments, spend, erasure and reconciliation.
- [x] Golden: rejects contain 284 `DUPLICATE_TXN`, 180 `UNKNOWN_STUDENT`, 20 `FUTURE_DATE` (plus 1,600 `DUPLICATE_LEAD` flags).
- [x] Golden: per-file reconciliation: raw rows = staged + merged + quarantined (+ erased). Payments 8,990 = 8,526 + 284 + 180. A bug that loses a row raises `ReconciliationError` and stops the run.
- [x] Golden: 18,640 people in `staging.persons`; revenue 503,103,698.44 KES; refunds −22,574,113.93 KES (359 rows); statuses 2,704 / 1,112 / 1,676 / 359 / 149.
- [x] pandera validation passes on real data; five deliberately broken datasets each fail it with a clear message.
- [x] Extra: re-running the transform produces byte-identical staging tables; contact details exist only in `staging.persons`; erasure suppression removes a person from every table and leaves no reject rows behind (rejects keep raw records); the transform refuses to run without `PII_HMAC_KEY` or without raw data.
- [x] Manual: browsed `ops.rejects` on the Docker database: reasons, messages ("exact copy of row 36") and original records make sense.

Result: **241 tests pass** (168 unit, 73 integration), none skipped. Transform of the real data takes 1.6 s.

**Golden numbers corrected in this stage** (the pipeline was right; the design-time profiling script was wrong, as found by investigating rather than editing tests):
- Campaign spend is **8,890,330.00 KES**, not 7,693,841.96: the profiling regex kept the dot in `KSh.` and read `KSh. 39,000` as 0.39 KES (42 rows).
- Negative lead → application durations are **0**, not 7: the profiling skipped the phone fallback. ⚠️ Design document §2, §5 and §6.3 still say 7; to be corrected with the Stage 12 documents.
- May 2026 revenue is exactly **107,154,654.87 KES** (profiling: 107,154,655 ±1, float).

**Notes from the build**
- Core logic is pure Python (`transform/staging.py`, no database); `transform/run.py` reads raw, validates, and writes staging + rejects in one transaction; `schemas.py` holds the pandera schemas.
- New reason codes (migration `070_staging.sql`): `UNKNOWN_INTAKE`, `INCONSISTENT_DATES`, `DUPLICATE_KEY`.
- People who asked to be erased are dropped silently (counted as "suppressed" in the reconciliation), because writing their rows to rejects would keep the data they asked us to delete.
- Payments without an application ID fall back to the email, but only if it matches exactly one application.
- Fixed a logging bug found by the full test run: the logger held on to a closed stderr stream; it now looks up `sys.stderr` on every write.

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
- [x] Golden: every warehouse number in the golden table matches: 18,640 people (and contacts), 20,000 leads (18,400 first-touch), 6,000 applications with the exact status split, admitted 4,175, paid 3,063, 8,526 payments, revenue 503,103,698.44, refunds 359 / −22,574,113.93, May 2026 107,154,654.87, spend 285 / 8,890,330.00.
- [x] **Idempotency:** a second full run inserts and updates nothing; a fingerprint of every row of all nine warehouse tables (including `_run_id` and `_updated_at`) is identical.
- [x] **Incremental:** a delta `leads.csv` with 1 changed lead and 1 new lead → exactly 1 lead updated and 1 inserted, 1 person updated and 1 inserted; applications, payments and programs unchanged; only those 2 leads carry the new run ID.
- [x] **SCD2:** a delta `program_fees.csv` with a new Data Science fee from 2026-09-01 closes the old version (kept, not overwritten) and opens a new current one; the 2026-07 intake keeps the old fee and the 2026-09 intake gets the new one.
- [x] **Atomic:** a crash after two tables were written leaves all nine warehouse tables exactly as before.
- [x] Extra: a staging row whose key resolves to nothing (e.g. an unknown campaign) stops the load with a clear message ("1 row(s) in resolved_leads: campaign not found") instead of being silently dropped by a join.
- [x] Manual: `dw.dim_program` on the Docker database shows Software Engineering closed on 2026-03-01 and Full-Stack Software Engineering current; all 316 applications of the 2026-03 intake use the new version (fee 210,000) although most forms still said "Software Engineering".
- [x] Manual: two full runs on the Docker database. Run 1 inserted everything in 4.5 s; run 2 found every row unchanged.

Result: **252 tests pass** (168 unit, 84 integration), none skipped. Full suite: 2 min 20 s.

**Changes to earlier stages, made here**
- **Incremental support needed a transform change.** Stage 5 read only the newest file of each source, so a delta file containing 2 leads would have produced a staging table of 2 leads, with identity and first-touch computed without the person's other leads. The transform now reads the **current state** of each source: for every natural key, the rows from the newest file version that contains it (`SOURCE_KEYS` in `transform/run.py`). Full snapshots and delta files both work.
- Migration `080_load_support.sql`: rejects record the file version (`file_hash`), since two versions of a file can both have a row 5; the program no-overlap rule became deferrable, so the SCD2 merge can close the old version and insert the new one before the rule is checked at commit.

**Notes from the build**
- Every table uses the same pattern: resolve keys into a temporary table, refuse to continue if any did not resolve, then upsert with `ON CONFLICT … DO UPDATE … WHERE (row) IS DISTINCT FROM (new)`. Unchanged rows are never written.
- The first-touch/latest flags are protected by unique indexes checked row by row, so when a flag moves to another lead the old flags are switched off first.
- Known limitation (documented in `load.py`): rows that disappear from a later file are not deleted, because the extracts don't say whether a file is a snapshot or a delta. People are deleted only through the erasure process.
- **Found for Stage 7:** a run killed from outside (here, by a broken log pipe during my manual check) stays `running` forever in `ops.pipeline_run`. Stage 7 must mark stale runs as failed, or the dashboard would show "running" indefinitely.
- The test suite now takes over 2 minutes, because several tests build a fully loaded database. If it becomes a problem, build the loaded database once and clone it with `CREATE DATABASE … TEMPLATE`.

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
- Stale runs: a run still `running` long after it started (process killed) is marked `failed` at the start of the next run. *(Added in Stage 6.)*

**Gate**
- [x] Golden: a clean run passes all critical checks. The expected warnings appear: `sanity.missing_campaign_months` = 15 is the only check that does not pass; `sanity.negative_durations` = 0.
- [x] Integration: a **broken fixture** (next week's files: one lead legitimately changed, one application with the unknown status "Deferred") makes `moringa-pipeline run` exit 1. A fingerprint of all nine warehouse tables is unchanged, so even the good lead change was not published. The run is `failed` with "accepted_values: observed 1" in its error and its row counts kept; an alert row is written and names the failed check.
- [x] Integration: a stub Slack webhook (local HTTP server) receives the alert JSON. Without a webhook the alert is logged and stored as `log_only`; an unreachable webhook does not raise and is stored as `delivered = false`.
- [x] Freshness: 7 days late passes, 10 days late is a warning, 20 days late fails the run (critical).
- [x] Extra: each critical check is proven to catch its own problem (one deliberate breakage per check, rolled back afterwards).
- [x] Extra: a run left `running` by a dead process is marked failed by the next run; a second run while one is in progress is refused before anything is recorded.
- [x] Manual: on the Docker database, `ops.pipeline_run` shows the clean run (`succeeded`, 16 checks passed, 1 warning), and a run with `--as-of 2026-12-10` (`failed`: `freshness.leads` 22 days, `freshness.payments` 20 days) with its alert. The 20 applications whose dates that run had made valid still have no applied date, so the load really was rolled back. The two runs stuck since Stage 6 are now `failed` ("abandoned").

Result: **280 tests pass** (180 unit, 100 integration), none skipped. Full suite: 1 min 56 s.

**What was built**
- `quality.py`: 17 checks, each one SQL query returning one number, with a warning and/or a critical threshold. They run **inside the load transaction just before commit** (`load_warehouse(before_commit=...)`), so they see the new data and a critical failure rolls the load back. Results go to `ops.dq_result`.
- `alerts.py`: Slack webhook (standard library `urllib`, no new dependency) with fallback to the log; every alert is stored in `ops.alert`. Delivery never raises, so a Slack outage cannot hide the original error.
- `orchestrate.py`: one run end to end (`execute_run`), shared by the CLI now and the Prefect flow in Stage 10. `cli.py` is now a thin wrapper; `checks` is a step of its own (alone, it inspects the warehouse and changes nothing).
- Run lock: a PostgreSQL advisory lock held for the whole run. PostgreSQL releases it when the session ends, even if the process is killed, so the run holding it knows any other `running` run is dead. No time threshold to guess.

**Decisions made here** (to carry into the design doc in Stage 12)
- **Accepted values are critical even for one row.** A new status, program, channel, campaign or currency is an upstream change that needs a decision, usually one line in a `config/*.csv` alias file. Quarantining it quietly every week would shrink the funnel without anyone noticing. Constraints already guarantee accepted values *inside* `dw`; the check counts rows quarantined for an unaccepted value.
- **Reject rate: warning above 5%, critical above 20%.** The design had a warning only. A much higher rate usually means the file format changed, and publishing a dashboard missing a fifth of a file would mislead.
- **Overpayment tolerance of 10 KES.** 238 enrolled students appear to pay above the fee, all by 0.15–1.68 KES and all paying in USD: rounding at each payment's exchange rate, not overpayment.
- **Alerts on failure only.** Warnings are stored in `ops.dq_result` and summarised on the run; the dashboard shows them (Stage 9). Alerting on the 15 known missing campaign-months every Monday would teach people to ignore alerts.
- Not re-checked in SQL because the database already guarantees them: not-null and unique keys, foreign keys, accepted values inside `dw`. Staging is validated by pandera.
- Money reconciliation (raw KES = reported + duplicates + unattributed): the row counts reconcile (`reconciliation.transform`), and the load is checked to carry every staged amount unchanged (`reconciliation.load`). The KES total of the 180 unattributed payments is reported in the revenue mart (Stage 8, assumption C-2).

**Changes to earlier stages, made here**
- **A re-sent older file now becomes current again** (migration `090_source_file_last_seen.sql`). Extract skips a file version whose hash is already in raw, and the transform took the version loaded most recently as current. So after a broken file, re-sending last week's good file would have been skipped and the broken version would have stayed current for ever. Every delivery now stamps `last_seen_at`, and the most recently *delivered* version wins. Regression test: good → broken → good re-sent.
- `run_checks` treats "no row" like NULL ("not applicable"): found by the abandoned-run test, on an empty warehouse.

**Commits:** `feat(quality): sql data-quality checks with severities`, `feat(ops): pipeline run log`, `feat(alerts): slack webhook with fallback`

---

## Stage 8: Analytical queries and marts (Task 1.2)

**Goal:** the five required queries in plain SQL, and the marts the dashboard reads. The metric definitions in design section 5 are implemented exactly here.

**Build**
- `sql/queries/q1_funnel.sql` … `q5_duplicate_leads.sql` (CTEs and window functions: `ROW_NUMBER`, rolling `AVG … ROWS BETWEEN 2 PRECEDING`, `percentile_cont`).
- `sql/ddl/060_marts.sql`: materialised views `mart_funnel`, `mart_marketing`, `mart_revenue`, `mart_person_journey`, `mart_reconciliation`, each with a unique index (needed for `REFRESH … CONCURRENTLY`).
- Refresh step added to the pipeline after the checks pass.

**Gate**
- [x] Golden: Q1 totals give 18,400 leads → 6,000 applications → 4,175 admitted → 3,063 paid (28 rows: 7 intakes × 4 programs). Every step conversion equals count ÷ previous count.
- [x] Golden: Q3 for May 2026 = 107,154,654.87 KES collected; total attributed = 503,103,698.44; refunds −22,574,113.93; outstanding never below 0.
- [x] Q2: spend total equals 8,890,330.00 KES; unpaid channels show NULL cost, not 0; rolling average checked by hand for Facebook, March 2026: (206,000 + 132,500 + 208,500) / (331 + 288 + 332) = 575.18 KES per lead, and recomputed in Python for every row; missing campaign-months total 15, the same as the data-quality warning.
- [x] Q4: medians and P90s are non-negative; excluded (negative) durations are counted (0 on this data).
- [x] Q5: 1,530 people with duplicates, 1,600 records dropped (= `DUPLICATE_LEAD`); the survivor equals the pipeline's own `is_latest` choice for every person; a hand-built fixture checks the tie rule (same `updated_at` → later created date wins).
- [x] Marts equal the corresponding queries (Q2 row by row; Q1, Q3, Q4 after rolling the mart up).
- [x] Extra: money marts are readable by `bi_finance` only (tested with `SET ROLE`); a failed run publishes nothing (marts' fingerprint unchanged in the Stage 7 broken-file test).
- [ ] Manual (you): read each query in `sql/queries/` top to bottom; it should be explainable line by line.

Result: **303 tests pass**, none skipped. Full suite: 2 min 1 s. On the Docker database the publish step refreshes all five marts in 0.9 s.

**What was built**
- `sql/queries/q1_funnel.sql` … `q5_duplicate_leads.sql`: each starts with the metric definitions it implements (design section 5).
- `sql/ddl/100_marts.sql` (the plan said `060_marts.sql`; 060 was taken by raw): five materialised views with unique indexes, two helper views (`v_program`, `v_first_touch`), grants.
- `pipeline/publish.py` and a `publish` step: all marts refreshed in one transaction after the load committed, so the dashboard switches from the old set to the new set at once.
- Reject details now carry `amount_kes` for unattributed (`UNKNOWN_STUDENT`) and duplicate (`DUPLICATE_TXN`) payments, so `mart_reconciliation` can total them: **payments.csv sums to 533,060,717.80 KES = 503,103,698.44 reported + 18,250,013.18 duplicates + 11,707,006.18 unattributed** (C-2; input for the Finance-gap answer in Task 5.2).

**Decisions made here**
- **Programs are grouped by lineage code** and shown under the current name: Software Engineering and Full-Stack Software Engineering are one row, while the fee still comes from the version valid at the intake start.
- **Rolling averages are volume-weighted**: 3-month spend ÷ 3-month leads, not the average of three monthly ratios, so a month with few leads can't swing it. A dense channel × month grid makes "last 3 rows" mean "last 3 months".
- **Cost per enrolled excludes the 115 enrolled students with no lead record**: they have no channel to charge the spend to (they appear as channel "Unknown" in the funnel).
- **Q5 partitions by person, not by email**: the normalised email never leaves `pii.person_contact`, and `person_hash` is the HMAC of it, so the query runs without personal data.
- **Outstanding is exact**: fully paid intakes show a few KES outstanding (e.g. 8.48 for 2026-01) from USD rounding. The dashboard rounds to whole KES; no tolerance in the definition.
- Q4 reports each applicant under the program of their first application; applicants with no lead have no days-to-apply (left out, not counted as negative).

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
- [x] Each `data_access` function returns the expected columns for a sample filter (against a test warehouse).
- [x] Flask test client: `/dashboard/` redirects to login when signed out (Dash's background requests get 401); a `viewer` gets 403 on every revenue callback and has no Revenue tab; `finance` and `admin` get data. Also: wrong password → 401, missing form token → 400, `next=//evil.example` never redirects off-site.
- [x] Defence in depth: the data layer running as `bi_viewer` is refused the revenue marts by PostgreSQL itself.
- [x] Golden: funnel tiles show 18,400 / 6,000 / 4,175 / 3,063 (32.6% of leads … 73.4% of admitted); the Revenue view for the May 2026 intake shows KES 107.2M, with 107,154,654.87 exact in the table view.
- [x] Every view's data in **< 2 s** uncached (test); measured 6–110 ms per callback against the Docker database.
- [x] Empty state: a filter combination with no data shows "No data for these filters" in every chart.
- [x] Pipeline-failed banner: a failed latest run turns the header red ("Last refresh failed at …: showing data from …").
- [x] No SQL outside `data_access.py` (a test scans `src/webapp/`, so CI enforces it).
- [x] Manual (screenshots, headless Chrome, as finance and as viewer): every chart has a question as its title, labelled axes and units; no overlaps or clipping after fixes.
- [ ] Manual (you): click through in a real browser (`make web`, sign in with the passwords in `.env`), try the filters, and time a tab switch.

Result: **323 tests pass**, none skipped. Full suite: 2 min 17 s.

**What was built**
- `webapp/app.py`: `create_app()` factory with `/health`, security headers, session cookie settings; refuses to start without a real `FLASK_SECRET_KEY`.
- `webapp/auth.py`: Flask-Login, three demo accounts from `.env`, CSRF-protected login form, `authenticate()` as the single SSO hook point, a request guard that answers 403 to revenue callbacks for non-finance users.
- `webapp/data_access.py`: one function per chart, marts only, bound parameters, `SET LOCAL ROLE` per query (viewer → `bi_viewer`, finance/admin → `bi_finance`), cached per (function, filters, role, latest successful run).
- `webapp/dashboard.py` + `views/`: header (last refreshed in EAT, run status, red banner on failure), one filter row stored in `dcc.Store`, three tabs, `dcc.Loading`, empty states, "Show as table" under every chart.
- Charts follow the validated palette and mark specs (thin bars with rounded ends, 2px lines, ringed markers, hairline grids, no dual axes): cost per lead and cost per enrolled are two charts, not one with two scales; the monthly trend is small multiples (one per paid channel) instead of five tangled lines.

**Decisions made here**
- **The date range filters intake start dates** (funnel, revenue) **and calendar months** (marketing). Spend has no intake or program, so on the Marketing tab only the date range applies; the tab says so.
- **Money stays `Decimal`** from the database to the table views (`coerce_float=False`); charts convert to float only to draw. Found by the golden test.
- **Users from environment variables** (hashed at startup) rather than a users table: enough for a demo, and the SSO hook replaces it.
- **Known limitation:** Dash warns that `dash_table.DataTable` will leave Dash's built-in components in a future major version (replacement: `dash-ag-grid`). It works in Dash 4; listed in the README's limitations.
- The cache is per process (`SimpleCache`); with several web workers, use Redis (one setting).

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
- [x] From a fresh clone (the files Git tracks, copied to an empty folder): `cp .env.example .env && docker compose up --build` → first run succeeds in ~18 s, dashboard healthy with data (signed in over HTTP: funnel 18,400 / 6,000 / 4,175 / 3,063, May 2026 revenue KES 107.2M, 22–84 ms), Prefect UI up. Build ~5–6 min the first time.
- [x] `docker compose run --rm pipeline` a second time: success, no warehouse row inserted or updated.
- [x] Forced failure, database stopped: the connect task is retried 3 times, the flow ends Failed in Prefect, and the on_failure hook raises the alert.
- [x] Forced failure, connection lost mid-run (test: the run's session is killed after the transform): the load's retry reconnects, takes the run lock again and finishes the same run. Also seen live: a database restart during start-up was retried and the run succeeded.
- [x] Schedule: the `weekly` deployment is active with cron `0 5 * * 1`, Africa/Nairobi; Prefect has queued Mon 30 Nov, 7 Dec and 14 Dec 2026 at 05:00 EAT.
- [x] Tests (Prefect test server): full flow run + idempotent second run; a flaky extract succeeds on the 3rd attempt; a failed data-quality check is not retried and is alerted exactly once; an unreachable database is tried 4 times and alerted by the hook.
- [ ] CI on GitHub: new `docker` job (build, start from `.env.example`, first run succeeds, dashboard health, idempotent second run). Its commands were run locally; the job itself runs once the repository is pushed.

Result: **330 tests pass**, none skipped. Full suite: 4 min 33 s (the Prefect flow tests take ~1.5 min).

**What was built**
- `orchestrate.py` refactored into `PipelineRun`: one method per step, shared by the CLI and the flow, and able to reconnect and re-take the run lock when a retried step finds its connection broken.
- `pipeline/flow.py` (`moringa-flow run | serve`): Prefect 3 flow, one task per step with the retry policy now in `config/pipeline.yaml` (connect 3×30 s, extract 3×5 min, transform 0, load 2×2 min but never after a failed check, publish 2×2 min, notify 3×30 s). `PIPELINE_RETRY_DELAY_SECONDS` shortens every delay for tests and demos.
- Dockerfile: multi-stage, non-root (uid 10001), no source data in the image (mounted read-only).
- `docker-compose.yml`: db → migrate → prefect-server → pipeline (one run, then exits) + scheduler + web (gunicorn, 2 workers, health check). Web starts without waiting for the first run and says "No successful pipeline run yet" until it publishes (tested).

**Problems found and fixed**
- **Prefect could not run any flow**: Prefect 3.8.8 does not cap FastAPI, and FastAPI 0.155 removed an argument Prefect's server uses. Bisected: 0.154 is the newest that works. Pinned `fastapi<0.155` with the reason in `pyproject.toml`.
- **Prefect's temporary in-process server cannot schedule** ("Cannot schedule flows on an ephemeral server"): the weekly run would never have fired. Added a `prefect-server` service; it also gives a UI with every run's retries (http://localhost:4200). This replaces the design's "no Prefect server" choice (README/design update in Stage 12).
- Prefect's anonymous usage telemetry caused "database is locked" errors in its local SQLite: turned off (`PREFECT_SERVER_ANALYTICS_ENABLED=false`), so nothing leaves the containers either.
- The Prefect UI 404'd: the server writes a UI build into site-packages, read-only for the non-root user; it now writes to its volume.
- `cp .env.example .env` gave a web app that refused to start (placeholder secret). New `APP_ENV`: `development` (default) accepts the placeholders with a loud warning; `production` refuses to start while any is still `change-me`.
- Seen while testing: a second run started while another was running was refused by the run lock and alerted by the hook, as designed.

**Notes**
- Docker installed as a snap cannot mount folders under `/tmp`: keep the project in your home folder.
- The image is 617 MB, mostly Prefect's server dependencies; a lighter `web` image is possible later (README limitations).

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
- [x] `perf` database has ≥1,000,000 rows in the largest fact: `fact_lead` 1,000,000 (932,000 people, 300,000 applications, 426,300 payments; 735 MB, built in 2 min 20 s by `make perf-data`).
- [x] Before and after plans are saved in `sql/perf/before/` and `sql/perf/after/`, and the improvement is reported with numbers: slowest query Q4 1.60 s → 1.23 s (−23%), Q1 1.34 s → 0.97 s (−27%), identical results.
- [x] Dashboard pointed at `perf` (gunicorn + headless Chrome, cold cache, 3 runs): Funnel 1.2–1.6 s including the page load, Marketing 0.27 s, Revenue 0.11 s. The same as on the real data: the marts make it independent of volume.

Result: **335 tests pass** (5 new: the generator at 3 copies keeps every rate, cost and median, and the tuned queries agree with the marts).

**Notes from the build**
- **Cause, found from the plan:** `row_number() … WHERE rn = 1` cannot be estimated (1,500 rows guessed for 300,000), so the planner chose a nested loop with 300,000 `fact_lead` lookups. `DISTINCT ON` fixes the estimate. Q1's per-application `EXISTS` became a set of paid applications joined once.
- **No indexes added, by measurement:** three covering indexes gave index-only scans but saved < 7% on these full-population aggregates, which doesn't pay for slower upserts. `work_mem` 32 MB gave nothing.
- Fixes applied to the query files and, through the new migration `110_tune_marts.sql`, to `mart_funnel` and `mart_person_journey` (100 is already applied; the runner refuses edited migrations). `EXCEPT ALL` both ways gives 0 differing rows. Weekly refresh 7.9 s → 7.4 s.
- **Separate perf instance** (`db-perf`, compose profile `perf`, port 5434): the first attempt in the dev instance filled the root disk (Docker's data, 16 MB left) and crashed it. Nothing was lost; old moringa image builds were removed to recover. `PERF_DATA_DIR` can put the data on another disk.
- **Docker `/dev/shm`:** the default 64 MB breaks parallel hash joins at this size, so `shm_size: 256mb` is now set on `db` and `db-perf`.
- Data is copied from the real cleaned warehouse ×50, not invented, so distributions stay real; spend is scaled ×50 so cost per lead is unchanged.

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
- [x] Every item in the brief's submission checklist ticks off against a file: DDL `sql/ddl/`, queries `sql/queries/`, `docs/performance.md` (with Q4 plans embedded), `docs/data_model.md`, package `src/pipeline/`, `config/`, rejects `ops.rejects`, logs `docs/sample_run.log`, checks `quality.py` + `make test`, orchestration `flow.py` + alerts, app `src/webapp/`, `docs/user_guide.md`, `Dockerfile`, `docker-compose.yml`, `.github/workflows/ci.yml`, `docs/governance.md`, `docs/cloud_design.md`, `docs/exec_summary.md`, `docs/requirements_conflict.md`, and a README with every required heading.
- [x] Word limits respected (`wc -w`): cloud design 277 including markup (< 300); requirements conflict 242 (150–250); erasure answer 225 (about 200); exec summary 349 (half a page); tuning choice 7 lines (5–8); Prefect choice 4 lines (3–4).
- [x] Every metric definition in the user guide matches the SQL (checked side by side against `sql/queries/` and `100_marts.sql`).
- [ ] Manual: read the exec summary as a non-technical reader, looking for any jargon. *For the user.*

Result: **341 tests pass** (6 new for erasure).

**Notes from the build**
- **Erasure built, not only described:** migration `120_erasure.sql` adds `pii.erase_person()`. It deletes contact details, raw and staging rows, rejects and lead records; anonymises applications and payments (Finance must keep them); suppresses future loads by HMAC; and stores row counts as evidence. It is tested on a real person: the next run passes every check, they don't come back, and revenue is unchanged.
- **Figures recomputed from the source for the documents:** the 6% gap is exactly KES 3,832,001.84 of duplicates plus 3,155,401.63 of refunds (114.14M → 107.15M). A new finding: 122 Software Engineering students in the March 2026 intake paid the old fee, which is the whole KES 1.21M outstanding for that intake.
- **Design doc v0.3:** a "What changed during the build" page was added, and factual errors were corrected inline (negative durations 7 → 0, Prefect 3 plus server, checks, retries, scale data, access, deployment).
- `src/pipeline/flows/`, an empty scaffold package replaced by `flow.py`, was removed.
- The README's AI-use note is a **draft in the author's voice for the user to edit**.

**Commits:** one per document.

---

## Stage 13: Final verification

**Goal:** prove the submission works on a clean machine, exactly as a reviewer will run it.

- [x] Fresh clone into a new folder, following **only** the README. Stages 2–12 are not committed yet, so this used a copy of every file Git would include (132 files, no `.env`, no brief). `cp .env.example .env`, then ports changed as the README says when taken.
- [x] `docker compose up --build`: in 4 min 10 s, 12 migrations applied, the first run succeeded and every service was healthy. Signed in through the real login form in headless Chrome: `viewer` sees 2 tabs, and a direct revenue request gets 403; `finance` sees 3 tabs with golden figures on screen (18,400 / 6,000 / 4,175 / 3,063; 533.1M = 503.1M + 18.3M + 11.7M). Second run: 0 inserted, 0 updated, 72,137 unchanged.
- [~] `make test` passes (341). *CI on the final commit is pending a push.*
- [~] No secrets: the history (8 commits) contains only test fixtures and placeholders; `.env` was never committed; none of the 6 real `.env` secret values appears in any file to be committed; no key patterns; no personal names, emails or local paths. *"`git log` reads as a clear story" is pending the per-stage commits.*
- [x] Demo rehearsed: `docs/demo_walkthrough.md` traces May 2026 revenue from `payments.csv` → raw → rejects → `fact_payment` → `mart_revenue` → the chart. Every command was run: the gap is exactly 63 duplicate rows (3,832,001.84) + refunds (3,155,401.63); the broken-file demo rolls back, alerts and recovers.
- [ ] Optional: record the 5-minute screen recording. *For the user.*

**Found during verification:** the executive summary quoted lead → *enrolled* by channel (Referral 24%) while the dashboard's chart shows lead → *paid* (26.7%). It now quotes the on-screen figures.

---

## Progress log

| Date | Stage | Result | Notes |
|---|---|---|---|
| 2026-11-27 | 0: Scaffold, data, design | ✅ | 3 commits; clarifications C-1–C-4 adopted |
| 2026-11-27 | 1: Foundations | ✅ (CI on GitHub pending) | 11 tests green; DB on port 5433 |
| 2026-11-27 | 2: Warehouse schema | ✅ (diagram render check pending) | 44 tests green; not committed yet (user's request) |
| 2026-11-27 | 3: Cleaning functions | ✅ | 182 tests green; every real value cleans; not committed yet |
| 2026-11-27 | 4: Extract → raw | ✅ | 205 tests green; extract run twice on Docker DB; not committed yet |
| 2026-11-27 | 5: Transform → staging | ✅ | 241 tests green; 2 golden numbers corrected (profiling bugs); not committed yet |
| 2026-11-27 | 6: Load → warehouse | ✅ | 252 tests green; transform now reads current state (incremental); not committed yet |
| 2026-11-27 | 7: Data quality, run log, alerts | ✅ | 280 tests green; checks gate the load commit; re-sent files fixed (090); not committed yet |
| 2026-11-27 | 8: Queries and marts | ✅ (manual read-through pending) | 303 tests green; 5 queries + 5 marts + publish step; not committed yet |
| 2026-11-27 | 9: Dashboard | ✅ (browser click-through pending) | 323 tests green; Flask + Dash, 3 tabs, roles enforced in app and database; not committed yet |
| 2026-11-27 | 10: Orchestration + Docker | ✅ (GitHub CI pending) | 330 tests green; fresh clone → one command works; Prefect server added for schedules; not committed yet |
| 2026-11-27 | 11: Performance at 1M rows | ✅ | 335 tests green; Q4 −23%, Q1 −27% from plan reading, no new indexes (measured); dashboard < 2 s at 1M; not committed yet |
| 2026-11-27 | 12: Written deliverables | ✅ (jargon read-through pending) | 341 tests green; all documents written from the built system; erasure function added; design doc v0.3; not committed yet |
| 2026-11-27 | 13: Final verification | ✅ on the working tree (commits, push, CI and recording pending) | Fresh copy → README → working stack; both roles checked in a browser; secrets scan clean; demo script run end to end |
| 2026-11-28 | Review fix: file checks at extract | ✅ | 356 tests green; a truncated full export is refused (< 50% of the last full version), deltas are declared with --delta; wrong-shape files are no longer retried; migration 130; not committed yet |
| 2026-11-28 | Review fix: guards for future data | ✅ | 361 tests green; conflicting payment copies and unknown intakes are now critical; refunds larger than payments and status regressions are warnings (previous_status audit column); the calendar extends itself; 21 checks; migration 140; not committed yet |
| 2026-11-28 | Dashboard improvements | ✅ | 371 tests green; channel filter and every step per channel (closes a gap against business question 1); conversion by intake with still-filling intakes marked; cost per enrolled over matured months only (60 days; FB 5,420 → 4,945 KES); % collected labels; exec summary and user guide updated to match; not committed yet |
| 2026-11-29 | Repository migration | ✅ | The work moved into this repository as pull requests #1–#13, in build order, each merged after green CI |
| 2026-11-30 | Stack smoke test, theme | ✅ | #14: `make smoke` checks the schedule and both roles over real HTTP (CI); #15: Moringa colours, contrast-checked |
| 2026-11-30 | Pipeline review: security, dependencies, backups | ✅ | #16: services connect as non-superuser logins (migration 150), login throttling; #17: hash-checked dependency locks, pip-audit, Dependabot; #21: daily backups, a restore that re-applies the erasure register, self-test in CI |
| 2026-11-30 | Orchestration: Prefect → Airflow 3 | ✅ | #22: each step runs as its own process within one run (`start` / `step` / `finish`, exit codes 0/1/3/4); #23: the `moringa_weekly` DAG, Airflow 3.4 image with the pipeline in its own environment, Airflow's own login and database; a reserved parameter name (`run_id`) found by the first real DAG run; #24: Prefect removed (134 → 47 runtime packages, app image 619 → 459 MB); #25: documents. 385 tests green |
| 2026-11-30 | Retention, brief compliance, dashboard depth | ✅ | #26: raw versions (24 months) and rejects (12) removed after publish; #27: CI on every push, one-page user guide, half-page summary; #28: aligned filters, five new charts, mart_cash_monthly (migration 160). 404 tests green |
