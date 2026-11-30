-- 140_data_guards.sql
-- Guards against problems not in today's files (review of 28 Nov 2026).

------------------------------------------------------------------------------
-- The calendar grows by itself.
------------------------------------------------------------------------------
-- dim_date was seeded for 2025-2027 (010). The first lead or payment dated 2028
-- would otherwise stop every load (its date key would not resolve). The load calls
-- this for the date range it is about to write; existing days are left alone.
CREATE FUNCTION dw.extend_calendar(p_from date, p_to date)
RETURNS integer
LANGUAGE sql
AS $$
    WITH added AS (
        INSERT INTO dw.dim_date
        SELECT to_char(d, 'YYYYMMDD')::integer,
               d,
               extract(year FROM d),
               extract(quarter FROM d),
               extract(month FROM d),
               to_char(d, 'Mon'),
               date_trunc('month', d)::date,
               extract(isoyear FROM d),
               extract(week FROM d),
               extract(isodow FROM d),
               extract(isodow FROM d) IN (6, 7)
        FROM generate_series(p_from, p_to, interval '1 day') AS g(ts)
        CROSS JOIN LATERAL (SELECT g.ts::date AS d) AS x
        ON CONFLICT (date_key) DO NOTHING
        RETURNING 1
    )
    SELECT count(*)::integer FROM added
$$;
COMMENT ON FUNCTION dw.extend_calendar(date, date) IS
    'Adds any missing days between the two dates to dim_date (same columns as 010); returns how many.';
-- Only the pipeline (the owner) extends the calendar.
REVOKE ALL ON FUNCTION dw.extend_calendar(date, date) FROM PUBLIC;

------------------------------------------------------------------------------
-- Status changes are remembered for one load.
------------------------------------------------------------------------------
-- The data-quality checks run after the upsert, when the old status is already
-- overwritten. The load keeps it here when (and only when) an update changes the
-- status, so a step backwards (enrolled -> applied) can be detected and audited.
ALTER TABLE dw.fact_application
    ADD COLUMN previous_status text
        CHECK (previous_status IN ('applied', 'admitted', 'enrolled', 'rejected', 'withdrawn'));
COMMENT ON COLUMN dw.fact_application.previous_status IS
    'Status before the row''s last update, if that update changed the status; NULL otherwise (set by the load).';
