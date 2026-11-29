# Benchmark: before

2026-11-27 16:00 UTC · PostgreSQL 16.16 · database `moringa_perf`

| Table | Rows |
|---|---:|
| dw.dim_person | 932,000 |
| dw.fact_lead | 1,000,000 |
| dw.fact_application | 300,000 |
| dw.fact_payment | 426,300 |
| mart.mart_person_journey | 300,000 |

| Query | Median (ms) | Runs (ms) |
|---|---:|---|
| q1_funnel | 1,339.2 | 1339.2, 1337.7, 1311.2, 1391.7, 1477.2 |
| q2_marketing_efficiency | 1,060.2 | 1064.4, 1060.2, 1199.4, 978.2, 1005.2 |
| q3_revenue_vs_expected | 864.4 | 858.0, 864.6, 864.4, 853.9, 866.2 |
| q4_time_to_convert | 1,603.1 | 1603.1, 1595.7, 1588.8, 1615.7, 1644.1 |
| q5_duplicate_leads | 1,396.2 | 1396.2, 1375.3, 1508.9, 1383.8, 1415.8 |

| Mart refresh (CONCURRENTLY) | Median (ms) |
|---|---:|
| mart_funnel | 1,890.1 |
| mart_marketing | 387.0 |
| mart_revenue | 1,495.6 |
| mart_person_journey | 3,902.4 |
| mart_reconciliation | 211.2 |
| total | 7,886.3 |

| Dashboard callback (cold cache) | Median (ms) |
|---|---:|
| funnel tiles | 9.4 |
| funnel chart | 23.5 |
| funnel by channel | 26.3 |
| time to convert | 243.3 |
| funnel table | 9.9 |
| marketing by channel | 41.7 |
| marketing trend | 99.5 |
| revenue | 31.0 |
| reconciliation | 5.1 |
