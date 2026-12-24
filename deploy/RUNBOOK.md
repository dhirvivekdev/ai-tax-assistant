# Runbook: backups, restores and rollbacks

What to do when something goes wrong, written to be followed under stress. All commands
run on the server as `deploy`, from `~/app`, unless a step says otherwise.

| Situation | Go to |
|---|---|
| A release broke the site | [Roll back a release](#roll-back-a-release) |
| Data is wrong or missing (bad migration, mistaken delete) | [Restore the database](#restore-the-database) |
| The server is gone | [Rebuild the server](#rebuild-the-server) |
| Routine: is the backup good? | [Restore drill](#restore-drill-monthly) |

## Backups

| What | When | Kept |
|---|---|---|
| `tax-<date>-<time>-nightly.dump` | Every night at 02:30 IST (cron) | 14 days |
| `tax-<date>-<time>-pre-deploy.dump` | Before every deploy (`deploy.sh` step 0) | 14 days |
| `tax-<date>-<time>-pre-restore.dump` | Before every production restore | 14 days |
| `tax-<date>-<time>-manual.dump` | When you run `deploy/backup.sh` | 14 days |

- **Where:** `~/backups/`, readable by `deploy` only. The log is `~/backups/backup.log`,
  and the time of the last good backup is in `~/backups/last-success`.
- **Format:** `pg_dump` custom format (compressed). It contains the schema and the data.
  It does not contain database users or passwords, so it restores onto any server.
- **Not covered: losing the server.** The dumps sit on the same disk as the database. A
  deleted droplet or a dead disk loses both. An off-server copy is a known gap, deferred on
  purpose for now. Until it exists, download a copy to your PC now and then (see below).
- **Redis is not backed up, on purpose.** It holds only what can be rebuilt (chat
  histories that expire, rate-limit counts), and chats resume from the profile saved in
  PostgreSQL.

```bash
deploy/backup.sh                     # back up now
ls -lh ~/backups/                    # what exists
cat ~/backups/last-success           # when the last good one finished
tail -n 20 ~/backups/backup.log      # what the nightly job said
crontab -l                           # the schedule (deploy.sh keeps it in place)
```

To copy the newest backup to your PC (run in Git Bash **on the PC**):

```bash
scp deploy@168.144.124.176:'~/backups/'"$(ssh deploy@168.144.124.176 'ls -t ~/backups/*.dump | head -1 | xargs basename')" .
```

The file holds personal data. Keep it somewhere private, and delete old copies.

## Restore drill (monthly)

A backup nobody has restored is a hope, not a backup. The drill restores a dump into a
scratch database beside the live one, compares the tables, and deletes the scratch copy.
The site keeps running and the live data is not touched.

```bash
deploy/restore.sh check "$(ls -t ~/backups/*.dump | head -1)"
```

It passes when every table exists in the restored copy. The live counts can be higher
than the backup's, because people kept using the site after the backup was taken. Write
the result in the [drill log](#drill-log).

## Roll back a release

**Automatic:** if a new release fails its health checks, `deploy.sh` puts the previous
commit back by itself. The GitHub Actions log shows `== rolling back to …`.

**By hand**, for a release that passed its checks but is wrong (a bad answer, a broken
button):

```bash
git log --oneline -10 origin/main              # pick the last good commit
deploy/deploy.sh <its full 40-character id>    # git rev-parse <short id> prints the full one
```

The image for any commit of the last 3 days is still on the server, so this takes about
a minute. Older images are downloaded again from GitHub's registry.

Rolling back on the server does not change GitHub. The next push to `main` deploys again,
so revert the bad commit there too (`git revert <id>`, push).

### Migrations and rollback

A rollback puts the old **code** back, **not** the old **database**. If the bad release
changed the schema, the old code meets the new schema. That only works if migrations
follow the **expand, then contract** rule:

1. **Expand:** a release may only *add* things: a new table, a nullable column, an index.
   The previous release never reads them, so it keeps working, and rolling back is safe.
2. **Contract:** removing or renaming something happens in a *later* release, once no
   running code uses it.

So never rename a column in one step. Add the new one, copy the data, switch the code
over, and drop the old column in a later release. Every migration also has a
`downgrade()`, and the test suite runs upgrade, downgrade and upgrade again.

If a migration damaged data, rolling back the code does not repair it. Restore the
`pre-deploy` backup taken just before that release (next section).

## Restore the database

**This loses everything written since the backup was taken.** Use it for data damage,
not for a bad release (roll back instead).

1. Pick the backup: the newest one from before the damage.
   ```bash
   ls -lt ~/backups/
   ```
2. Drill it first, which proves it is readable:
   ```bash
   deploy/restore.sh check ~/backups/<file>
   ```
3. Restore it. The script asks you to type `RESTORE`. It backs up the current state
   first (`pre-restore`, so this step can be undone too), stops the app, replaces the
   database, runs any newer migrations, and starts the app again.
   ```bash
   deploy/restore.sh production ~/backups/<file>
   ```
4. Check the site: `curl -fsS https://<domain>/health`, open the page, and run a
   calculation.
5. If the code also needs to go back, roll back the release (previous section).

If step 3 fails halfway, the app may be stopped. Run step 3 again with the
`pre-restore` file it just made, which puts things back as they were.

## Rebuild the server

When the droplet is lost. About an hour.

1. Create a new droplet and run `deploy/setup-server.sh` (`DEPLOY.md`, steps 2–4).
2. Recreate `~/app/.env` (`DEPLOY.md`, step 6). Its secrets come from their sources:
   the LLM key from the provider's console, the Google client secret from Google Cloud,
   and a **new** `POSTGRES_PASSWORD`. Dumps carry no passwords, so a new one is fine.
3. Point DNS at the new address and update `DEPLOY_HOST` and `deploy/known_hosts`
   (`DEPLOY.md`, "Automatic deploys").
4. Deploy any commit (`deploy/deploy.sh <id>`), which starts an empty database and
   schedules the backups.
5. If you have a dump (from your PC), copy it up with `scp` and restore it with
   `deploy/restore.sh production <file>`.

Without an off-server copy, step 5 has nothing to restore. That is the gap named under
Backups.

## Drill log

| Date | Backup tested | Result | Notes |
|---|---|---|---|
| 2026-12-25 | `tax-20261225-015435-manual.dump` (20 KB) | Passed | First drill. All 5 tables restored and matched live (18 chat sessions, 26 calculations); schema 0002 in both; scratch database removed afterwards. |
