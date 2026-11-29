-- 020_facts.sql
-- One fact table per business process (design section 7).
-- Fact primary keys are the source system's natural keys: these are the
-- upsert targets that make loads idempotent. Every fact carries lineage:
-- _run_id = the pipeline run that last inserted or changed the row.

------------------------------------------------------------------------------
-- fact_lead
------------------------------------------------------------------------------
CREATE TABLE dw.fact_lead (
    lead_id           text        PRIMARY KEY,
    person_key        bigint      NOT NULL REFERENCES dw.dim_person,
    program_key       integer     NOT NULL REFERENCES dw.dim_program,   -- program of interest, version valid on created date
    campaign_key      integer     NOT NULL REFERENCES dw.dim_campaign,
    intake_key        integer              REFERENCES dw.dim_intake,    -- NULL if no intake starts late enough yet
    created_date_key  integer     NOT NULL REFERENCES dw.dim_date,
    updated_at        timestamp   NOT NULL,                             -- source system's last update (no time zone in source)
    is_first_touch    boolean     NOT NULL,                             -- earliest lead record of this person: drives attribution
    is_latest         boolean     NOT NULL,                             -- most recently updated record: drives person details
    _run_id           uuid        NOT NULL,
    _updated_at       timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE dw.fact_lead IS
    'Grain: one row per source lead record (a person can have several). Count people with is_first_touch.';

-- Exactly one first-touch and one latest record per person.
CREATE UNIQUE INDEX fact_lead_one_first_touch_per_person ON dw.fact_lead (person_key) WHERE is_first_touch;
CREATE UNIQUE INDEX fact_lead_one_latest_per_person      ON dw.fact_lead (person_key) WHERE is_latest;
CREATE INDEX fact_lead_intake_program_idx ON dw.fact_lead (intake_key, program_key);
CREATE INDEX fact_lead_campaign_idx       ON dw.fact_lead (campaign_key);
CREATE INDEX fact_lead_created_date_idx   ON dw.fact_lead (created_date_key);
CREATE INDEX fact_lead_program_idx        ON dw.fact_lead (program_key);

------------------------------------------------------------------------------
-- fact_application
------------------------------------------------------------------------------
CREATE TABLE dw.fact_application (
    application_id     text        PRIMARY KEY,
    person_key         bigint      NOT NULL REFERENCES dw.dim_person,
    program_key        integer     NOT NULL REFERENCES dw.dim_program,  -- version valid on the intake start date
    intake_key         integer     NOT NULL REFERENCES dw.dim_intake,
    -- lead_id as written in the source. Not a foreign key: 127 applications
    -- reference lead IDs that do not exist in leads.csv (kept, flagged below).
    lead_id            text,
    has_matching_lead  boolean     NOT NULL,
    status             text        NOT NULL CHECK (status IN ('applied', 'admitted', 'enrolled', 'rejected', 'withdrawn')),
    -- Admitted stage of the funnel: offered a place (README_data status meanings).
    is_admitted        boolean     GENERATED ALWAYS AS (status IN ('admitted', 'enrolled', 'withdrawn')) STORED,
    applied_date_key   integer              REFERENCES dw.dim_date,     -- NULL when the source date was invalid (FUTURE_DATE)
    decision_date_key  integer              REFERENCES dw.dim_date,
    _run_id            uuid        NOT NULL,
    _updated_at        timestamptz NOT NULL DEFAULT now(),
    -- Only applications awaiting a decision have no decision date.
    CONSTRAINT fact_application_decision_matches_status
        CHECK ((status = 'applied') = (decision_date_key IS NULL)),
    -- yyyymmdd keys compare in date order.
    CONSTRAINT fact_application_decision_after_applied
        CHECK (decision_date_key >= applied_date_key)
);
COMMENT ON TABLE dw.fact_application IS 'Grain: one row per application.';

CREATE INDEX fact_application_person_idx         ON dw.fact_application (person_key);
CREATE INDEX fact_application_intake_program_idx ON dw.fact_application (intake_key, program_key);
CREATE INDEX fact_application_program_idx        ON dw.fact_application (program_key);
CREATE INDEX fact_application_applied_date_idx   ON dw.fact_application (applied_date_key);
CREATE INDEX fact_application_decision_date_idx  ON dw.fact_application (decision_date_key);

------------------------------------------------------------------------------
-- fact_payment
------------------------------------------------------------------------------
CREATE TABLE dw.fact_payment (
    transaction_id    text          PRIMARY KEY,
    -- Every loaded payment belongs to a real application; payments that cannot
    -- be matched are quarantined (UNKNOWN_STUDENT) before they get here.
    application_id    text          NOT NULL REFERENCES dw.fact_application,
    person_key        bigint        NOT NULL REFERENCES dw.dim_person,
    program_key       integer       NOT NULL REFERENCES dw.dim_program,
    intake_key        integer       NOT NULL REFERENCES dw.dim_intake,
    payment_date_key  integer       NOT NULL REFERENCES dw.dim_date,
    payment_type      text          NOT NULL CHECK (payment_type IN ('payment', 'refund')),
    amount_orig       numeric(14,2) NOT NULL CHECK (amount_orig <> 0),
    currency          char(3)       NOT NULL CHECK (currency IN ('KES', 'USD')),
    fx_rate           numeric(12,6) NOT NULL CHECK (fx_rate > 0),       -- KES per 1 unit of currency
    amount_kes        numeric(14,2) NOT NULL,
    _run_id           uuid          NOT NULL,
    _updated_at       timestamptz   NOT NULL DEFAULT now(),
    -- Refunds are stored negative, payments positive (README_data).
    CONSTRAINT fact_payment_sign_matches_type CHECK ((payment_type = 'refund') = (amount_orig < 0)),
    CONSTRAINT fact_payment_kes_conversion    CHECK (amount_kes = round(amount_orig * fx_rate, 2))
);
COMMENT ON TABLE dw.fact_payment IS
    'Grain: one row per unique transaction. Refunds are negative; collected revenue = SUM(amount_kes).';

CREATE INDEX fact_payment_application_idx    ON dw.fact_payment (application_id);
CREATE INDEX fact_payment_person_idx         ON dw.fact_payment (person_key);
CREATE INDEX fact_payment_intake_program_idx ON dw.fact_payment (intake_key, program_key);
CREATE INDEX fact_payment_program_idx        ON dw.fact_payment (program_key);
-- Payments arrive in date order, so a tiny BRIN index serves date-range scans.
CREATE INDEX fact_payment_date_brin          ON dw.fact_payment USING brin (payment_date_key);

------------------------------------------------------------------------------
-- fact_campaign_spend
------------------------------------------------------------------------------
CREATE TABLE dw.fact_campaign_spend (
    campaign_key  integer       NOT NULL REFERENCES dw.dim_campaign,
    month_key     integer       NOT NULL REFERENCES dw.dim_date
                  CHECK (month_key % 100 = 1),                       -- always the 1st of the month
    spend_orig    numeric(14,2) NOT NULL CHECK (spend_orig >= 0),
    currency      char(3)       NOT NULL CHECK (currency IN ('KES', 'USD')),
    fx_rate       numeric(12,6) NOT NULL CHECK (fx_rate > 0),
    spend_kes     numeric(14,2) NOT NULL,
    _run_id       uuid          NOT NULL,
    _updated_at   timestamptz   NOT NULL DEFAULT now(),
    PRIMARY KEY (campaign_key, month_key),
    CONSTRAINT fact_campaign_spend_kes_conversion CHECK (spend_kes = round(spend_orig * fx_rate, 2))
);
COMMENT ON TABLE dw.fact_campaign_spend IS
    'Grain: one row per campaign per month. Missing months are left missing, not zero (assumption C-1).';

CREATE INDEX fact_campaign_spend_month_idx ON dw.fact_campaign_spend (month_key);
