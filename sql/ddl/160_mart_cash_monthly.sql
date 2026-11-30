-- 160_mart_cash_monthly.sql
-- Cash received each month (dashboard, Revenue tab): payments and refunds by the month they
-- happened, per intake and program, so the shared intake / program / date filters apply.
-- Finance only, like every other money mart (design decision 11.2). Refunds stay negative, as in
-- dw.fact_payment and mart_revenue: net_kes = payments_kes + refunds_kes, and its total equals
-- collected revenue (mart_revenue.collected_kes).

CREATE MATERIALIZED VIEW mart.mart_cash_monthly AS
SELECT date_trunc('month', d.full_date)::date                                       AS month,
       i.intake_code,
       i.start_date                                                                 AS intake_start_date,
       pr.program_code,
       coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'payment'), 0)     AS payments_kes,
       coalesce(sum(p.amount_kes) FILTER (WHERE p.payment_type = 'refund'), 0)      AS refunds_kes,
       sum(p.amount_kes)                                                            AS net_kes,
       count(*) FILTER (WHERE p.payment_type = 'payment')                           AS payments,
       count(*) FILTER (WHERE p.payment_type = 'refund')                            AS refunds
FROM dw.fact_payment p
JOIN dw.dim_date d ON d.date_key = p.payment_date_key
JOIN dw.dim_intake i USING (intake_key)
JOIN mart.v_program pr USING (program_key)
GROUP BY 1, 2, 3, 4;

CREATE UNIQUE INDEX mart_cash_monthly_key ON mart.mart_cash_monthly (month, intake_code, program_code);
COMMENT ON MATERIALIZED VIEW mart.mart_cash_monthly IS
    'Grain: one row per payment month x intake x program. Refunds negative; net = payments + refunds.';

GRANT SELECT ON mart.mart_cash_monthly TO bi_finance;
