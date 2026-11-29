-- 031_reason_codes_contact.sql
-- Reason codes for malformed contact details, added while building the
-- cleaning functions (Stage 3). A row is quarantined for these only if the
-- person cannot be identified any other way; otherwise the field is dropped
-- and the row flagged (decided in the staging step).

INSERT INTO ops.reason_code (reason_code, action, description) VALUES
    ('BAD_EMAIL', 'flagged', 'Email present but malformed; ignored for identity resolution.'),
    ('BAD_PHONE', 'flagged', 'Phone present but not a valid Kenyan mobile number; ignored for identity resolution.');
