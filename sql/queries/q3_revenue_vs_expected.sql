-- Q3. Collected revenue versus expected fees per intake, net of refunds, in KES.
--
-- Definitions (design section 5; assumptions C-2 and C-3):
--   Collected   payments minus refunds (refunds are stored negative), after
--               duplicates were removed, for the applications of the intake.
--   Expected    Enrolled: the program fee in effect on the intake START date (the
--               SCD2 version the application points to: 210,000 for Software
--               Engineering from the 2026-03 intake, 200,000 before).
--               Withdrawn: what the student kept (net collected, never below 0),
--               so nothing is outstanding for them.
--               Other statuses owe nothing (and have paid nothing in this data).
--   Outstanding expected - collected per ENROLLED application, never below 0, summed.
--   Payments that match no application (UNKNOWN_STUDENT) belong to no intake; their
--   total is reported separately as "unattributed" (mart_reconciliation).

WITH per_application AS (
    SELECT a.application_id,
           a.intake_key,
           a.status,
           pr.fee_kes,
           coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'payment'), 0) AS payments_kes,
           coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'refund'), 0)  AS refunds_kes,
           coalesce(sum(p.amount_kes), 0)                                           AS collected_kes
    FROM dw.fact_application a
    JOIN dw.dim_program pr USING (program_key)          -- the version valid on the intake start date
    LEFT JOIN dw.fact_payment p USING (application_id)
    GROUP BY a.application_id, a.intake_key, a.status, pr.fee_kes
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
       i.start_date,
       count(*) FILTER (WHERE w.status = 'enrolled')                         AS enrolled,
       sum(w.payments_kes)                                                   AS payments_kes,
       sum(w.refunds_kes)                                                    AS refunds_kes,
       sum(w.collected_kes)                                                  AS collected_kes,
       sum(w.expected_kes)                                                   AS expected_kes,
       coalesce(sum(greatest(w.expected_kes - w.collected_kes, 0))
                FILTER (WHERE w.status = 'enrolled'), 0)                     AS outstanding_kes,
       round(100.0 * sum(w.collected_kes) / nullif(sum(w.expected_kes), 0), 1) AS collected_pct
FROM with_expected w
JOIN dw.dim_intake i USING (intake_key)
GROUP BY i.intake_code, i.start_date
ORDER BY i.start_date;
