-- 120_erasure.sql
-- Right to erasure (Kenya Data Protection Act 2019, s.40; docs/governance.md).
--
--   SELECT pii.erase_person(<person_key>, '<request ref>');   -- as pii_admin, then run the pipeline
--
-- One transaction. What happens to each kind of data:
--   DELETED     contact details (pii.person_contact); the person's source rows in raw and
--               staging; quarantined copies in ops.rejects; their lead records (fact_lead).
--   ANONYMISED  applications and payments are KEPT, because Finance must keep payment
--               records (Tax Procedures Act 2015, s.23: five years). They stay attached to
--               a person row whose hash is replaced by a random value and whose details are
--               cleared, so nothing links them to the individual any more.
--   REMEMBERED  the person's HMAC only, in ops.erasure_suppression: the transform drops
--               matching rows on every future run, so the data is never loaded again.
--   EVIDENCE    row counts per table, stored on the erasure record (no personal data), and
--               a final check that nothing matching the person remains.
-- The next pipeline run refreshes the marts, which also invalidates the dashboard cache.

-- Identity normalisation, identical to pipeline/transform/normalise.py, so a raw row in any
-- spelling ('Jane.Doe+web@X.example', '0712 345 678') matches the stored contact.
CREATE FUNCTION pii.normalise_email(raw text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT nullif(regexp_replace(lower(trim(raw)), '\+[^@]*@', '@'), '')
$$;

CREATE FUNCTION pii.normalise_phone(raw text) RETURNS text
LANGUAGE sql IMMUTABLE AS $$
    SELECT CASE WHEN d ~ '^[17]\d{8}$' THEN '+254' || d END
    FROM (SELECT regexp_replace(regexp_replace(raw, '\D', '', 'g'), '^(254|0)', '') AS d) x
$$;

CREATE FUNCTION pii.erase_person(p_person_key bigint, p_request_ref text)
RETURNS jsonb
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $$
DECLARE
    v_hash   text;
    v_email  text;
    v_phone  text;
    v_leads  text[];
    v_apps   text[];
    v_txns   text[];
    v_counts jsonb := '{}'::jsonb;
    v_left   bigint;
    n        bigint;
BEGIN
    IF length(trim(coalesce(p_request_ref, ''))) < 3 THEN
        RAISE EXCEPTION 'a request reference is required';
    END IF;
    SELECT person_hash INTO v_hash FROM dw.dim_person WHERE person_key = p_person_key AND NOT is_erased;
    IF v_hash IS NULL THEN
        RAISE EXCEPTION 'person % not found or already erased', p_person_key;
    END IF;

    -- The lookup itself is an access to personal data: log it like pii.reidentify().
    INSERT INTO ops.pii_access_log (accessed_by, person_key, reason)
    VALUES (session_user, p_person_key, 'erasure request ' || p_request_ref);

    SELECT email, phone INTO v_email, v_phone FROM pii.person_contact WHERE person_key = p_person_key;
    SELECT coalesce(array_agg(lead_id), '{}') INTO v_leads FROM dw.fact_lead WHERE person_key = p_person_key;
    SELECT coalesce(array_agg(application_id), '{}') INTO v_apps
        FROM dw.fact_application WHERE person_key = p_person_key;
    SELECT coalesce(array_agg(transaction_id), '{}') INTO v_txns
        FROM dw.fact_payment WHERE person_key = p_person_key;

    INSERT INTO ops.erasure_suppression (person_hash, request_ref, requested_at)
    VALUES (v_hash, p_request_ref, now());

    -- Raw layer: by source key, and by email or phone in any spelling (rows with no key match).
    DELETE FROM raw.leads r
    WHERE r.lead_id = ANY (v_leads)
       OR pii.normalise_email(r.email) = v_email
       OR pii.normalise_phone(r.phone) = v_phone;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('raw.leads', n);

    DELETE FROM raw.applications r
    WHERE r.application_id = ANY (v_apps) OR r.lead_id = ANY (v_leads)
       OR pii.normalise_email(r.email) = v_email;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('raw.applications', n);

    DELETE FROM raw.payments r
    WHERE r.transaction_id = ANY (v_txns) OR r.application_id = ANY (v_apps)
       OR pii.normalise_email(r.student_email) = v_email;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('raw.payments', n);

    -- Quarantined source rows (e.g. a payment that matched no application) hold raw records.
    DELETE FROM ops.rejects j
    WHERE j.raw_record->>'lead_id' = ANY (v_leads)
       OR j.raw_record->>'application_id' = ANY (v_apps)
       OR j.raw_record->>'transaction_id' = ANY (v_txns)
       OR pii.normalise_email(coalesce(j.raw_record->>'email', j.raw_record->>'student_email')) = v_email
       OR pii.normalise_phone(j.raw_record->>'phone') = v_phone;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('ops.rejects', n);

    -- Staging is rebuilt by every run; remove the person now rather than wait for the next one.
    DELETE FROM staging.leads WHERE person_hash = v_hash;
    DELETE FROM staging.applications WHERE person_hash = v_hash;
    DELETE FROM staging.payments WHERE application_id = ANY (v_apps);
    DELETE FROM staging.persons WHERE person_hash = v_hash;

    DELETE FROM pii.person_contact WHERE person_key = p_person_key;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('pii.person_contact', n);

    -- Lead records serve marketing only: delete them. Applications keep no pointer to them.
    UPDATE dw.fact_application SET lead_id = NULL, has_matching_lead = false, _updated_at = now()
    WHERE person_key = p_person_key AND lead_id IS NOT NULL;
    DELETE FROM dw.fact_lead WHERE person_key = p_person_key;
    GET DIAGNOSTICS n = ROW_COUNT;  v_counts := v_counts || jsonb_build_object('dw.fact_lead', n);

    -- Applications and payments stay (finance records), on an anonymous person.
    UPDATE dw.dim_person
    SET person_hash = md5(random()::text || clock_timestamp()::text) || md5(random()::text || p_person_key),
        first_lead_date = NULL, latest_program_code = NULL, is_erased = true, updated_at = now()
    WHERE person_key = p_person_key;
    v_counts := v_counts || jsonb_build_object(
        'dw.fact_application anonymised', cardinality(v_apps),
        'dw.fact_payment anonymised', cardinality(v_txns));

    -- Proof before commit: nothing that identifies the person is left.
    SELECT (SELECT count(*) FROM raw.leads r WHERE r.lead_id = ANY (v_leads)
                OR pii.normalise_email(r.email) = v_email OR pii.normalise_phone(r.phone) = v_phone)
         + (SELECT count(*) FROM raw.applications r WHERE pii.normalise_email(r.email) = v_email)
         + (SELECT count(*) FROM raw.payments r WHERE pii.normalise_email(r.student_email) = v_email)
         + (SELECT count(*) FROM pii.person_contact WHERE person_key = p_person_key)
         + (SELECT count(*) FROM dw.dim_person WHERE person_hash = v_hash)
         + (SELECT count(*) FROM dw.fact_lead WHERE person_key = p_person_key)
      INTO v_left;
    IF v_left <> 0 THEN
        RAISE EXCEPTION 'erasure incomplete: % matching rows remain', v_left;
    END IF;

    UPDATE ops.erasure_suppression SET completed_at = now(), row_counts = v_counts
    WHERE person_hash = v_hash;
    RETURN v_counts;
END;
$$;
COMMENT ON FUNCTION pii.erase_person(bigint, text) IS
    'Right to erasure: deletes personal data, anonymises finance records, suppresses future loads, '
    'stores row counts as evidence. Run the pipeline afterwards to refresh the marts.';

REVOKE ALL ON FUNCTION pii.erase_person(bigint, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION pii.normalise_email(text), pii.normalise_phone(text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION pii.erase_person(bigint, text) TO pii_admin;
