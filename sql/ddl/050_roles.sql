-- 050_roles.sql
-- Access roles (design sections 11-12). These are NOLOGIN group roles: real
-- login users (or the web app's connection users) are made members of them.
-- The pipeline connects as the database owner, which already owns every table.
--
--   bi_viewer   dashboards without finance data: marts (granted per view in the
--               marts migration), run status, non-financial warehouse tables.
--   bi_finance  everything bi_viewer has, plus payments.
--   pii_admin   may call pii.reidentify() (every call is logged); may read rejects.
--
-- Roles are shared by every database on the server, so create them only if missing.

DO $$
DECLARE
    r text;
BEGIN
    FOREACH r IN ARRAY ARRAY['bi_viewer', 'bi_finance', 'pii_admin'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I NOLOGIN', r);
        END IF;
    END LOOP;
END
$$;

-- Finance users can do everything a viewer can.
GRANT bi_viewer TO bi_finance;

-- Nobody gets anything by default.
REVOKE ALL ON SCHEMA raw, staging, dw, mart, ops, pii FROM PUBLIC;
REVOKE ALL ON FUNCTION pii.reidentify(bigint, text) FROM PUBLIC;

-- Viewer: non-financial warehouse tables and run status.
GRANT USAGE ON SCHEMA dw, mart, ops TO bi_viewer;
GRANT SELECT ON dw.dim_date, dw.dim_person, dw.dim_program, dw.dim_intake, dw.dim_campaign,
                dw.fact_lead, dw.fact_application, dw.fact_campaign_spend
    TO bi_viewer;
GRANT SELECT ON ops.pipeline_run, ops.dq_result, ops.reason_code TO bi_viewer;

-- Finance: payments in addition.
GRANT SELECT ON dw.fact_payment TO bi_finance;

-- PII admin: logged re-identification and the rejects (which hold raw records).
GRANT USAGE ON SCHEMA pii, ops TO pii_admin;
GRANT EXECUTE ON FUNCTION pii.reidentify(bigint, text) TO pii_admin;
GRANT SELECT ON ops.rejects TO pii_admin;
