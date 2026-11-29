# Benchmark: after

2026-11-27 16:36 UTC · PostgreSQL 16.16 · database `moringa_perf`

| Table | Rows |
|---|---:|
| dw.dim_person | 932,000 |
| dw.fact_lead | 1,000,000 |
| dw.fact_application | 300,000 |
| dw.fact_payment | 426,300 |
| mart.mart_person_journey | 300,000 |

| Query | Median (ms) | Runs (ms) |
|---|---:|---|
| q1_funnel | 974.3 | 974.3, 958.9, 975.1, 961.8, 986.7 |
| q2_marketing_efficiency | 1,076.5 | 1120.8, 1111.2, 1076.5, 1067.5, 1075.4 |
| q3_revenue_vs_expected | 960.2 | 960.2, 955.5, 960.3, 955.7, 968.3 |
| q4_time_to_convert | 1,229.9 | 1238.8, 1216.0, 1229.9, 1223.2, 1243.8 |
| q5_duplicate_leads | 1,454.9 | 1473.3, 1490.1, 1454.9, 1445.3, 1450.7 |

| Mart refresh (CONCURRENTLY) | Median (ms) |
|---|---:|
| mart_funnel | 1,891.5 |
| mart_marketing | 392.3 |
| mart_revenue | 1,531.0 |
| mart_person_journey | 3,399.9 |
| mart_reconciliation | 229.1 |
| total | 7,443.8 |

| Dashboard callback (cold cache) | Median (ms) |
|---|---:|
| funnel tiles | 11.2 |
| funnel chart | 28.1 |
| funnel by channel | 29.4 |
| time to convert | 260.4 |
| funnel table | 12.4 |
| marketing by channel | 47.6 |
| marketing trend | 100.7 |
| revenue | 35.7 |
| reconciliation | 7.8 |
