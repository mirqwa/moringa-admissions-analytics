-- 060_raw.sql
-- Raw layer: each source file loaded exactly as received (design section 3).
--
-- * Every source column is text: no type conversion, no trimming, so a value
--   like 'Ksh 50,500' or '0109 428 614' is stored exactly as in the file.
-- * The source columns of each table ARE the expected file header: the
--   extractor reads them from here and refuses a file whose header differs.
-- * Lineage columns (prefixed _) record which run and which file version
--   each row came from, and its row number (1 = first row after the header).
-- * Append-only: a changed file is added as a new batch; old batches stay for
--   audit and replay. (file_hash, row_num) is the key, so the same file
--   version can never be loaded twice.

CREATE TABLE ops.source_file (
    source_name  text        NOT NULL,     -- 'leads', 'payments', ...
    file_hash    text        NOT NULL CHECK (file_hash ~ '^[0-9a-f]{64}$'),  -- SHA-256 of the file bytes
    file_name    text        NOT NULL,
    row_count    integer     NOT NULL CHECK (row_count >= 0),
    run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (source_name, file_hash)
);
COMMENT ON TABLE ops.source_file IS
    'Grain: one row per distinct version (hash) of a source file loaded into raw. Used to skip unchanged files.';

CREATE TABLE raw.leads (
    lead_id           text,
    email             text,
    phone             text,
    full_name         text,
    program_interest  text,
    campaign          text,
    source            text,
    created_date      text,
    updated_at        text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

CREATE TABLE raw.applications (
    application_id  text,
    lead_id         text,
    email           text,
    program         text,
    intake          text,
    status          text,
    applied_date    text,
    decision_date   text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

CREATE TABLE raw.payments (
    transaction_id  text,
    student_email   text,
    application_id  text,
    amount          text,
    currency        text,
    payment_date    text,
    type            text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

CREATE TABLE raw.campaigns (
    campaign  text,
    channel   text,
    month     text,
    spend     text,
    currency  text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

CREATE TABLE raw.program_fees (
    program         text,
    effective_from  text,
    fee_kes         text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

CREATE TABLE raw.intakes (
    intake      text,
    start_date  text,
    _run_id       uuid        NOT NULL REFERENCES ops.pipeline_run,
    _source_file  text        NOT NULL,
    _file_hash    text        NOT NULL,
    _row_num      integer     NOT NULL CHECK (_row_num > 0),
    _loaded_at    timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (_file_hash, _row_num)
);

COMMENT ON TABLE raw.leads        IS 'Grain: one row per row of leads.csv per file version. Text, as received.';
COMMENT ON TABLE raw.applications IS 'Grain: one row per row of applications.csv per file version. Text, as received.';
COMMENT ON TABLE raw.payments     IS 'Grain: one row per row of payments.csv per file version. Text, as received.';
COMMENT ON TABLE raw.campaigns    IS 'Grain: one row per row of campaigns.csv per file version. Text, as received.';
COMMENT ON TABLE raw.program_fees IS 'Grain: one row per row of program_fees.csv per file version. Text, as received.';
COMMENT ON TABLE raw.intakes      IS 'Grain: one row per row of intakes.csv per file version. Text, as received.';
