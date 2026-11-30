-- 130_source_file_delivery.sql
-- How each file version was delivered (extract.py, "suspiciously small file" check).
-- A full export is compared with the previous FULL version of the same source: a
-- file with far fewer rows is probably truncated and is refused. A delta file
-- (declared with --delta) is expected to be small, so it is not compared, and it is
-- never used as the reference for later files.

ALTER TABLE ops.source_file
    ADD COLUMN is_delta boolean NOT NULL DEFAULT false;

COMMENT ON COLUMN ops.source_file.is_delta IS
    'true = delivered as a delta (only new or changed rows, declared with --delta); '
    'false = a full export, the reference for the next size check.';
