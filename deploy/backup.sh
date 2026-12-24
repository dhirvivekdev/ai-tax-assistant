#!/usr/bin/env bash
#
# deploy/backup.sh: save a copy of the database to a file.
#
#   deploy/backup.sh [label]     label: nightly (cron), pre-deploy (deploy.sh), manual (default)
#
# What it does:
#   1. dumps the database with pg_dump into a .partial file
#   2. checks the dump can be read back (pg_restore --list)
#   3. renames it to tax-<date>-<time>-<label>.dump: a file without .partial is always complete
#   4. deletes dumps older than BACKUP_KEEP_DAYS (14)
#   5. records the time of the last success in last-success, for monitoring
#
# The dump is pg_dump's "custom" format: compressed, and pg_restore can restore all of it
# or single tables from it. It holds the data and the schema, not the database password
# or users (those come from .env when a server is set up), so a dump restores onto any
# server.
#
# LIMIT: the dumps stay on this server's disk. They protect against a bad migration, a
# bad release or a mistaken delete, not against losing the server itself. See RUNBOOK.md.

set -euo pipefail
umask 077              # the dumps hold personal data: readable by the deploy user only

APP_DIR="$(cd "$(dirname "$0")/.." && pwd)"
BACKUP_DIR="${BACKUP_DIR:-$HOME/backups}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
MIN_FREE_MB="${BACKUP_MIN_FREE_MB:-1024}"
DB_USER="${POSTGRES_USER:-tax}"
DB_NAME="${POSTGRES_DB:-tax}"

main() {
    local label="${1:-manual}"
    if [[ ! "$label" =~ ^[a-z][a-z-]*$ ]]; then
        echo "backup: the label may only contain lowercase letters and dashes" >&2
        exit 2
    fi

    mkdir -p "$BACKUP_DIR"
    chmod 700 "$BACKUP_DIR"
    cd "$APP_DIR"          # docker compose reads .env (COMPOSE_FILE) from here

    # A dump that fills the disk would take the database down with it.
    local free_mb
    free_mb="$(df -Pm "$BACKUP_DIR" | awk 'NR == 2 { print $4 }')"
    if (( free_mb < MIN_FREE_MB )); then
        echo "backup: only ${free_mb} MB free on the disk, need ${MIN_FREE_MB} MB; not backing up" >&2
        exit 1
    fi

    local file
    file="$BACKUP_DIR/tax-$(date +%Y%m%d-%H%M%S)-$label.dump"
    partial="$file.partial"
    # If anything below fails, remove the half-written file so it is never mistaken
    # for a backup. (A global, because the trap runs after main's locals are gone.)
    trap 'rm -f "$partial"' EXIT

    docker compose exec -T db pg_dump -U "$DB_USER" -d "$DB_NAME" --format=custom --compress=6 > "$partial"
    if [ ! -s "$partial" ]; then
        echo "backup: pg_dump wrote nothing" >&2
        exit 1
    fi
    # A dump nobody can read is not a backup. --list reads the whole table of contents.
    docker compose exec -T db pg_restore --list < "$partial" > /dev/null

    mv "$partial" "$file"
    trap - EXIT

    # Only reached after a good dump, so old backups are never deleted on a failed day.
    find "$BACKUP_DIR" -maxdepth 1 -name 'tax-*.dump' -mtime "+$KEEP_DAYS" -delete
    date --iso-8601=seconds > "$BACKUP_DIR/last-success" 2>/dev/null || date > "$BACKUP_DIR/last-success"

    echo "backup: $file ($(du -h "$file" | cut -f1))"
}

main "$@"
