-- 000_schemas.sql
-- One schema per layer of the data flow (design section 3).
-- The ops schema and ops.schema_migrations are created by the migration
-- runner itself (it needs them to record this file), so ops is not created here.

CREATE SCHEMA IF NOT EXISTS raw;
COMMENT ON SCHEMA raw IS 'Source files loaded exactly as received (text columns + lineage). Append-only.';

CREATE SCHEMA IF NOT EXISTS staging;
COMMENT ON SCHEMA staging IS 'Typed, normalised and de-duplicated data for the current run. Rebuilt each run.';

CREATE SCHEMA IF NOT EXISTS dw;
COMMENT ON SCHEMA dw IS 'Star schema: conformed dimensions and one fact table per business process.';

CREATE SCHEMA IF NOT EXISTS mart;
COMMENT ON SCHEMA mart IS 'Materialised views the dashboard reads. Refreshed after each successful run.';

CREATE SCHEMA IF NOT EXISTS pii;
COMMENT ON SCHEMA pii IS 'Personal contact details. Restricted to the pipeline and pii_admin roles.';

COMMENT ON SCHEMA ops IS 'Pipeline operations: run log, rejects, data-quality results, alerts.';
