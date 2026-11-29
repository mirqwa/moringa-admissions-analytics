-- 030_ops.sql
-- Operational tables: run log, rejects, data-quality results, alerts, and the
-- governance tables (erasure suppression list, PII access log).

------------------------------------------------------------------------------
-- Runs and steps
------------------------------------------------------------------------------
CREATE TABLE ops.pipeline_run (
    run_id       uuid        PRIMARY KEY,
    started_at   timestamptz NOT NULL DEFAULT now(),
    finished_at  timestamptz,
    status       text        NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed')),
    as_of_date   date        NOT NULL,                 -- the run's "today"
    triggered_by text        NOT NULL DEFAULT 'manual', -- manual | schedule | backfill | test
    error        text,
    row_counts   jsonb       NOT NULL DEFAULT '{}'::jsonb,
    CONSTRAINT pipeline_run_finished_when_done CHECK ((status = 'running') = (finished_at IS NULL))
);
COMMENT ON TABLE ops.pipeline_run IS
    'Grain: one row per pipeline run. The dashboard reads the latest row for "last refreshed" and status.';
CREATE INDEX pipeline_run_started_idx ON ops.pipeline_run (started_at DESC);

CREATE TABLE ops.step_log (
    run_id         uuid        NOT NULL REFERENCES ops.pipeline_run ON DELETE CASCADE,
    step           text        NOT NULL,               -- e.g. 'extract.leads', 'load.fact_payment'
    started_at     timestamptz NOT NULL DEFAULT now(),
    finished_at    timestamptz,
    status         text        NOT NULL DEFAULT 'running' CHECK (status IN ('running', 'succeeded', 'failed', 'skipped')),
    rows_in        integer     CHECK (rows_in >= 0),
    rows_out       integer     CHECK (rows_out >= 0),
    rows_rejected  integer     CHECK (rows_rejected >= 0),
    details        jsonb       NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (run_id, step)
);
COMMENT ON TABLE ops.step_log IS 'Grain: one row per step of a pipeline run, with row counts.';

------------------------------------------------------------------------------
-- Rejects (quarantine) and their reason codes
------------------------------------------------------------------------------
CREATE TABLE ops.reason_code (
    reason_code  text PRIMARY KEY,
    action       text NOT NULL CHECK (action IN ('quarantined', 'merged', 'fixed', 'flagged')),
    description  text NOT NULL
);
COMMENT ON TABLE ops.reason_code IS
    'Grain: one row per reason a source row was quarantined, merged, fixed or flagged (design section 6.3).';
-- quarantined = row kept out of the warehouse; merged = duplicate folded into another row;
-- fixed = row loaded with the bad field set to NULL; flagged = row loaded unchanged but noted.
INSERT INTO ops.reason_code (reason_code, action, description) VALUES
    ('DUPLICATE_TXN',     'merged',      'Exact repeat of a transaction_id already loaded; the copy is not counted.'),
    ('CONFLICTING_TXN',   'quarantined', 'Same transaction_id with a different amount, date or type; all copies held back.'),
    ('UNKNOWN_STUDENT',   'quarantined', 'Payment that matches no application, lead or email.'),
    ('DUPLICATE_LEAD',    'flagged',     'Repeat lead record for a person who already has one.'),
    ('FUTURE_DATE',       'fixed',       'Date after the run''s as-of date; the date is set to NULL, the row is kept.'),
    ('NEGATIVE_DURATION', 'flagged',     'Journey step ends before it starts; excluded from duration statistics.'),
    ('UNMAPPED_PROGRAM',  'quarantined', 'Program name not found in config/program_aliases.csv.'),
    ('UNMAPPED_CAMPAIGN', 'quarantined', 'Campaign name could not be parsed or matched.'),
    ('UNMAPPED_CHANNEL',  'quarantined', 'Source/channel not found in config/channel_aliases.csv.'),
    ('INVALID_STATUS',    'quarantined', 'Status outside the accepted values.'),
    ('BAD_DATE',          'quarantined', 'Required date could not be parsed.'),
    ('BAD_AMOUNT',        'quarantined', 'Amount or spend could not be parsed as a number.'),
    ('BAD_CURRENCY',      'quarantined', 'Currency could not be determined or has no exchange rate.'),
    ('MISSING_IDENTITY',  'quarantined', 'No usable email or phone, so the person cannot be identified.'),
    ('MISSING_KEY',       'quarantined', 'Source primary key (lead_id, application_id, transaction_id) is blank.');

