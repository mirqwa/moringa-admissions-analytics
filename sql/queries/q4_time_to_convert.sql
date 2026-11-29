-- Q4. For each person: days from first lead date to application date to first
--     payment date. Median and 90th percentile by program.
--
-- Definitions (design section 5):
--   First lead date     created date of the person's first lead record (first-touch).
--   Application date    applied date of the person's FIRST application (earliest
--                       applied date; ties: lowest application_id). Its program is
--                       the program the person is reported under.
--   First payment date  earliest payment (not a refund) of that person.
--   Days to apply       application date - first lead date.
--   Days to pay         first payment date - application date.
--   Percentiles         percentile_cont (interpolated), so a median can be x.5.
--   Excluded            durations that are NULL (step not reached, or the date was
--                       invalid and set to NULL) are left out; NEGATIVE durations
--                       (a step before the previous one) are left out AND counted,
--                       so the exclusion is visible. 0 on the current data.
--
-- Tuned at 1M lead records (docs/performance.md): the first application per person
-- uses DISTINCT ON, not row_number() ... WHERE rn = 1, whose row count the planner
-- cannot estimate (it guessed 1,500 for 300,000 and chose a slow nested loop).
-- 1.84 s -> 1.25 s, same result. The dashboard reads mart_person_journey instead.

WITH first_lead AS (
    SELECT l.person_key, d.full_date AS first_lead_date
    FROM dw.fact_lead l
    JOIN dw.dim_date d ON d.date_key = l.created_date_key
    WHERE l.is_first_touch
),
first_application AS (                 -- the earliest application of each person
    SELECT DISTINCT ON (a.person_key)
           a.person_key, a.application_id, pr.program_code, d.full_date AS applied_date
    FROM dw.fact_application a
    JOIN dw.dim_program pr USING (program_key)
    LEFT JOIN dw.dim_date d ON d.date_key = a.applied_date_key
    ORDER BY a.person_key, a.applied_date_key NULLS LAST, a.application_id   -- yyyymmdd keys sort as dates
),
first_payment AS (
    SELECT p.person_key, min(d.full_date) AS first_payment_date
    FROM dw.fact_payment p
    JOIN dw.dim_date d ON d.date_key = p.payment_date_key
    WHERE p.payment_type = 'payment'
    GROUP BY 1
),
journey AS (                           -- one row per person who applied
    SELECT fa.person_key,
           fa.program_code,
           fl.first_lead_date,
           fa.applied_date,
           fp.first_payment_date,
           fa.applied_date - fl.first_lead_date        AS days_to_apply,
           fp.first_payment_date - fa.applied_date     AS days_to_pay
    FROM first_application fa
    LEFT JOIN first_lead fl USING (person_key)       -- 240 applicants have no lead record
    LEFT JOIN first_payment fp USING (person_key)
)
SELECT j.program_code,
       (SELECT program_name FROM dw.dim_program p WHERE p.program_code = j.program_code AND p.is_current)
                                                                            AS program_name,
       count(*)                                                            AS applicants,
       count(*) FILTER (WHERE days_to_apply >= 0)                          AS apply_n,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_apply) FILTER (WHERE days_to_apply >= 0)
                                                                            AS days_to_apply_median,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY days_to_apply) FILTER (WHERE days_to_apply >= 0)
                                                                            AS days_to_apply_p90,
       count(*) FILTER (WHERE days_to_apply < 0)                           AS apply_excluded_negative,
       count(*) FILTER (WHERE days_to_pay >= 0)                            AS pay_n,
       percentile_cont(0.5) WITHIN GROUP (ORDER BY days_to_pay) FILTER (WHERE days_to_pay >= 0)
                                                                            AS days_to_pay_median,
       percentile_cont(0.9) WITHIN GROUP (ORDER BY days_to_pay) FILTER (WHERE days_to_pay >= 0)
                                                                            AS days_to_pay_p90,
       count(*) FILTER (WHERE days_to_pay < 0)                             AS pay_excluded_negative
FROM journey j
GROUP BY j.program_code
ORDER BY j.program_code;
