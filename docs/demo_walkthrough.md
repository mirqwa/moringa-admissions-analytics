# Demo walkthrough (25 minutes)

One stakeholder question, traced from the source file to the chart:

> **"What did we collect for the May 2026 intake, and why is it 6% below Finance's spreadsheet?"**

Before starting: `docker compose up --build` is running, the dashboard is open and signed in as
`finance`, and a terminal is in the repository. The SQL runs in
`docker compose exec db sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'`.

| Min | Step |
|---:|---|
| 0–3 | **The problem and the shape.** Six extracts arrive every Monday, and the analyst rebuilds the report by hand. Show the README architecture diagram: raw → staging → dw → checks → marts → dashboard. |
| 3–5 | **It runs itself.** In the Airflow UI (http://localhost:8080, `admin`), show the `moringa_weekly` DAG (Monday 05:00 EAT), the last run's six tasks and one task's log: the JSON lines with the run ID and row counts. Point out that a failed check fails `load` without retries, while a missing file is retried. |
| 5–7 | **The answer on screen.** Open the Revenue tab and set the filter to Intake 2026-05: **KES 107.2M collected**. The question is why Finance sees about 114M. |
| 7–15 | **Trace one shilling back** (the steps below). |
| 15–18 | **Prove the gap.** Duplicates plus refunds explain all of the 6.1% (step 6), and the reconciliation table on the Revenue tab shows the same for the whole file. |
| 18–21 | **Bad data never reaches leadership** (step 7). |
| 21–23 | **Who sees what.** Sign in as `viewer`: no Revenue tab, and a direct request returns 403. PostgreSQL refuses `bi_viewer` too. Mention `pii.erase_person()` for the erasure request. |
| 23–25 | **Quality and delivery:** `make test` (404 tests), the CI workflow, and release by promoting an image tag. Close with the limitations list in the README. |

## Tracing transaction T-81357 (May 2026 intake)

**1. The source file has it twice.** That's the problem Finance's spreadsheet inherits.

```bash
grep -n "T-81357" data/raw/payments.csv
```

**2. Raw keeps both rows, exactly as received** (the audit trail; nothing is fixed in place).

```sql
SELECT _row_num, transaction_id, student_email, amount, currency, payment_date, type
FROM raw.payments WHERE transaction_id = 'T-81357' ORDER BY _row_num;
```

**3. The transform merged the copy and logged why** (reason code, nothing silent).

```sql
SELECT source_row_num, reason_code, details
FROM ops.rejects
WHERE raw_record->>'transaction_id' = 'T-81357'
  AND run_id = (SELECT run_id FROM ops.rejects ORDER BY created_at DESC LIMIT 1);
```

**4. The warehouse has one row, in KES, with no email:** a pseudonymous `person_key` only.

```sql
SELECT p.transaction_id, p.application_id, p.person_key, p.payment_type,
       p.amount_orig, p.currency, p.fx_rate, p.amount_kes, i.intake_code
FROM dw.fact_payment p JOIN dw.dim_intake i USING (intake_key)
WHERE p.transaction_id = 'T-81357';
```

**5. Refunds are stored negative and reduce what was collected** (T-83183 is one of them).

```sql
SELECT transaction_id, payment_type, amount_kes FROM dw.fact_payment WHERE transaction_id = 'T-83183';

SELECT intake_code, sum(payments_kes) AS payments, sum(refunds_kes) AS refunds,
       sum(collected_kes) AS collected                     -- the number on the dashboard
FROM mart.mart_revenue WHERE intake_code = '2026-05' GROUP BY 1;
```

**6. The 6% gap, to the shilling.** A plain sum of May's payments, with copies kept and
refunds ignored, is 114,142,058.34. Removing the copies (below) and the refunds (step 5) gives
the dashboard's 107,154,654.87.

```sql
SELECT count(*) AS duplicate_rows, sum((j.details->>'amount_kes')::numeric) AS duplicate_kes
FROM ops.rejects j
JOIN dw.fact_payment p ON p.transaction_id = j.raw_record->>'transaction_id'
JOIN dw.dim_intake i USING (intake_key)
WHERE j.reason_code = 'DUPLICATE_TXN' AND i.intake_code = '2026-05'
  AND j.run_id = (SELECT run_id FROM ops.rejects ORDER BY created_at DESC LIMIT 1);
-- 63 rows, 3,832,001.84 KES;  + refunds 3,155,401.63 = 6,987,403.47 = the whole gap
```

**7. What happens with bad data.** Copy the extracts and break one status value, then run on
the copy (Python environment from the README):

```bash
mkdir -p /tmp/broken && cp data/raw/*.csv /tmp/broken/
sed -i '2s/,Withdrawn,/,Maybe,/' /tmp/broken/applications.csv
moringa-pipeline run --source-dir /tmp/broken
```

The `accepted_values` check is critical, so the load **rolls back**: the warehouse is
untouched, the run is marked failed, an alert is written (or posted to Slack), and the
dashboard shows the red banner. Then show the recovery:

```bash
moringa-pipeline run      # the good files again: green banner
```

**Questions to expect:**
- **Why first-touch?** It matches "time from first contact" (C-4), and every lead record is
  kept, so it can change later.
- **Why SCD Type 2?** The March 2026 rename also changed the fee. Expected fees use the version
  valid on the intake start date.
- **Why Airflow?** It is the scheduler most data teams already run, so the pipeline is easy
  to hand over: one task per step, retries per task, and every log in the UI. The README's
  Orchestration section has the retry policy.
- **Why not dbt?** The hard part is parsing messy text (campaign names, date formats), which is
  clearer as unit-tested Python; aggregation stays in SQL. The README's design decisions table
  lists the rejected alternatives.
- **What breaks at 10× volume?** See `docs/performance.md`: partition `fact_lead`, and refresh
  the journey mart incrementally.
