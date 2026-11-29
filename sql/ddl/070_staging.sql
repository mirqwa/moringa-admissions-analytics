-- 070_staging.sql
-- Staging layer: typed, normalised, de-duplicated data for the current run
-- (design sections 3 and 6). Rebuilt from the newest raw batch on every run;
-- the warehouse load (Stage 6) reads only from here.
--
-- Staging still holds contact details (needed to build pii.person_contact),
-- so like raw it is readable only by the pipeline (no grants in 050_roles.sql).
-- Every table keeps _row_num, the source row it came from, for traceability.

CREATE TABLE staging.intakes (
    intake_code  text PRIMARY KEY,
    start_date   date NOT NULL UNIQUE,
    _row_num     integer NOT NULL
);

CREATE TABLE staging.programs (
    program_code  text          NOT NULL,
    program_name  text          NOT NULL,
    fee_kes       numeric(12,2) NOT NULL,
    valid_from    date          NOT NULL,
    valid_to      date          NOT NULL,     -- exclusive; next version's valid_from or 9999-12-31
    _row_num      integer       NOT NULL,
    PRIMARY KEY (program_code, valid_from)
);

CREATE TABLE staging.persons (
    person_hash          text PRIMARY KEY,
    identity_basis       text NOT NULL,
    email                text,
    phone                text,
    full_name            text,
    first_lead_date      date,
    latest_program_code  text
);

CREATE TABLE staging.campaigns (
    campaign_name  text PRIMARY KEY,
    channel        text NOT NULL,
    channel_type   text NOT NULL,
    program_code   text
);

CREATE TABLE staging.leads (
    lead_id                text PRIMARY KEY,
    person_hash            text      NOT NULL,
    program_code           text      NOT NULL,
    campaign_name          text      NOT NULL,
    campaign_month         date,                 -- paid campaigns only; kept for audit
    intake_code            text,                 -- NULL if no intake starts late enough
    created_date           date      NOT NULL,
    updated_at             timestamp NOT NULL,
    is_first_touch         boolean   NOT NULL,
    is_latest              boolean   NOT NULL,
    _row_num               integer   NOT NULL
);

CREATE TABLE staging.applications (
    application_id     text PRIMARY KEY,
    person_hash        text    NOT NULL,
    lead_id            text,
    has_matching_lead  boolean NOT NULL,
    program_code       text    NOT NULL,
    intake_code        text    NOT NULL,
    status             text    NOT NULL,
    applied_date       date,
    decision_date      date,
    _row_num           integer NOT NULL
);

CREATE TABLE staging.payments (
    transaction_id  text PRIMARY KEY,
    application_id  text          NOT NULL,
    payment_type    text          NOT NULL,
    amount_orig     numeric(14,2) NOT NULL,
    currency        char(3)       NOT NULL,
    fx_rate         numeric(12,6) NOT NULL,
    amount_kes      numeric(14,2) NOT NULL,
    payment_date    date          NOT NULL,
    _row_num        integer       NOT NULL
);

CREATE TABLE staging.campaign_spend (
    campaign_name  text          NOT NULL,
    month          date          NOT NULL,
    spend_orig     numeric(14,2) NOT NULL,
    currency       char(3)       NOT NULL,
    fx_rate        numeric(12,6) NOT NULL,
    spend_kes      numeric(14,2) NOT NULL,
    _row_num       integer       NOT NULL,
    PRIMARY KEY (campaign_name, month)
);

-- Reason codes needed by the staging rules.
INSERT INTO ops.reason_code (reason_code, action, description) VALUES
    ('UNKNOWN_INTAKE',     'quarantined', 'Intake code not found in intakes.csv.'),
    ('INCONSISTENT_DATES', 'quarantined', 'Dates contradict each other or the status (e.g. decided but no decision date).'),
    ('DUPLICATE_KEY',      'quarantined', 'Source primary key appears more than once with different content.');
