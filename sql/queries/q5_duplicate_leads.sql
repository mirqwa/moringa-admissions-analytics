-- Q5. Find leads that are duplicates by normalised email, and keep the most
--     recently updated record, using a window function.
--
-- In this model the normalised email never leaves pii.person_contact. Each person
-- is identified by person_hash = HMAC(normalised email), or of the phone for the
-- few records with no email (design section 6.2), so "same normalised email" is
-- "same person_key". The query needs no personal data and can run as bi_viewer.
--
-- Keep rule: latest updated_at; ties: latest created date, then highest lead_id.
-- This is the same rule the pipeline uses for fact_lead.is_latest, so the two can
-- be checked against each other.

WITH ranked AS (
    SELECT l.lead_id,
           l.person_key,
           l.updated_at,
           d.full_date AS created_date,
           count(*)     OVER (PARTITION BY l.person_key)                       AS records,
           row_number() OVER (PARTITION BY l.person_key
                              ORDER BY l.updated_at DESC, d.full_date DESC, l.lead_id DESC) AS rn
    FROM dw.fact_lead l
    JOIN dw.dim_date d ON d.date_key = l.created_date_key
)
SELECT person_key,
       records,
       max(lead_id)    FILTER (WHERE rn = 1)                         AS kept_lead_id,
       max(updated_at) FILTER (WHERE rn = 1)                         AS kept_updated_at,
       array_agg(lead_id ORDER BY rn) FILTER (WHERE rn > 1)          AS dropped_lead_ids
FROM ranked
WHERE records > 1                      -- only people with duplicate lead records
GROUP BY person_key, records
ORDER BY records DESC, person_key;
