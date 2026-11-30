# Data Model

The warehouse is a **star schema** in the `dw` schema of PostgreSQL: four fact tables, one per business process, sharing five conformed dimensions. Personal contact details are kept out of the star in `pii`, and pipeline bookkeeping lives in `ops`.

The DDL is in [`sql/ddl/`](../sql/ddl/), applied in order by `python -m pipeline.migrate`. Every table also carries its grain as a database comment (`\dt+ dw.*` in psql).

## Entity-relationship diagram

The diagram lists every column of the `dw` tables. A test (`tests/integration/test_data_model_doc.py`) fails if it ever drifts from the database.

```mermaid
erDiagram
    dim_date {
        integer date_key PK "yyyymmdd"
        date full_date UK
        smallint year
        smallint quarter
        smallint month
        text month_name
        date month_start
        smallint iso_year
        smallint iso_week
        smallint day_of_week
        boolean is_weekend
    }
    dim_person {
        bigint person_key PK
        text person_hash UK "HMAC-SHA256"
        text identity_basis "email or phone"
        date first_lead_date
        text latest_program_code
        boolean is_erased
        timestamptz created_at
        timestamptz updated_at
    }
    dim_program {
        integer program_key PK
        text program_code "lineage, e.g. SE"
        text program_name
        numeric fee_kes
        date valid_from "inclusive"
        date valid_to "exclusive"
        boolean is_current
    }
    dim_intake {
        integer intake_key PK
        text intake_code UK "e.g. 2026-05"
        date start_date UK
        date lead_cutoff_date "start_date - 14"
    }
    dim_campaign {
        integer campaign_key PK
        text campaign_name UK
        text channel
        text channel_type "paid, unpaid, unknown"
        text program_code
    }
    fact_lead {
        text lead_id PK
        bigint person_key FK
        integer program_key FK
        integer campaign_key FK
        integer intake_key FK
        integer created_date_key FK
        timestamp updated_at
        boolean is_first_touch
        boolean is_latest
        uuid _run_id
        timestamptz _updated_at
    }
    fact_application {
        text application_id PK
        bigint person_key FK
        integer program_key FK
        integer intake_key FK
        text lead_id "as in source"
        boolean has_matching_lead
        text status
        boolean is_admitted
        integer applied_date_key FK
        integer decision_date_key FK
        uuid _run_id
        timestamptz _updated_at
        text previous_status "if the last load changed it"
    }
    fact_payment {
        text transaction_id PK
        text application_id FK
        bigint person_key FK
        integer program_key FK
        integer intake_key FK
        integer payment_date_key FK
        text payment_type "payment or refund"
        numeric amount_orig
        char currency
        numeric fx_rate
        numeric amount_kes "negative for refunds"
        uuid _run_id
        timestamptz _updated_at
    }
    fact_campaign_spend {
        integer campaign_key PK, FK
        integer month_key PK, FK "1st of month"
        numeric spend_orig
        char currency
        numeric fx_rate
        numeric spend_kes
        uuid _run_id
        timestamptz _updated_at
    }

    dim_person   ||--o{ fact_lead : "has"
    dim_program  ||--o{ fact_lead : "interest in"
    dim_campaign ||--o{ fact_lead : "attributed to"
    dim_intake   |o--o{ fact_lead : "attributed to"
    dim_date     ||--o{ fact_lead : "created on"

    dim_person   ||--o{ fact_application : "submits"
    dim_program  ||--o{ fact_application : "for"
    dim_intake   ||--o{ fact_application : "for"
    dim_date     |o--o{ fact_application : "applied / decided on"

    fact_application ||--o{ fact_payment : "paid against"
    dim_person   ||--o{ fact_payment : "paid by"
    dim_program  ||--o{ fact_payment : "for"
    dim_intake   ||--o{ fact_payment : "for"
    dim_date     ||--o{ fact_payment : "paid on"

    dim_campaign ||--o{ fact_campaign_spend : "spent on"
    dim_date     ||--o{ fact_campaign_spend : "in month"
```

Outside the star:

