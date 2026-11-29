-- 040_pii.sql
-- The only place names, emails and phone numbers are stored (design section 12).
-- Analysts never read this schema; re-identification goes through
-- pii.reidentify(), which records who looked up whom and why.

CREATE TABLE pii.person_contact (
    person_key  bigint      PRIMARY KEY REFERENCES dw.dim_person ON DELETE CASCADE,
    email       text,                       -- normalised (lower-case, +tag removed)
    phone       text CHECK (phone ~ '^\+254\d{9}$'),
    full_name   text,
    updated_at  timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT person_contact_has_identifier CHECK (email IS NOT NULL OR phone IS NOT NULL)
);
COMMENT ON TABLE pii.person_contact IS
    'Grain: one row per person. Personal data: restricted to the pipeline and pii.reidentify().';

-- Re-identify one person. SECURITY DEFINER runs with the owner's rights, so the
-- caller needs only EXECUTE on this function (granted to pii_admin), not SELECT
-- on the table. Every call is logged before any data is returned.
CREATE FUNCTION pii.reidentify(p_person_key bigint, p_reason text)
RETURNS TABLE (person_key bigint, email text, phone text, full_name text)
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, pg_temp     -- standard hardening for SECURITY DEFINER functions
AS $$
BEGIN
    INSERT INTO ops.pii_access_log (accessed_by, person_key, reason)
    VALUES (session_user, p_person_key, p_reason);

    RETURN QUERY
    SELECT c.person_key, c.email, c.phone, c.full_name
    FROM pii.person_contact AS c
    WHERE c.person_key = p_person_key;
END;
$$;
COMMENT ON FUNCTION pii.reidentify(bigint, text) IS
    'Returns one person''s contact details and logs the access (who, when, why) in ops.pii_access_log.';
