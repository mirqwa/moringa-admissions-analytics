-- Q1. Funnel by intake and program: leads -> applications -> admitted -> paid,
--     with the conversion rate of each step.
--
-- Definitions (design section 5, the metric contract):
--   Lead        a PERSON with at least one lead record, counted once, in the intake
--               and program of their FIRST lead record (first-touch).
--   Application one application record, in the intake written on the application.
--   Admitted    status Admitted, Enrolled or Withdrawn (all were offered a place).
--   Paid        an application with at least one payment (not a refund).
--   Conversion  count at a stage / count at the previous stage; NULL ("-") when the
--               previous stage is 0.
--
-- Programs are grouped by program_code, so "Software Engineering" and its renamed
-- version "Full-Stack Software Engineering" are one program, shown under the
-- current name. Leads and applications are counted separately, then joined on
-- (intake, program), because an application's intake can differ from its
-- lead's (it does in 2.2% of cases).
--
-- Tuned at 1M lead records (docs/performance.md): paid applications are found once, as
-- a set, instead of a correlated EXISTS per application. 1.49 s -> 0.97 s, same result.

WITH program AS (                      -- program_key -> lineage code and current name
    SELECT p.program_key, p.program_code, cur.program_name
    FROM dw.dim_program p
    JOIN dw.dim_program cur ON cur.program_code = p.program_code AND cur.is_current
),
leads AS (
    SELECT l.intake_key, pr.program_code, count(*) AS leads
    FROM dw.fact_lead l
    JOIN program pr USING (program_key)
    WHERE l.is_first_touch                -- one row per person
    GROUP BY 1, 2
),
paid_applications AS (                 -- applications with at least one payment, each once
    SELECT DISTINCT application_id FROM dw.fact_payment WHERE payment_type = 'payment'
),
applications AS (
    SELECT a.intake_key,
           pr.program_code,
           count(*)                                    AS applications,
           count(*) FILTER (WHERE a.is_admitted)       AS admitted,
           count(pa.application_id)                    AS paid
    FROM dw.fact_application a
    JOIN program pr USING (program_key)
    LEFT JOIN paid_applications pa USING (application_id)
    GROUP BY 1, 2
),
funnel AS (
    SELECT coalesce(l.intake_key, a.intake_key)        AS intake_key,
           coalesce(l.program_code, a.program_code)    AS program_code,
           coalesce(l.leads, 0)                        AS leads,
           coalesce(a.applications, 0)                 AS applications,
           coalesce(a.admitted, 0)                     AS admitted,
           coalesce(a.paid, 0)                         AS paid
    FROM leads l
    FULL JOIN applications a ON a.intake_key IS NOT DISTINCT FROM l.intake_key
                            AND a.program_code = l.program_code
)
SELECT i.intake_code,
       f.program_code,
       (SELECT DISTINCT program_name FROM program p WHERE p.program_code = f.program_code) AS program_name,
       f.leads,
       f.applications,
       f.admitted,
       f.paid,
       round(100.0 * f.applications / nullif(f.leads, 0), 1)        AS lead_to_application_pct,
       round(100.0 * f.admitted     / nullif(f.applications, 0), 1) AS application_to_admitted_pct,
       round(100.0 * f.paid         / nullif(f.admitted, 0), 1)     AS admitted_to_paid_pct
FROM funnel f
LEFT JOIN dw.dim_intake i USING (intake_key)   -- a lead too late for any intake has no intake yet
ORDER BY i.start_date NULLS LAST, f.program_code;
