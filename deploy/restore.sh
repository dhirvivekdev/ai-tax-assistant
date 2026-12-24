#!/usr/bin/env bash
#
# deploy/restore.sh: prove a backup works, or put one back.
#
#   deploy/restore.sh check <dump>              restore DRILL: safe, any time
#   deploy/restore.sh production <dump> [--yes] replace the live database
#
# check       Restores the dump into a scratch database next to the live one, compares
#             the row counts, then deletes the scratch database. The live data and the
#             running site are never touched. A backup is only trusted once this passed.
#
# production  For a real disaster. Takes a fresh backup of the current database first
#             (so even this can be undone), stops the app, replaces the database with the
#             dump, runs migrations (the dump may be from an older version), starts the
#             app and checks it answers. Everything written since the dump is LOST.
#             Asks you to type RESTORE unless --yes is given.

set -euo pipefail
umask 077

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
DB_USER="${POSTGRES_USER:-tax}"
DB_NAME="${POSTGRES_DB:-tax}"
SCRATCH="${DB_NAME}_restore_check"
TABLES=(alembic_version users login_sessions chat_sessions calculations)

usage() {
    echo "usage: restore.sh check <dump>  |  restore.sh production <dump> [--yes]" >&2
    exit 2
}

psql_in() {      # psql_in <database> <sql>: one value, no decoration
    docker compose exec -T db psql -U "$DB_USER" -d "$1" -Atc "$2"
}

count_rows() {   # count_rows <database> <table>: the count, or "missing"
    psql_in "$1" "select count(*) from $2" 2>/dev/null || echo "missing"
}

check() {
    local dump="$1"
    echo "== restore drill: $dump"
    # The scratch database is always removed, whether the drill passes or fails.
    trap 'docker compose exec -T db dropdb -U "$DB_USER" --if-exists "$SCRATCH" >/dev/null 2>&1 || true' EXIT
    docker compose exec -T db dropdb -U "$DB_USER" --if-exists "$SCRATCH"
    docker compose exec -T db createdb -U "$DB_USER" "$SCRATCH"
    # --exit-on-error: stop at the first problem instead of restoring half a database.
    docker compose exec -T db pg_restore -U "$DB_USER" -d "$SCRATCH" --no-owner --exit-on-error < "$dump"

    printf '%-18s %10s %10s\n' "table" "backup" "live now"
    local table restored failed=0
    for table in "${TABLES[@]}"; do
        restored="$(count_rows "$SCRATCH" "$table")"
        printf '%-18s %10s %10s\n' "$table" "$restored" "$(count_rows "$DB_NAME" "$table")"
        [ "$restored" = "missing" ] && failed=1
    done
    echo "schema version in backup: $(psql_in "$SCRATCH" 'select version_num from alembic_version')"
    echo "schema version live:      $(psql_in "$DB_NAME" 'select version_num from alembic_version')"
    echo "newest calculation in backup: $(psql_in "$SCRATCH" "select coalesce(max(created_at)::text, 'none') from calculations")"
    # Live counts may be higher than the backup's: people kept using the site after it
    # was taken. A missing table is the failure that matters.
    if (( failed )); then
        echo "== DRILL FAILED: a table is missing from the restored copy" >&2
        exit 1
    fi
    echo "== drill passed"
}

production() {
    local dump="$1" confirmed="${2:-}"
    if [ "$confirmed" != "--yes" ]; then
        if [ ! -t 0 ]; then
            echo "restore: refusing to replace the live database without a person at the keyboard; add --yes" >&2
            exit 2
        fi
        echo "This REPLACES the live database with $dump."
        echo "Everything written since that backup will be lost. A backup of the current state is taken first."
        read -r -p "Type RESTORE to continue: " answer
        [ "$answer" = "RESTORE" ] || { echo "restore: cancelled"; exit 1; }
    fi

    echo "-- backing up the current database first"
    bash "$APP_DIR/deploy/backup.sh" pre-restore

    trap 'echo "== RESTORE FAILED. The app may be stopped. Put the pre-restore backup back with: deploy/restore.sh production ~/backups/<newest pre-restore file>" >&2' ERR
    echo "-- stopping the app"
    docker compose stop app
    echo "-- replacing the database"
    # --force closes any connection still open (a DB viewer, a stuck query).
    docker compose exec -T db dropdb -U "$DB_USER" --force "$DB_NAME"
    docker compose exec -T db createdb -U "$DB_USER" "$DB_NAME"
    docker compose exec -T db pg_restore -U "$DB_USER" -d "$DB_NAME" --no-owner --exit-on-error < "$dump"
    echo "-- migrating (if the backup is older than the code) and starting the app"
    docker compose up -d --wait --wait-timeout 180
    trap - ERR
    docker compose ps
    echo "== restored $dump"
}

main() {
    [ $# -ge 2 ] || usage
    local mode="$1" dump="$2"
    [ -f "$dump" ] || { echo "restore: no such file: $dump" >&2; exit 2; }
    cd "$APP_DIR"
    case "$mode" in
        check)      check "$dump" ;;
        production) production "$dump" "${3:-}" ;;
        *)          usage ;;
    esac
}

main "$@"
