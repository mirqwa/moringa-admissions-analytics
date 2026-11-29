-- 080_load_support.sql
-- Changes needed by the warehouse load (Stage 6).

-- 1. Incremental loads: the transform now reads the *current state* of each
--    source, which can combine rows from several file versions. Two versions
--    of leads.csv can both have a row 5, so a reject is identified by the file
--    version (hash) as well as the file name and row number.
ALTER TABLE ops.rejects ADD COLUMN file_hash text CHECK (file_hash ~ '^[0-9a-f]{64}$');
ALTER TABLE ops.rejects DROP CONSTRAINT rejects_run_id_source_file_source_row_num_reason_code_key;
ALTER TABLE ops.rejects
    ADD CONSTRAINT rejects_one_per_row_and_reason UNIQUE (run_id, source_file, file_hash, source_row_num, reason_code);
COMMENT ON COLUMN ops.rejects.file_hash IS 'SHA-256 of the file version the row came from (see ops.source_file).';

-- 2. SCD2 merge: when a new program version arrives, the load shortens the old
--    version and inserts the new one. Checked after every statement, the
--    no-overlap rule can fail between those two steps, so it becomes
--    DEFERRABLE. It stays IMMEDIATE by default (any other writer is checked at
--    once); only the load defers it to commit time with SET CONSTRAINTS.
ALTER TABLE dw.dim_program DROP CONSTRAINT dim_program_no_overlap;
ALTER TABLE dw.dim_program
    ADD CONSTRAINT dim_program_no_overlap EXCLUDE USING gist (
        program_code WITH =,
        daterange(valid_from, valid_to, '[)') WITH &&
    ) DEFERRABLE INITIALLY IMMEDIATE;
