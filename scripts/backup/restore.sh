#!/bin/sh
# Restore a backup, then re-apply the erasure register (run in the `backup` service).
#
#   restore.sh <dump file> [target database] [register file]
#   make restore FILE=moringa_dw_20261130T050000Z.dump          (the live database: needs CONFIRM=yes)
#
# 1. pg_restore --clean --if-exists --single-transaction: the target ends up exactly as in the
#    dump, or unchanged if anything fails. Owners and grants (bi_owner, bi_viewer, ...) are kept.
# 2. The erasure register (default /backups/erasure_register.csv) is re-applied: anyone erased
#    after the dump was taken is erased again with pii.erase_person(), and a suppression is
#    recorded for every registered person, so a restore can never bring an erased person back.
# Then run the pipeline (or the marts refresh) as usual.
set -eu

FILE="${1:?usage: restore.sh <dump file> [target database] [register file]}"
TARGET="${2:-$PGDATABASE}"
REGISTER="${3:-${BACKUP_DIR:-/backups}/erasure_register.csv}"
case "$FILE" in /*) ;; *) FILE="${BACKUP_DIR:-/backups}/$FILE" ;; esac

if [ "$TARGET" = "$PGDATABASE" ] && [ "${CONFIRM:-}" != "yes" ]; then
    echo "restore.sh: this replaces the live database '$TARGET'. Re-run with CONFIRM=yes." >&2
    exit 2
fi
[ -f "$FILE" ] || { echo "restore.sh: no such dump: $FILE" >&2; exit 2; }

echo "restoring $(basename "$FILE") into $TARGET"
pg_restore --clean --if-exists --single-transaction --exit-on-error -d "$TARGET" "$FILE"

if [ ! -f "$REGISTER" ]; then
    echo "no erasure register at $REGISTER: nothing to re-apply"
    exit 0
fi
psql -X -q -v ON_ERROR_STOP=1 -d "$TARGET" <<SQL
CREATE TEMP TABLE register (person_hash text, request_ref text, requested_at timestamptz, completed_at timestamptz);
\copy register FROM '$REGISTER' CSV HEADER
DO \$\$
DECLARE
    r       record;
    pk      bigint;
    erased  integer := 0;
    added   integer := 0;
BEGIN
    FOR r IN SELECT * FROM register ORDER BY requested_at LOOP
        SELECT person_key INTO pk FROM dw.dim_person WHERE person_hash = r.person_hash AND NOT is_erased;
        IF pk IS NOT NULL THEN       -- erased after this dump was taken: erase again
            PERFORM pii.erase_person(pk, r.request_ref || ' (re-applied after restore)');
            erased := erased + 1;
        ELSIF NOT EXISTS (SELECT 1 FROM ops.erasure_suppression s WHERE s.person_hash = r.person_hash) THEN
            INSERT INTO ops.erasure_suppression (person_hash, request_ref, requested_at, completed_at, row_counts)
            VALUES (r.person_hash, r.request_ref, r.requested_at, now(), '{"re-applied after restore": true}');
            added := added + 1;
        END IF;
    END LOOP;
    RAISE NOTICE 'erasure register re-applied: % erased again, % suppressions restored', erased, added;
END
\$\$;
SQL
echo "restore complete: run the pipeline to refresh the marts"
