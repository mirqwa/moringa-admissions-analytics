#!/bin/sh
# Database backups, run by the `backup` service (postgres:16 image: pg_dump, psql).
#
#   backup.sh once    one dump now (make backup)
#   backup.sh loop    one dump now, then every BACKUP_INTERVAL_SECONDS (default: daily)
#
# Each run writes:
#   /backups/moringa_dw_<UTC time>.dump   pg_dump custom format (compressed, restorable with pg_restore)
#   /backups/erasure_register.csv         every erasure request ever recorded: person HMAC and request
#                                         reference only, no personal data. Merged, never overwritten:
#                                         a restore of an older database must not shrink it.
# and keeps the newest BACKUP_KEEP dumps (default 14). Dumps contain personal data: keep the volume
# private, and remember that restore.sh re-applies the erasure register to whatever it restores.
#
# Connection: PGHOST, PGPORT, PGUSER, PGPASSWORD, PGDATABASE (the superuser, set by compose).
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
KEEP="${BACKUP_KEEP:-14}"
INTERVAL="${BACKUP_INTERVAL_SECONDS:-86400}"
REGISTER="$BACKUP_DIR/erasure_register.csv"

log() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) backup: $*"; }

export_register() {
    # Merge the database's erasure records into the register file (first record per hash wins).
    new="$BACKUP_DIR/.register.new"
    psql -X -q -v ON_ERROR_STOP=1 -c "\copy (SELECT person_hash, request_ref, requested_at, completed_at
        FROM ops.erasure_suppression ORDER BY requested_at, person_hash) TO '$new' CSV HEADER"
    if [ -f "$REGISTER" ]; then
        awk -F, 'FNR == 1 { if (NR == 1) print; next } !seen[$1]++' "$REGISTER" "$new" > "$REGISTER.tmp"
        mv "$REGISTER.tmp" "$REGISTER"
        rm -f "$new"
    else
        mv "$new" "$REGISTER"
    fi
    log "erasure register: $(($(wc -l < "$REGISTER") - 1)) requests"
}

dump_once() {
    file="$BACKUP_DIR/moringa_dw_$(date -u +%Y%m%dT%H%M%SZ).dump"
    pg_dump -Fc -f "$file.partial" || { rm -f "$file.partial"; return 1; }   # never a half-written dump
    mv "$file.partial" "$file"
    log "wrote $(basename "$file") ($(du -h "$file" | cut -f1))"
    export_register || return 1
    # Keep the newest $KEEP dumps (names sort by time).
    ls -1 "$BACKUP_DIR"/moringa_dw_*.dump | sort -r | tail -n "+$((KEEP + 1))" | while read -r old; do
        rm -f "$old" && log "removed $(basename "$old") (keeping $KEEP)"
    done
}

mkdir -p "$BACKUP_DIR"
case "${1:-once}" in
    once) dump_once ;;
    loop)
        until pg_isready -q; do sleep 2; done
        while true; do
            dump_once || log "FAILED (will retry next interval)"
            sleep "$INTERVAL"
        done ;;
    *) echo "usage: backup.sh once|loop" >&2; exit 2 ;;
esac
