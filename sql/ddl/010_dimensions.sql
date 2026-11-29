-- 010_dimensions.sql
-- Conformed dimensions shared by every fact table (design section 7).
-- Surrogate keys are integers; each dimension also has a unique business key
-- so the pipeline can look rows up idempotently.

-- btree_gist lets an EXCLUDE constraint combine "=" on text with "&&" on ranges
-- (used to stop overlapping program versions). Trusted extension since PG 13.
CREATE EXTENSION IF NOT EXISTS btree_gist;

------------------------------------------------------------------------------
-- dim_date
------------------------------------------------------------------------------
CREATE TABLE dw.dim_date (
    date_key      integer  PRIMARY KEY,               -- yyyymmdd, e.g. 20260511
    full_date     date     NOT NULL UNIQUE,
    year          smallint NOT NULL,
    quarter       smallint NOT NULL CHECK (quarter BETWEEN 1 AND 4),
    month         smallint NOT NULL CHECK (month BETWEEN 1 AND 12),
    month_name    text     NOT NULL,                  -- 'Jan' .. 'Dec'
    month_start   date     NOT NULL,                  -- first day of the month (for monthly grouping)
    iso_year      smallint NOT NULL,
    iso_week      smallint NOT NULL CHECK (iso_week BETWEEN 1 AND 53),
    day_of_week   smallint NOT NULL CHECK (day_of_week BETWEEN 1 AND 7),  -- ISO: 1 = Monday
    is_weekend    boolean  NOT NULL,
    CONSTRAINT dim_date_key_matches_date CHECK (date_key = to_char(full_date, 'YYYYMMDD')::integer)
);
COMMENT ON TABLE dw.dim_date IS 'Grain: one row per calendar day. Key is yyyymmdd so keys sort in date order.';

-- Covers the source data (Dec 2025 - Nov 2026), the 2027-01 intake and headroom.
-- Extend with a new migration if later data needs more days.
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
FROM generate_series(date '2025-01-01', date '2027-12-31', interval '1 day') AS g(ts)
CROSS JOIN LATERAL (SELECT g.ts::date AS d) AS x;

------------------------------------------------------------------------------
-- dim_person
------------------------------------------------------------------------------
-- Holds NO names, emails or phones: those live only in pii.person_contact.
CREATE TABLE dw.dim_person (
    person_key           bigint  GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    person_hash          text    NOT NULL UNIQUE
                         CHECK (person_hash ~ '^[0-9a-f]{64}$'),   -- HMAC-SHA256 (hex) of the identity key
    identity_basis       text    NOT NULL CHECK (identity_basis IN ('email', 'phone')),
    first_lead_date      date,                                     -- NULL for people who applied without a lead
    latest_program_code  text,                                     -- program interest on the most recent lead record
    is_erased            boolean NOT NULL DEFAULT false,           -- set by the erasure process
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);
COMMENT ON TABLE dw.dim_person IS
    'Grain: one row per resolved person (email first, phone fallback). Pseudonymous: no contact details.';

------------------------------------------------------------------------------
-- dim_program  (Type 2 slowly changing dimension)
------------------------------------------------------------------------------
-- One row per version of a program. program_code is the lineage that stays the
-- same across renames (Software Engineering -> Full-Stack Software Engineering
-- are both 'SE'). Validity is half-open: valid_from <= day < valid_to.
CREATE TABLE dw.dim_program (
    program_key   integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    program_code  text          NOT NULL CHECK (program_code ~ '^[A-Z]{2,4}$'),
    program_name  text          NOT NULL,
    fee_kes       numeric(12,2) NOT NULL CHECK (fee_kes > 0),
    valid_from    date          NOT NULL,
    valid_to      date          NOT NULL DEFAULT date '9999-12-31',
    is_current    boolean       GENERATED ALWAYS AS (valid_to = date '9999-12-31') STORED,
    CONSTRAINT dim_program_valid_range CHECK (valid_to > valid_from),
    CONSTRAINT dim_program_version_uq UNIQUE (program_code, valid_from),
    -- Two versions of the same program may never be valid on the same day.
    CONSTRAINT dim_program_no_overlap EXCLUDE USING gist (
        program_code WITH =,
        daterange(valid_from, valid_to, '[)') WITH &&
    )
);
COMMENT ON TABLE dw.dim_program IS
    'Grain: one row per program version (SCD Type 2). program_code = lineage; valid_from inclusive, valid_to exclusive.';

------------------------------------------------------------------------------
-- dim_intake
------------------------------------------------------------------------------
CREATE TABLE dw.dim_intake (
    intake_key        integer GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    intake_code       text NOT NULL UNIQUE CHECK (intake_code ~ '^\d{4}-(0[1-9]|1[0-2])$'),  -- '2026-05'
    start_date        date NOT NULL UNIQUE,
    -- README_data: a lead belongs to the first intake starting at least 14 days
    -- after the lead was created, i.e. created_date <= lead_cutoff_date.
    lead_cutoff_date  date GENERATED ALWAYS AS (start_date - 14) STORED
);
COMMENT ON TABLE dw.dim_intake IS 'Grain: one row per intake (cohort start).';

------------------------------------------------------------------------------
-- dim_campaign
------------------------------------------------------------------------------
CREATE TABLE dw.dim_campaign (
    campaign_key   integer GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
    campaign_name  text NOT NULL UNIQUE,       -- canonical name, e.g. 'Facebook - Data Science'
    channel        text NOT NULL CHECK (channel IN (
                       'Facebook', 'Instagram', 'Google', 'LinkedIn', 'TikTok',   -- paid
                       'WhatsApp', 'Referral', 'Events', 'Organic',               -- unpaid
                       'Unknown')),
    channel_type   text NOT NULL CHECK (channel_type IN ('paid', 'unpaid', 'unknown')),
    program_code   text CHECK (program_code ~ '^[A-Z]{2,4}$')  -- NULL for brand and offline campaigns
);
COMMENT ON TABLE dw.dim_campaign IS
    'Grain: one row per campaign, including offline campaigns, "No campaign - <channel>" and Unknown members.';

-- Fixed member for applications that have no lead (channel cannot be known).
-- Negative key so it can never clash with generated keys.
INSERT INTO dw.dim_campaign (campaign_key, campaign_name, channel, channel_type, program_code)
VALUES (-1, 'Unknown', 'Unknown', 'unknown', NULL);
