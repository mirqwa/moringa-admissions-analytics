# Performance at 1M rows (Task 1.3)

**Result.** At 1,000,000 lead records the slowest query, Q4 time-to-convert, went from
**1.60 s to 1.23 s (−23%)**, and Q1 funnel from **1.34 s to 0.97 s (−27%)**, with identical
results. Neither change needed a new index. The dashboard does not run these queries: it
reads the marts, and every tab draws in **under 2 s** from a cold server start (1.5 s for the funnel, the heaviest; a browser's very first visit adds about 1 s to load the JavaScript). The data volume
makes almost no difference to that time.

## The test data

`make perf-data` (`scripts/generate_scale_data.py`) builds a separate database, `moringa_perf`,
on its own PostgreSQL container (`db-perf`, port 5434), so the test can neither fill nor slow
the development database. The script runs the real pipeline on the real files, then copies the
cleaned warehouse 50 times in SQL. Each copy gets new person keys and hashes, and suffixed
business keys. Dates, programs, intakes and campaigns are kept, so every rate, cost per lead
and median duration stays exactly as in the real data. `tests/integration/test_scale_data.py`
checks this at 3 copies. Campaign spend (one row per campaign and month) is multiplied by
50 instead of copied.

| Table | Rows |
|---|---:|
| dw.fact_lead (largest fact) | 1,000,000 |
| dw.dim_person | 932,000 |
| dw.fact_payment | 426,300 |
| dw.fact_application | 300,000 |
| mart.mart_person_journey | 300,000 |

The database is 735 MB and takes 2 min 20 s to build. Measured on a laptop (i7-11370H, 8
threads, 16 GB) running PostgreSQL 16.16 in Docker with default settings (`shared_buffers`
128 MB, `work_mem` 4 MB, JIT on).

## Method

`make perf-bench LABEL=before|after` (`scripts/benchmark_queries.py`) measures each query as
one warm-up run followed by 5 runs of `EXPLAIN (ANALYZE, BUFFERS)`, and reports the median.
The plan of the median run is saved in `sql/perf/<label>/`, along with `summary.md`. The
same script also times:
- the weekly publish step (`REFRESH MATERIALIZED VIEW CONCURRENTLY` of each mart);
- every dashboard callback, through the real Flask app with the result cache cleared.

Times vary by about ±10% from one run to the next, so Q2, Q3 and Q5, which were not changed,
move within that range.

## Before and after

| | Before (ms) | After (ms) | Change |
|---|---:|---:|---:|
| Q1 funnel | 1,339 | 974 | **−27%** |
| Q2 marketing efficiency | 1,060 | 1,077 | (not changed) |
| Q3 revenue vs expected | 864 | 960 | (not changed) |
| **Q4 time to convert (slowest)** | **1,603** | **1,230** | **−23%** |
| Q5 duplicate leads | 1,396 | 1,455 | (not changed) |
| Weekly mart refresh, all five | 7,886 | 7,444 | −6% |
| of which `mart_person_journey` | 3,902 | 3,400 | −13% |

### Q4: what the plan showed (`sql/perf/before/q4_time_to_convert.txt`)

The first application per person was picked with `row_number() … WHERE rn = 1`. PostgreSQL
cannot estimate how many rows that filter keeps: it guessed **1,500 rows where there are
300,000**. With so few rows expected, it chose a nested loop that looks up `fact_lead` once
per applicant. That meant 300,000 index scans and 2 million buffer hits, about 0.8 s of the
1.6 s. Four sorts and hashes also spilled to disk.

### The plans: `EXPLAIN (ANALYZE, BUFFERS)` of Q4

The lines to compare are `Subquery Scan on ranked … rows=1500 … actual … rows=300000` (the
misestimate) and the `Nested Loop … loops=300000` it causes. After the rewrite, the estimate is
right (`rows=300000`) and hash joins replace the 300,000 lookups. All five queries, before and
after, are in `sql/perf/before/` and `sql/perf/after/`.

<details><summary>Before: 1,603 ms</summary>

```
-- q4_time_to_convert.sql: median 1603.1 ms of 5 runs [1603.1, 1595.7, 1588.8, 1615.7, 1644.1]
GroupAggregate  (cost=116967.45..119319.90 rows=200 width=136) (actual time=1525.377..1595.520 rows=4 loops=1)
  Group Key: ranked.program_code
  Buffers: shared hit=2055232 read=8205, temp read=4805 written=5547
  ->  Sort  (cost=116967.45..116971.20 rows=1500 width=44) (actual time=1509.873..1536.755 rows=300000 loops=1)
        Sort Key: ranked.program_code
        Sort Method: external merge  Disk: 7032kB
        Buffers: shared hit=2055224 read=8205, temp read=4805 written=5547
        ->  Nested Loop Left Join  (cost=97822.74..116888.32 rows=1500 width=44) (actual time=493.397..1445.009 rows=300000 loops=1)
              Buffers: shared hit=2055224 read=8205, temp read=3926 written=4664
              ->  Hash Right Join  (cost=97822.04..104946.93 rows=1500 width=48) (actual time=493.336..662.967 rows=300000 loops=1)
                    Hash Cond: (p.person_key = ranked.person_key)
                    Buffers: shared hit=3224 read=8205, temp read=3926 written=4664
                    ->  HashAggregate  (cost=39796.15..45108.91 rows=131314 width=12) (actual time=145.708..196.467 rows=153150 loops=1)
                          Group Key: p.person_key
                          Planned Partitions: 4  Batches: 5  Memory Usage: 8241kB  Disk Usage: 7320kB
                          Buffers: shared hit=2043 read=5083, temp read=689 written=1422
                          ->  Hash Join  (cost=33.64..13558.65 rows=409561 width=12) (actual time=0.208..79.674 rows=408350 loops=1)
                                Hash Cond: (p.payment_date_key = d_1.date_key)
                                Buffers: shared hit=2043 read=5083
                                ->  Seq Scan on fact_payment p  (cost=0.00..12445.75 rows=409561 width=12) (actual time=0.048..42.392 rows=408350 loops=1)
                                      Filter: (payment_type = 'payment'::text)
                                      Rows Removed by Filter: 17950
                                      Buffers: shared hit=2034 read=5083
                                ->  Hash  (cost=19.95..19.95 rows=1095 width=8) (actual time=0.146..0.146 rows=1095 loops=1)
                                      Buckets: 2048  Batches: 1  Memory Usage: 59kB
                                      Buffers: shared hit=9
                                      ->  Seq Scan on dim_date d_1  (cost=0.00..19.95 rows=1095 width=8) (actual time=0.011..0.063 rows=1095 loops=1)
                                            Buffers: shared hit=9
                    ->  Hash  (cost=58007.14..58007.14 rows=1500 width=44) (actual time=347.561..347.565 rows=300000 loops=1)
                          Buckets: 262144 (originally 2048)  Batches: 4 (originally 1)  Memory Usage: 6145kB
                          Buffers: shared hit=1181 read=3122, temp read=1511 written=2503
                          ->  Subquery Scan on ranked  (cost=47507.14..58007.14 rows=1500 width=44) (actual time=172.035..299.290 rows=300000 loops=1)
                                Filter: (ranked.rn = 1)
                                Buffers: shared hit=1181 read=3122, temp read=1511 written=1516
                                ->  WindowAgg  (cost=47507.14..54257.14 rows=300000 width=65) (actual time=172.030..282.382 rows=300000 loops=1)
                                      Run Condition: (row_number() OVER (?) <= 1)
                                      Buffers: shared hit=1181 read=3122, temp read=1511 written=1516
                                      ->  Sort  (cost=47507.14..48257.14 rows=300000 width=57) (actual time=171.996..198.604 rows=300000 loops=1)
                                            Sort Key: a.person_key, d_2.full_date, a.application_id
                                            Sort Method: external merge  Disk: 12088kB
                                            Buffers: shared hit=1181 read=3122, temp read=1511 written=1516
                                            ->  Hash Left Join  (cost=58.71..8934.73 rows=300000 width=57) (actual time=20.676..105.578 rows=300000 loops=1)
                                                  Hash Cond: (a.applied_date_key = d_2.date_key)
                                                  Buffers: shared hit=1181 read=3122
                                                  ->  Hash Join  (cost=25.07..8110.56 rows=300000 width=57) (actual time=20.460..78.091 rows=300000 loops=1)
                                                        Hash Cond: (a.program_key = pr.program_key)
                                                        Buffers: shared hit=1177 read=3117
                                                        ->  Seq Scan on fact_application a  (cost=0.00..7293.00 rows=300000 width=29) (actual time=0.009..18.168 rows=300000 loops=1)
                                                              Buffers: shared hit=1176 read=3117
                                                        ->  Hash  (cost=16.70..16.70 rows=670 width=36) (actual time=20.434..20.435 rows=5 loops=1)
                                                              Buckets: 1024  Batches: 1  Memory Usage: 9kB
                                                              Buffers: shared hit=1
                                                              ->  Seq Scan on dim_program pr  (cost=0.00..16.70 rows=670 width=36) (actual time=20.414..20.417 rows=5 loops=1)
                                                                    Buffers: shared hit=1
                                                  ->  Hash  (cost=19.95..19.95 rows=1095 width=8) (actual time=0.197..0.198 rows=1095 loops=1)
                                                        Buckets: 2048  Batches: 1  Memory Usage: 59kB
                                                        Buffers: shared hit=4 read=5
                                                        ->  Seq Scan on dim_date d_2  (cost=0.00..19.95 rows=1095 width=8) (actual time=0.020..0.089 rows=1095 loops=1)
                                                              Buffers: shared hit=4 read=5
              ->  Nested Loop  (cost=0.70..7.95 rows=1 width=12) (actual time=0.002..0.002 rows=1 loops=300000)
                    Buffers: shared hit=2052000
                    ->  Index Scan using fact_lead_one_first_touch_per_person on fact_lead l  (cost=0.42..7.66 rows=1 width=12) (actual time=0.002..0.002 rows=1 loops=300000)
                          Index Cond: (person_key = ranked.person_key)
                          Buffers: shared hit=1188000
                    ->  Index Scan using dim_date_pkey on dim_date d  (cost=0.28..0.30 rows=1 width=8) (actual time=0.001..0.001 rows=1 loops=288000)
                          Index Cond: (date_key = l.created_date_key)
                          Buffers: shared hit=864000
  SubPlan 1
    ->  Bitmap Heap Scan on dim_program p_1  (cost=4.17..11.27 rows=2 width=32) (actual time=0.017..0.017 rows=1 loops=4)
          Recheck Cond: (program_code = ranked.program_code)
          Filter: is_current
          Rows Removed by Filter: 0
          Heap Blocks: exact=4
          Buffers: shared hit=8
          ->  Bitmap Index Scan on dim_program_no_overlap  (cost=0.00..4.17 rows=3 width=0) (actual time=0.008..0.008 rows=1 loops=4)
                Index Cond: (program_code = ranked.program_code)
                Buffers: shared hit=4
Planning:
  Buffers: shared hit=4 read=12
Planning Time: 0.695 ms
JIT:
  Functions: 80
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 2.772 ms, Inlining 0.000 ms, Optimization 0.930 ms, Emission 22.523 ms, Total 26.225 ms
Execution Time: 1603.084 ms
```
</details>

<details><summary>After: 1,230 ms</summary>

```
-- q4_time_to_convert.sql: median 1229.9 ms of 5 runs [1238.8, 1216.0, 1229.9, 1223.2, 1243.8]
GroupAggregate  (cost=183459.94..204468.64 rows=200 width=136) (actual time=1151.090..1220.827 rows=4 loops=1)
  Group Key: fa.program_code
  Buffers: shared hit=11947 read=12813, temp read=7989 written=8732
  ->  Sort  (cost=183459.94..184209.94 rows=300000 width=44) (actual time=1135.547..1163.661 rows=300000 loops=1)
        Sort Key: fa.program_code
        Sort Method: external merge  Disk: 7024kB
        Buffers: shared hit=11939 read=12813, temp read=7989 written=8732
        ->  Hash Left Join  (cost=106356.36..146938.54 rows=300000 width=44) (actual time=561.218..1081.416 rows=300000 loops=1)
              Hash Cond: (fa.person_key = fp.person_key)
              Buffers: shared hit=11939 read=12813, temp read=7111 written=7850
              ->  Hash Right Join  (cost=58427.78..98222.44 rows=300000 width=48) (actual time=310.964..729.843 rows=300000 loops=1)
                    Hash Cond: (l.person_key = fa.person_key)
                    Buffers: shared hit=4813 read=12813, temp read=5355 written=5361
                    ->  Hash Join  (cost=33.64..25775.14 rows=921200 width=12) (actual time=0.304..176.799 rows=920000 loops=1)
                          Hash Cond: (l.created_date_key = d.date_key)
                          Buffers: shared hit=510 read=12813
                          ->  Seq Scan on fact_lead l  (cost=0.00..23314.00 rows=921200 width=12) (actual time=0.115..90.968 rows=920000 loops=1)
                                Filter: is_first_touch
                                Rows Removed by Filter: 80000
                                Buffers: shared hit=501 read=12813
                          ->  Hash  (cost=19.95..19.95 rows=1095 width=8) (actual time=0.176..0.176 rows=1095 loops=1)
                                Buckets: 2048  Batches: 1  Memory Usage: 59kB
                                Buffers: shared hit=9
                                ->  Seq Scan on dim_date d  (cost=0.00..19.95 rows=1095 width=8) (actual time=0.006..0.071 rows=1095 loops=1)
                                      Buffers: shared hit=9
                    ->  Hash  (cost=52007.14..52007.14 rows=300000 width=44) (actual time=310.264..310.268 rows=300000 loops=1)
                          Buckets: 131072  Batches: 4  Memory Usage: 4529kB
                          Buffers: shared hit=4303, temp read=1665 written=2660
                          ->  Subquery Scan on fa  (cost=47507.14..52007.14 rows=300000 width=44) (actual time=187.466..260.013 rows=300000 loops=1)
                                Buffers: shared hit=4303, temp read=1665 written=1671
                                ->  Unique  (cost=47507.14..49007.14 rows=300000 width=61) (actual time=187.439..237.937 rows=300000 loops=1)
                                      Buffers: shared hit=4303, temp read=1665 written=1671
                                      ->  Sort  (cost=47507.14..48257.14 rows=300000 width=61) (actual time=187.437..215.110 rows=300000 loops=1)
                                            Sort Key: a.person_key, a.applied_date_key, a.application_id
                                            Sort Method: external merge  Disk: 13320kB
                                            Buffers: shared hit=4303, temp read=1665 written=1671
                                            ->  Hash Left Join  (cost=58.71..8934.73 rows=300000 width=61) (actual time=27.735..112.652 rows=300000 loops=1)
                                                  Hash Cond: (a.applied_date_key = d_1.date_key)
                                                  Buffers: shared hit=4303
                                                  ->  Hash Join  (cost=25.07..8110.56 rows=300000 width=57) (actual time=27.539..83.395 rows=300000 loops=1)
                                                        Hash Cond: (a.program_key = pr.program_key)
                                                        Buffers: shared hit=4294
                                                        ->  Seq Scan on fact_application a  (cost=0.00..7293.00 rows=300000 width=29) (actual time=0.005..14.256 rows=300000 loops=1)
                                                              Buffers: shared hit=4293
                                                        ->  Hash  (cost=16.70..16.70 rows=670 width=36) (actual time=27.518..27.518 rows=5 loops=1)
                                                              Buckets: 1024  Batches: 1  Memory Usage: 9kB
                                                              Buffers: shared hit=1
                                                              ->  Seq Scan on dim_program pr  (cost=0.00..16.70 rows=670 width=36) (actual time=27.475..27.479 rows=5 loops=1)
                                                                    Buffers: shared hit=1
                                                  ->  Hash  (cost=19.95..19.95 rows=1095 width=8) (actual time=0.183..0.184 rows=1095 loops=1)
                                                        Buckets: 2048  Batches: 1  Memory Usage: 59kB
                                                        Buffers: shared hit=9
                                                        ->  Seq Scan on dim_date d_1  (cost=0.00..19.95 rows=1095 width=8) (actual time=0.012..0.070 rows=1095 loops=1)
                                                              Buffers: shared hit=9
              ->  Hash  (cost=46292.63..46292.63 rows=130876 width=12) (actual time=249.881..249.884 rows=153150 loops=1)
                    Buckets: 262144 (originally 131072)  Batches: 2 (originally 1)  Memory Usage: 6145kB
                    Buffers: shared hit=7126, temp read=689 written=1758
                    ->  Subquery Scan on fp  (cost=39690.90..46292.63 rows=130876 width=12) (actual time=158.242..219.530 rows=153150 loops=1)
                          Buffers: shared hit=7126, temp read=689 written=1422
                          ->  HashAggregate  (cost=39690.90..44983.87 rows=130876 width=12) (actual time=158.239..211.192 rows=153150 loops=1)
                                Group Key: p.person_key
                                Planned Partitions: 4  Batches: 5  Memory Usage: 8241kB  Disk Usage: 7320kB
                                Buffers: shared hit=7126, temp read=689 written=1422
                                ->  Hash Join  (cost=33.64..13554.49 rows=407983 width=12) (actual time=0.199..79.383 rows=408350 loops=1)
                                      Hash Cond: (p.payment_date_key = d_2.date_key)
                                      Buffers: shared hit=7126
                                      ->  Seq Scan on fact_payment p  (cost=0.00..12445.75 rows=407983 width=12) (actual time=0.013..40.060 rows=408350 loops=1)
                                            Filter: (payment_type = 'payment'::text)
                                            Rows Removed by Filter: 17950
                                            Buffers: shared hit=7117
                                      ->  Hash  (cost=19.95..19.95 rows=1095 width=8) (actual time=0.170..0.172 rows=1095 loops=1)
                                            Buckets: 2048  Batches: 1  Memory Usage: 59kB
                                            Buffers: shared hit=9
                                            ->  Seq Scan on dim_date d_2  (cost=0.00..19.95 rows=1095 width=8) (actual time=0.004..0.064 rows=1095 loops=1)
                                                  Buffers: shared hit=9
  SubPlan 1
    ->  Bitmap Heap Scan on dim_program p_1  (cost=4.17..11.27 rows=2 width=32) (actual time=0.023..0.023 rows=1 loops=4)
          Recheck Cond: (program_code = fa.program_code)
          Filter: is_current
          Rows Removed by Filter: 0
          Heap Blocks: exact=4
          Buffers: shared hit=8
          ->  Bitmap Index Scan on dim_program_no_overlap  (cost=0.00..4.17 rows=3 width=0) (actual time=0.010..0.010 rows=1 loops=4)
                Index Cond: (program_code = fa.program_code)
                Buffers: shared hit=4
Planning:
  Buffers: shared hit=16
Planning Time: 0.595 ms
JIT:
  Functions: 86
  Options: Inlining false, Optimization false, Expressions true, Deforming true
  Timing: Generation 3.415 ms, Inlining 0.000 ms, Optimization 1.817 ms, Emission 29.405 ms, Total 34.637 ms
Execution Time: 1229.872 ms
```
</details>

### What was tried, measured on Q4 (median of 5 runs)

| Variant | ms | Kept? |
|---|---:|---|
| Original | 1,841 | |
| `DISTINCT ON (person_key)` instead of `row_number()` | 1,254 | **yes**: the planner estimates it from column statistics, and uses hash joins |
| plus 3 covering indexes (applications by person and date; first-touch leads; payments by person and date) | 1,255 (1,156–1,424) | no: index-only scans, but under 7% faster |
| plus `work_mem` 32 MB | 1,293 | no: no gain |
| plus `jit = off` | 1,162 | no: −7%, a server-wide setting |
| plus aggregating date keys before converting them to dates | 1,198 | no: −4%, harder to read |

Q4 aggregates **every** applicant. An index can't skip rows here; it can only save a sort.
The remaining time goes on joining 920,000 first-touch leads and 300,000 applications, and
no index removes that work.

**Q1** had a similar cause. "Paid" was a correlated `EXISTS` run for each of 300,000
applications. Computing the set of paid applications once and joining it brought Q1 from
1.49 s to 0.97 s in the same harness.

### Applied
- `sql/queries/q1_funnel.sql` and `q4_time_to_convert.sql` were rewritten as above.
- Migration `sql/ddl/110_tune_marts.sql` rebuilds `mart_funnel` and `mart_person_journey`
  with the same two rewrites. Both marts were checked against their previous definitions
  with `EXCEPT ALL` in both directions: 0 differing rows.

### The materialised view step

The plan was to tune indexes first, then use a materialised view if still needed. The view
already exists: the dashboard reads `mart_person_journey`, one row per applicant, rebuilt
weekly in 3.4 s. Q4's medians and P90s, recomputed from it for any filter, take **0.26 s**,
against 1.23 s from the facts. The other dashboard views read marts of 28–279 rows and take
5–100 ms.

## Dashboard on the 1M-row database

The production configuration (gunicorn, 2 workers) was pointed at `moringa_perf` and opened
in Chrome (scripted with Playwright), signed in as finance. Each time runs until every chart and
table on the tab has drawn and no loading indicator remains, with a **cold server cache** (the
server restarted before every run). Re-measured on 30 Nov 2026 with the five charts added then:

| Tab | Returning visitor (browser has the JavaScript cached), 5 runs | First visit ever, 3 runs |
|---|---|---|
| Funnel (9 charts and tables) | **1.46–1.52 s** | 2.08–2.36 s |
| Marketing efficiency | 0.31–0.35 s | 0.30–0.32 s |
| Revenue | 0.24–0.30 s | 0.25–0.29 s |

- **The data is not the limit.** Every callback has answered within 1 s of the page starting;
  the slowest single callback takes 0.45 s (marketing trend, time to convert).
- **A first visit ever** also downloads and parses Dash's and Plotly's JavaScript (6.9 MB),
  about 1 s that does not depend on the data; the browser keeps it for later visits.
- **The channel × step heatmap is an HTML table, not a Plotly chart:** as a Plotly heatmap with
  a label per cell it made the funnel tab 1.6–2.4 s; as a table, 1.5 s.
- An earlier measurement (Stage 11, before these charts) reported 1.2–1.6 s for the first load.
  The same script as above gives 2.6–3.1 s on that older code for a first visit ever, and about
  1.3 s for a returning visitor: the older method most likely had the JavaScript cached.

## The choice, in brief

1. No new index: on queries that read every applicant, the three covering indexes saved under 7%, while each would slow every weekly upsert and use space.
2. Instead, Q4 and Q1 were rewritten (`DISTINCT ON`, a set join) so the planner estimates correctly: 23% and 27% faster, with identical results and no write cost.
3. The dashboard reads materialised views (`mart_*`), not the facts, so every view takes under 0.3 s on top of the page load, at any volume.
4. Their cost: storage (300,000 journey rows at this scale) and a refresh of 7.4 s per weekly run.
5. They refresh `CONCURRENTLY`, at the end of each successful run, so readers are never blocked.
6. Staleness: the marts are as fresh as the last successful Monday run, and the header shows when that was.
7. No partitioning yet: at 1M rows the tables fit in memory. Partition `fact_lead` by month at about 10× this volume.

## Trade-offs in detail

- **Why no indexes:** each index slows every weekly upsert and takes space. The three that
  were tried saved under 7% on full-population aggregates, so they weren't added. Indexes pay
  off for selective lookups, such as the existing first-touch and BRIN date indexes.
- **Marts cost storage and a refresh:** `mart_person_journey` holds a row per applicant
  (300,000 at this scale). The five refreshes take 7.4 s per weekly run.
- **Staleness:** the dashboard is as fresh as the last successful run, at most a week old.
  The header shows the refresh time, and a red banner appears if the last run failed.
- **Why CONCURRENTLY:** for `mart_person_journey`, more than half of the 3.4 s goes on
  building the old-versus-new diff (its query alone takes 1.3 s). A plain refresh would be faster, but it locks readers out, so the dashboard would
  stall for a few seconds every Monday. The refresh runs at 05:00, so the cost is acceptable.
- **The next step if volume grows 10×:** refresh `mart_person_journey` for recent intakes
  only, and partition `fact_lead` by created month. Percentiles can't be added up, so the
  mart keeps one row per person rather than pre-computed statistics.

**Docker note:** the default 64 MB `/dev/shm` of a PostgreSQL container is too small for
parallel hash joins at this size. They fail with *could not resize shared memory segment*.
`db-perf` sets `shm_size: 256mb`, and a production database at this volume needs the same.
