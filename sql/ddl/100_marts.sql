-- 100_marts.sql
-- Materialised views the dashboard reads (design sections 5 and 11).
--
-- Each mart is the corresponding Task 1.2 query (sql/queries/qN_*.sql) at a
-- finer grain, so the dashboard can filter it and still add up. A test checks
-- that every mart, rolled up, equals its query row by row: the metric
-- definitions live in the query files' comments and are implemented once more
-- here, never differently.
--
-- Refreshed by the pipeline's publish step, after the load and its checks
-- committed: REFRESH MATERIALIZED VIEW CONCURRENTLY, which needs the unique
-- index on each mart and never blocks dashboard readers.

------------------------------------------------------------------------------
-- Shared lookups (plain views; not granted to anyone)
------------------------------------------------------------------------------
-- program_key -> lineage code and CURRENT name ("Software Engineering" and the
-- renamed "Full-Stack Software Engineering" are one program).
CREATE VIEW mart.v_program AS
SELECT p.program_key, p.program_code, cur.program_name
FROM dw.dim_program p
JOIN dw.dim_program cur ON cur.program_code = p.program_code AND cur.is_current;

-- One row per person with a lead: first-touch channel and month.
CREATE VIEW mart.v_first_touch AS
SELECT l.person_key, c.channel, c.channel_type, d.full_date AS first_lead_date, d.month_start AS first_lead_month
FROM dw.fact_lead l
JOIN dw.dim_campaign c USING (campaign_key)
JOIN dw.dim_date d ON d.date_key = l.created_date_key
WHERE l.is_first_touch;

------------------------------------------------------------------------------
-- mart_funnel (Q1): intake x program x first-touch channel
------------------------------------------------------------------------------
-- Applications are attributed to the channel of the person's first lead;
-- applicants with no lead record are in channel 'Unknown'. Step conversion
-- rates are NOT stored: percentages cannot be added up after filtering, so
-- they are computed from the summed counts (as in Q1).
CREATE MATERIALIZED VIEW mart.mart_funnel AS
WITH leads AS (
    SELECT l.intake_key, pr.program_code, ft.channel, count(*) AS leads
    FROM dw.fact_lead l
    JOIN mart.v_program pr USING (program_key)
    JOIN mart.v_first_touch ft USING (person_key)
    WHERE l.is_first_touch
    GROUP BY 1, 2, 3
),
applications AS (
    SELECT a.intake_key,
           pr.program_code,
           coalesce(ft.channel, 'Unknown')       AS channel,
           count(*)                              AS applications,
           count(*) FILTER (WHERE a.is_admitted) AS admitted,
           count(*) FILTER (WHERE EXISTS (
               SELECT 1 FROM dw.fact_payment p
               WHERE p.application_id = a.application_id AND p.payment_type = 'payment'
           ))                                    AS paid,
           count(*) FILTER (WHERE a.status = 'enrolled') AS enrolled
    FROM dw.fact_application a
    JOIN mart.v_program pr USING (program_key)
    LEFT JOIN mart.v_first_touch ft USING (person_key)
    GROUP BY 1, 2, 3
),
funnel AS (
    SELECT coalesce(l.intake_key, a.intake_key)     AS intake_key,
           coalesce(l.program_code, a.program_code) AS program_code,
           coalesce(l.channel, a.channel)           AS channel,
           coalesce(l.leads, 0)                     AS leads,
           coalesce(a.applications, 0)              AS applications,
           coalesce(a.admitted, 0)                  AS admitted,
           coalesce(a.paid, 0)                      AS paid,
           coalesce(a.enrolled, 0)                  AS enrolled
    FROM leads l
    FULL JOIN applications a ON a.intake_key IS NOT DISTINCT FROM l.intake_key
                            AND a.program_code = l.program_code
                            AND a.channel = l.channel
)
SELECT i.intake_code,
       i.start_date AS intake_start_date,
       f.program_code,
       (SELECT DISTINCT program_name FROM mart.v_program p WHERE p.program_code = f.program_code) AS program_name,
       f.channel,
       coalesce((SELECT DISTINCT channel_type FROM dw.dim_campaign c WHERE c.channel = f.channel), 'unknown')
           AS channel_type,
       f.leads, f.applications, f.admitted, f.paid, f.enrolled