```mermaid
erDiagram
    dim_person ||--o| person_contact : "pii schema (restricted)"
    pipeline_run ||--o{ step_log : "ops"
    pipeline_run ||--o{ rejects : "ops"
    pipeline_run ||--o{ dq_result : "ops"
    pipeline_run |o--o{ alert : "ops"
    reason_code ||--o{ rejects : "ops"
```

## Fact tables and their grain

| Table | Grain | Natural key (upsert target) | Main measures |
|---|---|---|---|
| `fact_lead` | One row per source lead record. A person can have several. | `lead_id` | count of people (`WHERE is_first_touch`) |
| `fact_application` | One row per application | `application_id` | count; `is_admitted`; `status` |
| `fact_payment` | One row per unique transaction | `transaction_id` | `amount_kes` (refunds negative) |
| `fact_campaign_spend` | One row per campaign per month | `(campaign_key, month_key)` | `spend_kes` |

## Key design choices

- **Program is a Type 2 slowly changing dimension.** Each version has a validity range, from `valid_from` (included) up to `valid_to` (excluded). Software Engineering runs from 2025-01-01 up to 2026-03-01, then Full-Stack Software Engineering from 2026-03-01; both share `program_code = 'SE'`.
  - Funnel reports group by `program_code`.
  - Facts point at the version valid on the relevant date: the intake start date for applications and payments, the created date for leads. That is how the 2026-03 intake gets the 210,000 KES fee.
  - An `EXCLUDE USING gist` constraint makes overlapping versions impossible.
- **Natural keys as fact primary keys.** The source IDs are stable and unique once duplicates are removed, so they are what loads upsert on, which makes runs idempotent. Dimensions use integer surrogate keys plus a unique business key (`person_hash`, `intake_code`, `campaign_name`, `(program_code, valid_from)`).
- **`fact_application.lead_id` is not a foreign key.** 127 applications reference lead IDs that don't exist in `leads.csv`. They are kept, with `has_matching_lead = false`, rather than rejected.
- **`fact_payment.application_id` is a foreign key** (to another fact table, which is unusual). Every payment the warehouse counts must belong to a real application. Payments that can't be matched are quarantined as `UNKNOWN_STUDENT` before loading, so this constraint never rejects valid data and catches pipeline bugs.
- **Expected fees are not stored.** They come from the program version's `fee_kes` and the application status, so they are calculated in the revenue mart. A stored copy could go stale.
- **The database enforces the rules, not just the pipeline.** Examples:
  - statuses and payment types are limited to accepted values;
  - a refund must be negative;
  - `amount_kes` must equal `amount_orig × fx_rate`;
  - an application has a decision date exactly when it isn't still "applied";
  - each person has exactly one first-touch and one latest lead (partial unique indexes);
  - campaign-spend months must be the 1st of the month.
- **Personal data is separate.** `dim_person` holds only a keyed hash. Names, emails and phones are in `pii.person_contact`, readable only through `pii.reidentify()`, which logs who looked up whom and why.

## Naming conventions

| Convention | Meaning | Example |
|---|---|---|
| `dim_*` / `fact_*` / `mart_*` | Dimension / fact table / dashboard view | `dim_program`, `fact_payment` |
| `*_key` | Surrogate key (integer) | `person_key` |
| `*_id` | Identifier from the source system | `application_id` |
| `*_date_key` | Foreign key to `dim_date` (yyyymmdd) | `payment_date_key` |
| `*_date` / `*_at` | Date / timestamp | `start_date`, `updated_at` |
| `*_kes` | Amount in Kenyan shillings | `amount_kes` |
| `*_orig` | Amount in the original currency | `amount_orig` |
| `is_*` / `has_*` | Boolean | `is_first_touch` |
| `_run_id`, `_updated_at` | Lineage: last run that wrote the row | |
| `snake_case`, singular table names | Everywhere | |

## Data dictionary

### dim_person
| Column | Type | Description |
|---|---|---|
| `person_key` | bigint | Surrogate key. |
| `person_hash` | text | HMAC-SHA256 (hex) of the normalised email, or of the phone for people without an email. Deterministic, so de-duplication works; not reversible without the secret key. |
| `identity_basis` | text | `email` or `phone`: which identifier the hash is built from. |
| `first_lead_date` | date | Created date of the person's earliest lead record. NULL if they applied without a lead. |
| `latest_program_code` | text | Program interest on the most recently updated lead record. |
| `is_erased` | boolean | True once a right-to-erasure request has been completed for this person. |

