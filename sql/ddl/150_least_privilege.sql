-- 150_least_privilege.sql
-- Least privilege for the services (security review, 30 Nov 2026).
--
-- Before: the pipeline and the dashboard both connected as the database's superuser.
-- After:
--   bi_owner   NOLOGIN; owns every table, view, materialised view and function the product
--              uses (the schemas stay the superuser's). Not a superuser: it cannot create
--              roles, read other databases or change server settings.
--   bi_etl     the pipeline's LOGIN: a member of bi_owner, so it can load, refresh marts and
--              run the erasure function, and nothing more.
--   bi_web     the dashboard's LOGIN: NOINHERIT and a member of bi_viewer and bi_finance only.
--              It has no privileges of its own; the app switches to bi_viewer or bi_finance
--              for each query (SET LOCAL ROLE), so a compromised app reads what a viewer can.
-- The two LOGIN roles are created by `moringa-migrate` from WEB_DB_PASSWORD and
-- PIPELINE_DB_PASSWORD (passwords never live in a migration file). Migrations still run as
-- the superuser; afterwards migrate calls ops.claim_ownership(), so objects added by later
-- migrations are handed to bi_owner too.

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'bi_owner') THEN
        CREATE ROLE bi_owner NOLOGIN;
    END IF;
END
$$;

-- The schemas themselves stay the superuser's: a schema's owner may drop anything inside it,
-- including the migration log. bi_owner only uses them.
GRANT USAGE ON SCHEMA raw, staging, dw, mart, ops, pii TO bi_owner;

-- Hand every object in the product's schemas to bi_owner. Idempotent; skips what bi_owner
-- already owns, sequences that belong to a column (they follow their table), and the
-- migration log (which stays the superuser's: the pipeline must not rewrite history).
CREATE FUNCTION ops.claim_ownership() RETURNS integer
LANGUAGE plpgsql
AS $$
DECLARE
    obj record;
    n   integer := 0;
BEGIN
    FOR obj IN
        SELECT c.oid::regclass AS name, c.relkind
        FROM pg_class c
        JOIN pg_namespace s ON s.oid = c.relnamespace
        WHERE s.nspname IN ('raw', 'staging', 'dw', 'mart', 'ops', 'pii')
          AND c.relkind IN ('r', 'p', 'v', 'm', 'S')
          AND c.relowner <> 'bi_owner'::regrole
          AND c.oid <> 'ops.schema_migrations'::regclass
          AND NOT EXISTS (                       -- identity / serial sequences follow their table
              SELECT 1 FROM pg_depend d
              WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid AND d.deptype IN ('a', 'i'))
    LOOP
        EXECUTE format('ALTER %s %s OWNER TO bi_owner',
                       CASE obj.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                                        WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END,
                       obj.name);
        n := n + 1;
    END LOOP;

    FOR obj IN
        SELECT p.oid::regprocedure AS name
        FROM pg_proc p
        JOIN pg_namespace s ON s.oid = p.pronamespace
        WHERE s.nspname IN ('raw', 'staging', 'dw', 'mart', 'ops', 'pii')
          AND p.proowner <> 'bi_owner'::regrole
          AND p.oid <> 'ops.claim_ownership()'::regprocedure
    LOOP
        EXECUTE format('ALTER FUNCTION %s OWNER TO bi_owner', obj.name);
        n := n + 1;
    END LOOP;
    RETURN n;
END;
$$;
COMMENT ON FUNCTION ops.claim_ownership() IS
    'Hands every product object to bi_owner (run by moringa-migrate after each migration run).';
REVOKE ALL ON FUNCTION ops.claim_ownership() FROM PUBLIC;

SELECT ops.claim_ownership();