FROM funnel f
LEFT JOIN dw.dim_intake i USING (intake_key);

CREATE UNIQUE INDEX mart_funnel_key ON mart.mart_funnel (intake_code, program_code, channel) NULLS NOT DISTINCT;
COMMENT ON MATERIALIZED VIEW mart.mart_funnel IS
    'Grain: intake x program x first-touch channel. Counts only; compute conversion from summed counts. (Q1)';

------------------------------------------------------------------------------
-- mart_marketing (Q2): channel x month
------------------------------------------------------------------------------
CREATE MATERIALIZED VIEW mart.mart_marketing AS
WITH months AS (
    SELECT DISTINCT d.month_start AS month
    FROM dw.dim_date d
    WHERE d.month_start BETWEEN (SELECT min(first_lead_month) FROM mart.v_first_touch)
                            AND (SELECT max(first_lead_month) FROM mart.v_first_touch)
),
channels AS (
    SELECT DISTINCT channel, channel_type FROM dw.dim_campaign WHERE channel <> 'Unknown'
),
grid AS (
    SELECT c.channel, c.channel_type, m.month FROM channels c CROSS JOIN months m
),
spend AS (
    SELECT c.channel, d.full_date AS month, sum(s.spend_kes) AS spend_kes, count(*) AS campaigns_with_spend
    FROM dw.fact_campaign_spend s
    JOIN dw.dim_campaign c USING (campaign_key)
    JOIN dw.dim_date d ON d.date_key = s.month_key
    GROUP BY 1, 2
),
paid_campaigns AS (
    SELECT channel, count(*) AS campaigns FROM dw.dim_campaign WHERE channel_type = 'paid' GROUP BY 1
),
leads AS (
    SELECT channel, first_lead_month AS month, count(*) AS new_leads FROM mart.v_first_touch GROUP BY 1, 2
),
enrolled AS (
    SELECT ft.channel, ft.first_lead_month AS month, count(*) AS enrolled
    FROM dw.fact_application a
    JOIN mart.v_first_touch ft USING (person_key)
    WHERE a.status = 'enrolled'
    GROUP BY 1, 2
),
monthly AS (
    SELECT g.channel, g.channel_type, g.month,
           s.spend_kes,
           coalesce(l.new_leads, 0) AS new_leads,
           coalesce(e.enrolled, 0)  AS enrolled,
           CASE WHEN g.channel_type = 'paid'
                THEN pc.campaigns - coalesce(s.campaigns_with_spend, 0) END AS campaigns_missing_spend
    FROM grid g
    LEFT JOIN spend s           ON s.channel = g.channel AND s.month = g.month
    LEFT JOIN leads l           ON l.channel = g.channel AND l.month = g.month
    LEFT JOIN enrolled e        ON e.channel = g.channel AND e.month = g.month
    LEFT JOIN paid_campaigns pc ON pc.channel = g.channel
),
rolling AS (
    SELECT m.*,
           sum(spend_kes) OVER w3 AS spend_3m,
           sum(new_leads) OVER w3 AS new_leads_3m,
           sum(enrolled)  OVER w3 AS enrolled_3m
    FROM monthly m
    WINDOW w3 AS (PARTITION BY channel ORDER BY month ROWS BETWEEN 2 PRECEDING AND CURRENT ROW)
)
SELECT channel, channel_type, month, spend_kes, new_leads, enrolled,
       round(spend_kes / nullif(new_leads, 0), 2)    AS cost_per_lead_kes,
       round(spend_kes / nullif(enrolled, 0), 2)     AS cost_per_enrolled_kes,
       round(spend_3m / nullif(new_leads_3m, 0), 2)  AS cost_per_lead_3m_avg_kes,
       round(spend_3m / nullif(enrolled_3m, 0), 2)   AS cost_per_enrolled_3m_avg_kes,
       campaigns_missing_spend
FROM rolling;

