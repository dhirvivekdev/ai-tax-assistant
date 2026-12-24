#!/usr/bin/env bash
#
# deploy/deploy.sh: release one commit on the server.
#
# GitHub Actions runs this over SSH after the tests pass and the image is built (see
# .github/workflows/ci.yml). Its SSH key can run nothing else: the server's
# authorized_keys pins that key to this script, and the commit ID arrives as the
# "command" the key asked for ($SSH_ORIGINAL_COMMAND). By hand, on the server:
#
#   ~/app/deploy/deploy.sh <40-character commit ID>
#
# Steps:
#   0. back up the database (deploy/backup.sh): the new release may migrate it
#   1. check out the commit's files (compose files, Caddyfile, this script)
#   2. download that commit's image from the registry
#   3. start it, run migrations, and wait until every container reports healthy
#   4. ask for /health through Caddy and HTTPS, as a visitor would
#   5. if any step fails, put the previous commit back the same way
#   6. make sure the nightly backup is scheduled (cron)
#
# Rolling back puts the previous CODE back, not the previous DATA. That is safe because
# every migration must keep working with the release before it (see RUNBOOK.md,
# "Migrations and rollback"); the step-0 backup is the last resort.
#
# Everything runs inside main(), which bash reads completely before starting. That
# matters because step 1 rewrites this very file, and bash otherwise reads a script
# bit by bit while running it.

set -euo pipefail

main() {
    local sha="${1:-${SSH_ORIGINAL_COMMAND:-}}"
    if [[ ! "$sha" =~ ^[0-9a-f]{40}$ ]]; then
        echo "usage: deploy.sh <full 40-character commit ID>" >&2
        exit 2
    fi

    cd "$(dirname "$0")/.."

    # One deploy at a time: a second one waits here instead of interleaving.
    exec 9>/tmp/taxesmadeeasy-deploy.lock
    flock 9

    local previous
    previous="$(sed -n 's/^IMAGE_TAG=//p' .env)"
    echo "== deploying $sha (running now: ${previous:-nothing recorded})"

    # No backup, no deploy: a migration must never run without a way back.
    if ! backup_before_deploy; then
        echo "== FAILED to back up the database, so nothing was deployed" >&2
        exit 1
    fi

    if release "$sha"; then
        echo "== deployed $sha"
        schedule_nightly_backup || echo "== warning: could not schedule the nightly backup" >&2
        # Delete images not used for 3 days, keeping recent ones for a quick rollback.
        docker image prune -af --filter "until=72h" >/dev/null
        exit 0
    fi

    echo "== FAILED to deploy $sha" >&2
    if [ -n "$previous" ] && [ "$previous" != "$sha" ]; then
        echo "== rolling back to $previous" >&2
        release "$previous" || echo "== the rollback failed too: look at 'docker compose ps' and the logs" >&2
    fi
    exit 1
}

release() {
    local sha="$1"
    git fetch --quiet origin || return 1
    git checkout --quiet --detach "$sha" || return 1
    set_env IMAGE_TAG "$sha"
    echo "-- pulling the image"
    docker compose pull --quiet app migrate || return 1
    echo "-- starting it and waiting for health checks"
    docker compose up -d --wait --wait-timeout 180 --remove-orphans || return 1
    echo "-- checking through the proxy"
    through_proxy || return 1
}

# The containers can be healthy while the site is not (a Caddy problem, say), so finish
# with the same request a visitor makes: HTTPS, through Caddy, with certificate checks.
# --resolve sends it to this machine without leaving it.
through_proxy() {
    local domain
    domain="$(sed -n 's/^DOMAIN=//p' .env)"
    for _ in 1 2 3 4 5 6 7 8 9 10; do
        if curl -fsS --max-time 5 --resolve "$domain:443:127.0.0.1" "https://$domain/health" >/dev/null; then
            return 0
        fi
        sleep 3
    done
    echo "https://$domain/health did not answer" >&2
    return 1
}

backup_before_deploy() {
    # A brand-new server has no database yet, and a commit from before backups existed
    # has no backup script: nothing to back up with, so go ahead. The script is run
    # through bash, so a lost executable bit cannot make this step skip itself.
    if [ ! -f deploy/backup.sh ] || ! docker compose ps --status running --services 2>/dev/null | grep -qx db; then
        echo "-- no running database (or no backup script) yet: skipping the backup"
        return 0
    fi
    echo "-- backing up the database"
    bash deploy/backup.sh pre-deploy
}

# Cron runs commands on a schedule. Every deploy makes the crontab hold exactly this line
# (adding it, or replacing an older version of it, and leaving any other lines alone), so a
# rebuilt server gets its backups without anyone remembering to, and a change to the line
# here reaches the server with the next deploy.
# The server's clock is in IST (setup-server.sh), so 02:30 means 02:30 in India: a quiet hour.
schedule_nightly_backup() {
    local line current others
    line="30 2 * * * /bin/bash $PWD/deploy/backup.sh nightly >> \$HOME/backups/backup.log 2>&1"
    mkdir -p "$HOME/backups" && chmod 700 "$HOME/backups"
    current="$(crontab -l 2>/dev/null || true)"
    if grep -qxF "$line" <<< "$current"; then
        return 0
    fi
    others="$(grep -vF "deploy/backup.sh nightly" <<< "$current" || true)"
    printf '%s\n%s\n' "$others" "$line" | sed '/^$/d' | crontab -
    echo "-- scheduled the nightly backup (02:30)"
}

# Set NAME=value in .env, adding the line if it isn't there.
set_env() {
    if grep -q "^$1=" .env; then
        sed -i "s/^$1=.*/$1=$2/" .env
    else
        printf '%s=%s\n' "$1" "$2" >> .env
    fi
}

main "$@"
# Never reached (main always exits), but if main ever returned, bash must not go on to
# read whatever a checkout left further down in this file.
# shellcheck disable=SC2317
exit