### dim_program
| Column | Type | Description |
|---|---|---|
| `program_key` | integer | Surrogate key, one per version. |
| `program_code` | text | Lineage that survives renames: `SE`, `DS`, `CYB`, `UX`. |
| `program_name` | text | Name in force during this version. |
| `fee_kes` | numeric | Full program fee in KES during this version. |
| `valid_from` / `valid_to` | date | This version applies on days where `valid_from <= day < valid_to`. Current version: `valid_to = 9999-12-31`. |
| `is_current` | boolean | Computed: true for the version in force today. |

### dim_intake
| Column | Type | Description |
|---|---|---|
| `intake_code` | text | Intake label, `YYYY-MM`. |
| `start_date` | date | First day of classes. |
| `lead_cutoff_date` | date | Computed `start_date − 14`. A lead created on or before this date (and after the previous intake's cutoff) belongs to this intake. |

### dim_campaign
| Column | Type | Description |
|---|---|---|
| `campaign_name` | text | Canonical name, e.g. `Facebook - Data Science`, `Open Day Westlands`, `No campaign - Organic`, `Unknown`. |
| `channel` | text | One of 9 channels, or `Unknown` (applications with no lead). |
| `channel_type` | text | `paid` (has spend), `unpaid`, or `unknown`. |
| `program_code` | text | Program the campaign targets; NULL for brand and offline campaigns. |

### fact_lead
| Column | Type | Description |
|---|---|---|
| `lead_id` | text | Salesforce lead ID. |
| `person_key` | bigint | The person this record belongs to. |
| `program_key` | integer | Program of interest (version valid on the created date). |
| `campaign_key` | integer | Campaign parsed from the lead's campaign name. |
| `intake_key` | integer | Intake the lead is attributed to (14-day rule). |
| `created_date_key` | integer | Date the lead was created. |
| `updated_at` | timestamp | Last update in Salesforce. |
| `is_first_touch` | boolean | True for the person's earliest lead record. Used for funnel counts, channel attribution and "first contact" dates. |
| `is_latest` | boolean | True for the person's most recently updated record. Used for current details (Task 1.2, query 5). |

### fact_application
| Column | Type | Description |
|---|---|---|
| `application_id` | text | Admissions-tool application ID. |
| `program_key` | integer | Program version valid on the intake start date. |
| `intake_key` | integer | Intake written on the application. |
| `lead_id` / `has_matching_lead` | text / boolean | Lead ID as written in the source, and whether it exists in the leads extract. |
| `status` | text | `applied`, `admitted`, `enrolled`, `rejected` or `withdrawn` (normalised). |
| `is_admitted` | boolean | Computed: status is admitted, enrolled or withdrawn. |
| `applied_date_key` | integer | NULL when the source date was after the run's as-of date (`FUTURE_DATE`). |
| `decision_date_key` | integer | NULL only while `status = 'applied'`. |
| `previous_status` | text | The status before the row's last update, if that update changed the status; otherwise NULL. Set by the load, so a step backwards (for example enrolled → applied) is caught by the `sanity.status_regression` check. |

### fact_payment
| Column | Type | Description |
|---|---|---|
| `transaction_id` | text | Finance transaction ID (duplicates removed). |
| `application_id` | text | The application this payment is for. |
| `payment_type` | text | `payment` or `refund`. |
| `amount_orig` / `currency` | numeric / char(3) | Amount as received, in KES or USD. Refunds are negative. |
| `fx_rate` | numeric | KES per unit of currency used for this row (from `config/fx_rates.csv`). |
| `amount_kes` | numeric | `round(amount_orig × fx_rate, 2)`. Collected revenue = `SUM(amount_kes)`. |

### fact_campaign_spend
| Column | Type | Description |
|---|---|---|
| `campaign_key` | integer | The paid campaign. |
| `month_key` | integer | First day of the month (yyyymm01). |
| `spend_orig` / `currency` | numeric / char(3) | Spend as recorded, after removing currency symbols and separators. |
| `spend_kes` | numeric | Spend in KES. Missing months have no row (assumption C-1). |

### ops (pipeline bookkeeping)
| Table | Purpose |
|---|---|
| `schema_migrations` | Which migration files have been applied, with checksums. |
| `pipeline_run` | One row per run: status, as-of date, row counts. The dashboard reads the latest one. |
| `step_log` | Row counts and status per step of a run. |
| `reason_code` | Every reason a row can be quarantined, merged, fixed or flagged. |
| `rejects` | Problem rows with reason code and original record. **Restricted** (contains raw contact data). |
| `dq_result` | Result of each data-quality check per run. |
| `alert` | Alerts raised, and whether they reached Slack. |
| `erasure_suppression` | HMACs of people who asked to be erased, so future runs skip them. |
| `pii_access_log` | Who re-identified whom, when and why. |

### mart (what the dashboard reads)
Materialised views, refreshed by the pipeline's `publish` step after a load and its checks committed (`REFRESH … CONCURRENTLY`, so readers are never blocked). Each is the matching Task 1.2 query in `sql/queries/` at a finer grain; a test checks that each mart, rolled up, equals its query.

| Mart | Grain | Query | Readable by |
|---|---|---|---|
| `mart_funnel` | intake × program × first-touch channel (counts only: conversion is computed from summed counts) | Q1 | `bi_viewer` |
| `mart_marketing` | channel × month: spend, new leads, enrolled, CPL, cost per enrolled, 3-month rolling averages, `campaigns_missing_spend` | Q2 | `bi_viewer` |
| `mart_revenue` | intake × program: payments, refunds, collected, expected, outstanding (KES) | Q3 | `bi_finance` |
| `mart_person_journey` | one row per person who applied: first lead, first application, first payment dates and days between | Q4 | `bi_viewer` |
| `mart_reconciliation` | one row per source file, last published run: raw = loaded + merged + quarantined + suppressed; for payments, raw KES = reported + duplicates + unattributed | n/a | `bi_finance` |
| `mart_cash_monthly` | one row per payment month × intake × program: payments, refunds (negative) and net, KES; the net over all months equals collected revenue | Q3, cash by month | `bi_finance` |

## Access roles

| Role | Can read | Cannot read |
|---|---|---|
| `bi_viewer` | Dimensions, `fact_lead`, `fact_application`, `fact_campaign_spend`, run status, `mart_funnel`, `mart_marketing`, `mart_person_journey` | `fact_payment`, money marts, `pii.*`, `ops.rejects` |
| `bi_finance` | Everything `bi_viewer` can, plus `fact_payment`, `mart_revenue`, `mart_reconciliation`, `mart_cash_monthly` | `pii.*`, `ops.rejects` |
| `pii_admin` | `ops.rejects`; contact details **only** via `pii.reidentify(person_key, reason)` (logged); erasure via `pii.erase_person(person_key, request_ref)` ([governance §5](governance.md)) | `pii.person_contact` directly |

**Who connects as what** (migration 150, least privilege). No service uses the superuser:

| Login | Used by | Rights |
|---|---|---|
| `bi_web` | the dashboard | `NOINHERIT`, a member of `bi_viewer` and `bi_finance` only: it can read **nothing** until the app switches to one of them for a query (`SET LOCAL ROLE`) |
| `bi_etl` | the pipeline (CLI and the Airflow tasks) | a member of `bi_owner`, which owns every table, view, mart and function, but not the schemas or the migration log; not a superuser |
| `airflow` | Airflow's own services | owns only the separate `airflow` database (Airflow's metadata); no rights in the warehouse |
| `POSTGRES_USER` | `moringa-migrate` only (and local development) | the superuser: applies migrations, creates the logins from `WEB_DB_PASSWORD` / `PIPELINE_DB_PASSWORD` / `AIRFLOW_DB_PASSWORD`, and hands new objects to `bi_owner` |

The pipeline connects as the database owner. Marts are granted per view (`100_marts.sql`), so money stays with `bi_finance`.
