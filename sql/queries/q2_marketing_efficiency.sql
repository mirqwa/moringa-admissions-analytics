-- Q2. Cost per lead (CPL) and cost per enrolled student by channel and month,
--     with a 3-month rolling average.
--
-- Definitions (design section 5):
--   Spend      campaign spend in KES, by the channel of the campaign and the spend month.
--   New leads  people whose FIRST lead record (first-touch) came through the channel,
--              by the month of that first lead.
--   Enrolled   applications with status Enrolled whose person's first touch was the
--              channel, by the month of that first touch (ties cost to the month the
--              money was spent).
--   CPL        spend / new leads.  Cost per enrolled = spend / enrolled.
--   Unpaid channels (WhatsApp, Referral, Events, Organic) have NO spend: their cost
--   is NULL ("no spend"), not 0, which would make them look free and best.
--   Missing campaign-months are left missing, not zero (assumption C-1), and are
--   counted in campaigns_missing_spend so the month can be marked as incomplete.
--
-- Rolling average: the ratio of 3-month SUMS (spend of the last 3 months / leads of
-- the last 3 months), i.e. weighted by volume. An average of three monthly ratios
-- would let a month with a handful of leads swing it. "Last 3 months" counts
-- calendar months, so every channel has a row for every month (the month grid).

WITH months AS (                       -- every month that has leads or spend
    SELECT DISTINCT d.month_start AS month
    FROM dw.dim_date d
    WHERE d.month_start BETWEEN
          (SELECT min(dd.month_start) FROM dw.fact_lead l JOIN dw.dim_date dd ON dd.date_key = l.created_date_key)
      AND (SELECT max(dd.month_start) FROM dw.fact_lead l JOIN dw.dim_date dd ON dd.date_key = l.created_date_key)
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
paid_campaigns AS (                    -- how many campaigns of each paid channel should report spend
    SELECT channel, count(*) AS campaigns FROM dw.dim_campaign WHERE channel_type = 'paid' GROUP BY 1
),
first_touch AS (                       -- one row per person: channel and month of the first lead
    SELECT l.person_key, c.channel, d.month_start AS month
    FROM dw.fact_lead l
    JOIN dw.dim_campaign c USING (campaign_key)
    JOIN dw.dim_date d ON d.date_key = l.created_date_key
    WHERE l.is_first_touch
),
leads AS (
    SELECT channel, month, count(*) AS new_leads FROM first_touch GROUP BY 1, 2
),
enrolled AS (
    SELECT ft.channel, ft.month, count(*) AS enrolled
    FROM dw.fact_application a
    JOIN first_touch ft USING (person_key)
    WHERE a.status = 'enrolled'
    GROUP BY 1, 2
),
monthly AS (
    SELECT g.channel,
           g.month,
           s.spend_kes,                                         -- NULL for unpaid channels
           coalesce(l.new_leads, 0) AS new_leads,
           coalesce(e.enrolled, 0)  AS enrolled,
           CASE WHEN g.channel_type = 'paid'
                THEN pc.campaigns - coalesce(s.campaigns_with_spend, 0) END AS campaigns_missing_spend
    FROM grid g
    LEFT JOIN spend s          ON s.channel = g.channel AND s.month = g.month
    LEFT JOIN leads l          ON l.channel = g.channel AND l.month = g.month
    LEFT JOIN enrolled e       ON e.channel = g.channel AND e.month = g.month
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
SELECT channel,
       month,
       spend_kes,
       new_leads,
       enrolled,
       round(spend_kes / nullif(new_leads, 0), 2)    AS cost_per_lead_kes,
       round(spend_kes / nullif(enrolled, 0), 2)     AS cost_per_enrolled_kes,
       round(spend_3m / nullif(new_leads_3m, 0), 2)  AS cost_per_lead_3m_avg_kes,
       round(spend_3m / nullif(enrolled_3m, 0), 2)   AS cost_per_enrolled_3m_avg_kes,
       campaigns_missing_spend
FROM rolling
ORDER BY channel, month;