CREATE UNIQUE INDEX mart_marketing_key ON mart.mart_marketing (channel, month);
COMMENT ON MATERIALIZED VIEW mart.mart_marketing IS
    'Grain: channel x month. Cost is NULL for unpaid channels; campaigns_missing_spend > 0 marks incomplete months. (Q2)';

------------------------------------------------------------------------------
-- mart_revenue (Q3): intake x program
------------------------------------------------------------------------------
CREATE MATERIALIZED VIEW mart.mart_revenue AS
WITH per_application AS (
    SELECT a.application_id, a.intake_key, pr.program_code, a.status, dp.fee_kes,
           coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'payment'), 0) AS payments_kes,
           coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'refund'), 0)  AS refunds_kes,
           coalesce(sum(p.amount_kes), 0)                                           AS collected_kes
    FROM dw.fact_application a
    JOIN dw.dim_program dp USING (program_key)
    JOIN mart.v_program pr USING (program_key)
    LEFT JOIN dw.fact_payment p USING (application_id)
    GROUP BY a.application_id, a.intake_key, pr.program_code, a.status, dp.fee_kes
),
with_expected AS (
    SELECT pa.*,
           CASE pa.status
               WHEN 'enrolled'  THEN pa.fee_kes
               WHEN 'withdrawn' THEN greatest(pa.collected_kes, 0)
               ELSE 0
           END AS expected_kes
    FROM per_application pa
)
SELECT i.intake_code,
       i.start_date AS intake_start_date,
       w.program_code,
       (SELECT DISTINCT program_name FROM mart.v_program p WHERE p.program_code = w.program_code) AS program_name,
       count(*) FILTER (WHERE w.status = 'enrolled') AS enrolled,
       sum(w.payments_kes)                           AS payments_kes,
       sum(w.refunds_kes)                            AS refunds_kes,
       sum(w.collected_kes)                          AS collected_kes,
       sum(w.expected_kes)                           AS expected_kes,
       coalesce(sum(greatest(w.expected_kes - w.collected_kes, 0))
                FILTER (WHERE w.status = 'enrolled'), 0) AS outstanding_kes
FROM with_expected w
JOIN dw.dim_intake i USING (intake_key)
GROUP BY i.intake_code, i.start_date, w.program_code;

CREATE UNIQUE INDEX mart_revenue_key ON mart.mart_revenue (intake_code, program_code);
COMMENT ON MATERIALIZED VIEW mart.mart_revenue IS
    'Grain: intake x program. KES, net of refunds. Outstanding = enrolled only, never below 0. (Q3)';

------------------------------------------------------------------------------
-- mart_person_journey (Q4): one row per person who applied
------------------------------------------------------------------------------
-- An accumulating snapshot derived from the three facts (design decision 7.1).
-- The dashboard computes median and P90 over the filtered rows.
CREATE MATERIALIZED VIEW mart.mart_person_journey AS
WITH first_application AS (
    SELECT person_key, application_id, intake_key, program_code, applied_date
    FROM (
        SELECT a.person_key, a.application_id, a.intake_key, pr.program_code, d.full_date AS applied_date,
               row_number() OVER (PARTITION BY a.person_key
                                  ORDER BY d.full_date NULLS LAST, a.application_id) AS rn
        FROM dw.fact_application a
        JOIN mart.v_program pr USING (program_key)
        LEFT JOIN dw.dim_date d ON d.date_key = a.applied_date_key
    ) ranked
    WHERE rn = 1
),
first_payment AS (
    SELECT p.person_key, min(d.full_date) AS first_payment_date
    FROM dw.fact_payment p
    JOIN dw.dim_date d ON d.date_key = p.payment_date_key
    WHERE p.payment_type = 'payment'
    GROUP BY 1
)
SELECT fa.person_key,
       fa.application_id,
       i.intake_code,
       fa.program_code,
       coalesce(ft.channel, 'Unknown')            AS channel,
       ft.first_lead_date,
       fa.applied_date,
       fp.first_payment_date,
       fa.applied_date - ft.first_lead_date       AS days_to_apply,
       fp.first_payment_date - fa.applied_date    AS days_to_pay