-- raw_record holds the original row, which can include contact details, so this
-- table is readable only by the pipeline (owner) and pii_admin (see 050_roles.sql).
CREATE TABLE ops.rejects (
    reject_id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id          uuid        NOT NULL REFERENCES ops.pipeline_run ON DELETE CASCADE,
    source_file     text        NOT NULL,
    source_row_num  integer     NOT NULL CHECK (source_row_num > 0),  -- 1 = first data row after the header
    reason_code     text        NOT NULL REFERENCES ops.reason_code,
    details         jsonb       NOT NULL DEFAULT '{}'::jsonb,
    raw_record      jsonb       NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, source_file, source_row_num, reason_code)
);
COMMENT ON TABLE ops.rejects IS
    'Grain: one row per source row per problem found in a run. Contains raw records: restricted.';
CREATE INDEX rejects_run_reason_idx ON ops.rejects (run_id, reason_code);

------------------------------------------------------------------------------
-- Data-quality results and alerts
------------------------------------------------------------------------------
CREATE TABLE ops.dq_result (
    run_id      uuid        NOT NULL REFERENCES ops.pipeline_run ON DELETE CASCADE,
    check_name  text        NOT NULL,
    severity    text        NOT NULL CHECK (severity IN ('critical', 'warning')),
    passed      boolean     NOT NULL,
    observed    numeric,                                 -- e.g. number of offending rows
    expected    text,                                    -- human-readable expectation
    details     jsonb       NOT NULL DEFAULT '{}'::jsonb,
    checked_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, check_name)
);
COMMENT ON TABLE ops.dq_result IS 'Grain: one row per data-quality check per run.';

CREATE TABLE ops.alert (
    alert_id       bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id         uuid        REFERENCES ops.pipeline_run ON DELETE SET NULL,
    created_at     timestamptz NOT NULL DEFAULT now(),
    severity       text        NOT NULL CHECK (severity IN ('critical', 'warning')),
    title          text        NOT NULL,
    message        text        NOT NULL,
    delivered_via  text        NOT NULL CHECK (delivered_via IN ('slack', 'log_only')),
    delivered      boolean     NOT NULL
);
COMMENT ON TABLE ops.alert IS 'Grain: one row per alert raised (sent to Slack, or logged when no webhook is set).';

------------------------------------------------------------------------------
-- Governance
------------------------------------------------------------------------------
-- Erasure requests are remembered by HMAC only, never by email or phone, so the
-- pipeline can drop the person's rows on every future run without keeping
-- the data it was asked to delete.
CREATE TABLE ops.erasure_suppression (
    person_hash   text        PRIMARY KEY CHECK (person_hash ~ '^[0-9a-f]{64}$'),
    request_ref   text        NOT NULL UNIQUE,     -- ticket / request ID, no personal data
    requested_at  timestamptz NOT NULL,
    completed_at  timestamptz,
    row_counts    jsonb       NOT NULL DEFAULT '{}'::jsonb   -- rows deleted/anonymised per table, as evidence
);
COMMENT ON TABLE ops.erasure_suppression IS 'Grain: one row per completed or pending erasure request.';

CREATE TABLE ops.pii_access_log (
    access_id    bigint      GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    accessed_at  timestamptz NOT NULL DEFAULT now(),
    accessed_by  text        NOT NULL DEFAULT session_user,
    person_key   bigint      NOT NULL,
    reason       text        NOT NULL CHECK (length(trim(reason)) >= 10)   -- a real justification, not ''
);
COMMENT ON TABLE ops.pii_access_log IS 'Grain: one row per re-identification of a person (who, when, why).';
