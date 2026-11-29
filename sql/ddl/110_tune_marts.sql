-- 110_tune_marts.sql
-- Performance tuning measured at 1M lead records (Stage 11, docs/performance.md).
-- Same results, less work; the two marts are rebuilt because a materialised
-- view's query cannot be altered in place.
--
-- mart_funnel: "paid" was a correlated EXISTS run once per application
--   (300,000 index probes at 1M leads). Paid applications are now found once,
--   as a set, and joined.
-- mart_person_journey: the first application per person used row_number() and
--   WHERE rn = 1. The planner cannot estimate that filter (it guessed 1,500 rows
--   for 300,000) and chose a nested loop over fact_lead. DISTINCT ON is
--   estimated from the person_key statistics and planned with hash joins.
--
-- No new indexes: the covering indexes tried saved < 7% on these full-population
-- aggregates, not worth slower inserts on three fact tables (see the doc).

DROP MATERIALIZED VIEW mart.mart_funnel;
DROP MATERIALIZED VIEW mart.mart_person_journey;

CREATE MATERIALIZED VIEW mart.mart_funnel AS
WITH leads AS (
    SELECT l.intake_key, pr.program_code, ft.channel, count(*) AS leads
    FROM dw.fact_lead l
    JOIN mart.v_program pr USING (program_key)
    JOIN mart.v_first_touch ft USING (person_key)
    WHERE l.is_first_touch
    GROUP BY 1, 2, 3
),
paid_applications AS (                 -- applications with at least one payment, each once
    SELECT DISTINCT application_id FROM dw.fact_payment WHERE payment_type = 'payment'
),
applications AS (
    SELECT a.intake_key,
           pr.program_code,
           coalesce(ft.channel, 'Unknown')       AS channel,
           count(*)                              AS applications,
           count(*) FILTER (WHERE a.is_admitted) AS admitted,
           count(pa.application_id)              AS paid,
           count(*) FILTER (WHERE a.status = 'enrolled') AS enrolled
    FROM dw.fact_application a
    JOIN mart.v_program pr USING (program_key)
    LEFT JOIN mart.v_first_touch ft USING (person_key)
    LEFT JOIN paid_applications pa USING (application_id)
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

CREATE MATERIALIZED VIEW mart.mart_person_journey AS
WITH first_application AS (            -- the earliest application of each person
    SELECT DISTINCT ON (a.person_key)
           a.person_key, a.application_id, a.intake_key, pr.program_code, d.full_date AS applied_date
    FROM dw.fact_application a
    JOIN mart.v_program pr USING (program_key)
    LEFT JOIN dw.dim_date d ON d.date_key = a.applied_date_key
    ORDER BY a.person_key, a.applied_date_key NULLS LAST, a.application_id   -- yyyymmdd keys sort as dates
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

GRANT SELECT ON mart.mart_funnel, mart.mart_person_journey TO bi_viewer;