FROM first_application fa
JOIN dw.dim_intake i USING (intake_key)
LEFT JOIN mart.v_first_touch ft USING (person_key)
LEFT JOIN first_payment fp USING (person_key);

CREATE UNIQUE INDEX mart_person_journey_key ON mart.mart_person_journey (person_key);
COMMENT ON MATERIALIZED VIEW mart.mart_person_journey IS
    'Grain: one row per person who applied (pseudonymous person_key). Negative or NULL days are excluded from statistics. (Q4)';

------------------------------------------------------------------------------
-- mart_reconciliation: where every source row and every shilling went
------------------------------------------------------------------------------
-- From the last PUBLISHED run: the newest run that ran the transform and whose
-- load committed (load steps are logged only after the commit). Payments also
-- carry money: raw KES = reported + duplicates + unattributed (assumption C-2),
-- which explains the gap between a naive sum of payments.csv and the dashboard.
CREATE MATERIALIZED VIEW mart.mart_reconciliation AS
WITH published AS (
    SELECT t.run_id
    FROM ops.step_log t
    JOIN ops.step_log l ON l.run_id = t.run_id AND l.step = 'load.fact_payment' AND l.status = 'succeeded'
    WHERE t.step = 'transform.payments'
    ORDER BY l.finished_at DESC
    LIMIT 1
),
counts AS (
    SELECT replace(s.step, 'transform.', '') AS source,
           (s.details->>'raw')::int          AS raw_rows,
           (s.details->>'staged')::int       AS loaded_rows,
           (s.details->>'merged')::int       AS merged_rows,
           (s.details->>'quarantined')::int  AS quarantined_rows,
           (s.details->>'suppressed')::int   AS suppressed_rows
    FROM ops.step_log s JOIN published USING (run_id)
    WHERE s.step LIKE 'transform.%'
),
issues AS (                             -- loaded rows that were fixed or flagged on the way
    SELECT replace(r.source_file, '.csv', '') AS source,
           count(*) FILTER (WHERE rc.action = 'fixed')   AS fixed_rows,
           count(*) FILTER (WHERE rc.action = 'flagged') AS flagged_rows,
           sum((r.details->>'amount_kes')::numeric) FILTER (WHERE r.reason_code = 'DUPLICATE_TXN')   AS duplicate_kes,
           sum((r.details->>'amount_kes')::numeric) FILTER (WHERE r.reason_code = 'UNKNOWN_STUDENT') AS unattributed_kes
    FROM ops.rejects r
    JOIN published USING (run_id)
    JOIN ops.reason_code rc USING (reason_code)
    GROUP BY 1
)
SELECT c.source,
       c.raw_rows, c.loaded_rows, c.merged_rows, c.quarantined_rows, c.suppressed_rows,
       coalesce(i.fixed_rows, 0)   AS fixed_rows,
       coalesce(i.flagged_rows, 0) AS flagged_rows,
       m.reported_kes,
       CASE WHEN c.source = 'payments' THEN coalesce(i.duplicate_kes, 0) END    AS duplicate_kes,
       CASE WHEN c.source = 'payments' THEN coalesce(i.unattributed_kes, 0) END AS unattributed_kes,
       m.reported_kes + coalesce(i.duplicate_kes, 0) + coalesce(i.unattributed_kes, 0) AS raw_kes
FROM counts c
LEFT JOIN issues i USING (source)
LEFT JOIN (SELECT 'payments' AS source, sum(amount_kes) AS reported_kes FROM dw.fact_payment) m USING (source);

CREATE UNIQUE INDEX mart_reconciliation_key ON mart.mart_reconciliation (source);
COMMENT ON MATERIALIZED VIEW mart.mart_reconciliation IS
    'Grain: one row per source file, for the last published run. raw = loaded + merged + quarantined + suppressed.';

------------------------------------------------------------------------------
-- Access (design decision 11.2): money only for finance.
------------------------------------------------------------------------------
GRANT SELECT ON mart.mart_funnel, mart.mart_marketing, mart.mart_person_journey TO bi_viewer;
GRANT SELECT ON mart.mart_revenue, mart.mart_reconciliation TO bi_finance;
