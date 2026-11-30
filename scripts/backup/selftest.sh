#!/bin/sh
# End-to-end test of backup and restore, on throw-away databases (make backup-selftest; CI).
# The live database is only read (pg_dump); nothing is restored into it.
#
# 1. dump the live database                                       -> before.dump
# 2. restore it into scratch database A and erase one person there  (as after a real request)
# 3. take A's erasure register                                     -> register.csv
# 4. restore the PRE-erasure dump into scratch database B, re-applying that register
# 5. B must have the same data as the live database, minus that one person: the backup works,
#    and a restore of an old backup does not bring an erased person back.
set -eu

WORK=$(mktemp -d)
A="selftest_a_$$" B="selftest_b_$$"
q() { psql -X -q -At -v ON_ERROR_STOP=1 "$@"; }
cleanup() {
    q -d postgres -c "DROP DATABASE IF EXISTS $A WITH (FORCE)" -c "DROP DATABASE IF EXISTS $B WITH (FORCE)"
    rm -rf "$WORK"
}
trap cleanup EXIT
fail() { echo "SELFTEST FAILED: $*" >&2; exit 1; }

pg_dump -Fc -f "$WORK/before.dump"
q -d postgres -c "CREATE DATABASE $A" -c "CREATE DATABASE $B"
pg_restore --single-transaction --exit-on-error -d "$A" "$WORK/before.dump"

person=$(q -d "$A" -c "SELECT person_key || ' ' || person_hash FROM dw.dim_person p
                       WHERE NOT is_erased AND EXISTS (SELECT 1 FROM pii.person_contact c WHERE c.person_key = p.person_key)
                       ORDER BY person_key LIMIT 1")
[ -n "$person" ] || fail "no person to erase (has the pipeline run?)"
key=${person% *} hash=${person#* }
q -d "$A" -c "SELECT pii.erase_person($key, 'SELFTEST-$$')" > /dev/null
q -d "$A" -c "\copy (SELECT person_hash, request_ref, requested_at, completed_at FROM ops.erasure_suppression)
              TO '$WORK/register.csv' CSV HEADER"

sh "$(dirname "$0")/restore.sh" "$WORK/before.dump" "$B" "$WORK/register.csv"

leads_live=$(q -c "SELECT count(*) FROM dw.fact_lead")
leads_b=$(q -d "$B" -c "SELECT count(*) FROM dw.fact_lead")
person_leads=$(q -c "SELECT count(*) FROM dw.fact_lead WHERE person_key = $key")
revenue_live=$(q -c "SELECT sum(amount_kes) FROM dw.fact_payment")
revenue_b=$(q -d "$B" -c "SELECT sum(amount_kes) FROM dw.fact_payment")
still_there=$(q -d "$B" -c "SELECT count(*) FROM dw.dim_person WHERE person_hash = '$hash'")
suppressed=$(q -d "$B" -c "SELECT count(*) FROM ops.erasure_suppression WHERE person_hash = '$hash'")
contact=$(q -d "$B" -c "SELECT count(*) FROM pii.person_contact WHERE person_key = $key")

[ "$still_there" = 0 ] && [ "$contact" = 0 ] || fail "erased person $key came back with the old backup"
[ "$suppressed" = 1 ] || fail "suppression for person $key not restored"
[ "$leads_b" = "$((leads_live - person_leads))" ] || fail "lead rows: live $leads_live, restored $leads_b"
[ "$revenue_b" = "$revenue_live" ] || fail "revenue: live $revenue_live, restored $revenue_b"
echo "SELFTEST OK: backup restored ($leads_b lead rows, revenue $revenue_b KES unchanged);" \
     "person $key, erased after the backup, stayed erased"
