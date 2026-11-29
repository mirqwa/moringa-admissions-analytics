-- 090_source_file_last_seen.sql
-- Which version of a file is "newest" is decided by when it was last DELIVERED,
-- not when its bytes were first loaded.
--
-- Why: extract skips a file whose hash is already in raw (its rows are stored
-- once). If a broken file arrives and the source then re-sends last week's good
-- file, that good version is already known and skipped, so ordering by first
-- load would keep the broken version as current for ever. Every delivery,
-- skipped or not, now stamps last_seen_at, and the transform uses that.
ALTER TABLE ops.source_file
    ADD COLUMN last_seen_at     timestamptz,
    ADD COLUMN last_seen_run_id uuid REFERENCES ops.pipeline_run;
UPDATE ops.source_file SET last_seen_at = loaded_at, last_seen_run_id = run_id;
ALTER TABLE ops.source_file
    ALTER COLUMN last_seen_at SET NOT NULL,
    ALTER COLUMN last_seen_at SET DEFAULT clock_timestamp(),
    ALTER COLUMN last_seen_run_id SET NOT NULL;
COMMENT ON COLUMN ops.source_file.last_seen_at IS
    'When this exact file version was last delivered. The most recently delivered version is current.';
