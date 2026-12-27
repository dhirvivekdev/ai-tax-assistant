# Deploying to your own server

How the app goes from your laptop to `https://taxesmadeeasy.in` on a rented Linux
server (a VPS). It takes about an hour the first time. Commands marked **PC** run in
PowerShell on your computer; commands marked **server** run on the VPS over SSH.

```
visitor ──HTTPS──► taxesmadeeasy.in ──DNS──► your VPS's IP address
                                              │  firewall: only 22, 80, 443 open
                                              ▼
                                   Caddy (HTTPS, load balancer)
                                     ├──► app copy 1 ─┐
                                     └──► app copy 2 ─┼──► PostgreSQL
                                                      └──► Redis
```

Files involved: [setup-server.sh](setup-server.sh) (one-time server setup),
[../compose.prod.yaml](../compose.prod.yaml) (production changes to `compose.yaml`) and
[Caddyfile.prod](Caddyfile.prod) (HTTPS and the domain).

---

## 1. Make an SSH key (PC, once)

SSH is how you control the server: a terminal on your PC that runs commands on the
server. A **key pair** replaces passwords. The *private* key stays on your PC and never
leaves it; the *public* key goes on the server. Only someone holding the private key
can log in, and unlike a password it can't be guessed.

```powershell
ssh-keygen -t ed25519 -C "taxesmadeeasy"
# press Enter to accept the location; choose a passphrase (it protects the key file)
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub      # the PUBLIC key: safe to share
```

## 2. Rent the server

Any VPS provider works. Choose:
- **Ubuntu 24.04 LTS** (or a newer LTS), x86-64.
- **1 GB RAM** is enough (the setup script adds 2 GB of swap); 2 GB is more comfortable.
- **A region in India** (Bangalore or Mumbai), so pages load fast for Indian visitors.
- **SSH key authentication**: paste the public key from step 1 when asked.

Note the server's **public IPv4 address**.

If the provider has its own firewall in its dashboard, allow inbound TCP 22, 80, 443
and UDP 443 there too.

## 3. Log in (PC)

```powershell
ssh root@<server IP>
```

The first time, SSH shows the server's fingerprint and asks whether to trust it: type
`yes`. If the provider gave you a password instead of using your key, add the key now,
then log in again (it shouldn't ask for the password any more):

```powershell
Get-Content $env:USERPROFILE\.ssh\id_ed25519.pub | ssh root@<server IP> "mkdir -p ~/.ssh && cat >> ~/.ssh/authorized_keys && chmod 600 ~/.ssh/authorized_keys"
```

## 4. Set the server up (server, as root, once)

```bash
curl -fsSL https://raw.githubusercontent.com/dhirvivekdev/ai-tax-assistant/main/deploy/setup-server.sh -o setup.sh
less setup.sh          # read it first: q to quit
bash setup.sh
```

When it finishes, **keep that window open** and check that the new user can log in,
from a second PowerShell window:

```powershell
ssh deploy@<server IP>
```

If that works, close the root session. From now on you always log in as `deploy`.

## 5. Point the domain at the server

At the registrar where you bought the domain, open its **DNS** settings and create:

| Type | Name / Host | Value | TTL |
|---|---|---|---|
| A | `@` (the bare domain) | the server's IPv4 | 300 or "Auto" |
| A | `www` | the server's IPv4 | 300 or "Auto" |

Remove any other A or AAAA records for `@` and `www` (registrars often add a "parking"
page). Check it has taken effect (can take from minutes to a few hours):

```powershell
Resolve-DnsName taxesmadeeasy.in -Type A        # should show the server's IP
```

**Domain not ready yet?** A new `.in` registration can take days. Meanwhile use the free
[sslip.io](https://sslip.io) name that already points at the server: write the IP with
dashes, e.g. `DOMAIN=168-144-124-176.sslip.io` in step 6. Caddy gets a real certificate
for it, so the whole production setup can be tested over HTTPS. When the domain works,
change `DOMAIN` and run `docker compose up -d` again.

## 6. Settings (server, as deploy)

```bash
cd ~/app
cp .env.example .env
openssl rand -hex 32     # run twice: one for POSTGRES_PASSWORD, one for APP_PASSWORD if you want a password
nano .env                # edit; Ctrl+O, Enter to save, Ctrl+X to quit
chmod 600 .env           # only you can read it
```

`.env` on the server needs:

```ini
# always use the production settings
COMPOSE_FILE=compose.yaml:compose.prod.yaml
DOMAIN=taxesmadeeasy.in
# hex, because / + = would break the database URL it goes into
POSTGRES_PASSWORD=<the hex string>
LLM_BASE_URL=https://api.groq.com/openai/v1
LLM_API_KEY=<your Groq key>
LLM_MODEL=openai/gpt-oss-120b
LLM_FALLBACK_MODEL=openai/gpt-oss-20b
APP_PASSWORD=<optional: leave out for an open site>
```

Delete the Ollama lines from the copied example. The `.env` file is the only place
secrets exist on the server; it is never in git or in the image.

## 7. Start it (server)

The server doesn't build the app: GitHub Actions builds an image for every commit on
`main` and stores it at `ghcr.io/dhirvivekdev/ai-tax-assistant`. Release the newest one
with the same script the automatic deploys use:

```bash
cd ~/app
git fetch
deploy/deploy.sh "$(git rev-parse origin/main)"   # download, start, wait until healthy
docker compose ps                  # all "Up"; app copies and databases "(healthy)"
docker compose logs -f proxy       # watch Caddy get the certificate; Ctrl+C to stop watching
```

In the proxy log, look for `certificate obtained successfully` for both names. Then
open **https://taxesmadeeasy.in**.

## 8. Check it

```powershell
curl.exe -I http://taxesmadeeasy.in            # 308 redirect to https://
curl.exe https://taxesmadeeasy.in/health       # {"status":"ok",...}
curl.exe -I https://www.taxesmadeeasy.in       # 301 to https://taxesmadeeasy.in/
```

From outside, only 22, 80 and 443 should answer. https://www.ssllabs.com/ssltest/ grades
the HTTPS setup (expect an A).

---

## Automatic deploys (once)

After this, every push to `main` that passes the tests goes live by itself
([.github/workflows/ci.yml](../.github/workflows/ci.yml)):
tests → build the image → store it in the registry → `deploy/deploy.sh` on the server,
which rolls back to the previous version if the new one isn't healthy.

1. **A key just for GitHub (PC).** It has no passphrase, since nobody is there to type
   one, so the server limits it to running `deploy/deploy.sh` and nothing else:
   ```powershell
   ssh-keygen -t ed25519 -N '""' -C "github-actions" -f $env:USERPROFILE\.ssh\taxesmadeeasy_ci
   ```
2. **Let it in, but only for deploys (server).** Append one line to
   `~/.ssh/authorized_keys`: the word `restrict` blocks shells, port forwarding and the
   rest, and `command=` replaces whatever the key asks to run with the deploy script:
   ```
   restrict,command="/home/deploy/app/deploy/deploy.sh" ssh-ed25519 AAAA... github-actions
   ```
3. **Tell GitHub (browser).** Repository → Settings → Secrets and variables → Actions →
   New repository secret, twice:

   | Name | Value |
   |---|---|
   | `DEPLOY_HOST` | the server's IP |
   | `DEPLOY_SSH_KEY` | the whole private key file `taxesmadeeasy_ci` (not `.pub`); open it in Notepad, Ctrl+A, Ctrl+C |

   The server's own identity is not a secret (it shows it to anyone who connects), so it
   lives in the repo as `deploy/known_hosts`. GitHub refuses to connect unless the server
   proves it holds that key, which stops anyone impersonating the server. If you rebuild
   the server or change `DEPLOY_HOST`, replace that file with the matching line from your
   PC's `~/.ssh/known_hosts` after you have logged in once yourself.

4. **Let the server download the image (browser).** After the first run on `main`:
   your GitHub profile → Packages → `ai-tax-assistant` → Package settings → Change
   visibility → Public. (The code is public already; this lets the server pull without
   a password.)

## Updating to a new version

Push to `main`. Watch it under the repository's **Actions** tab; the deploy job prints
the server's output. To release or roll back to a specific commit by hand:

```bash
cd ~/app && git fetch && deploy/deploy.sh <40-character commit ID>
```

Every deploy backs up the database first, and the first deploy also schedules a nightly
backup. Backups, restore drills, restores and rollbacks are in [RUNBOOK.md](RUNBOOK.md).

## Google sign-in (optional, once)

Sign-in is off until the server has a Google "OAuth client": an id and secret that
let it ask Google who a visitor is. Everything below is in the browser except step 5.

1. **Project.** Open https://console.cloud.google.com, sign in, and create a project
   (top bar → project picker → *New project*), e.g. `taxesmadeeasy`.
2. **Consent screen.** Menu → *Google Auth Platform* → *Get started*. App name
   `AI Tax Assistant`, your support email, audience **External**, your contact email.
   Under *Branding*, set the privacy policy link to `https://<your domain>/privacy`.
   Leave the logo empty: a logo makes Google review the app first.
3. **Client.** *Clients* → *Create client* → type **Web application**. Under
   *Authorized redirect URIs* add, exactly:
   - `https://<your domain>/auth/callback` (one line per domain you use, e.g. both the
     sslip.io name and later `taxesmadeeasy.in`)
   - `http://localhost:8000/auth/callback` to try it on your PC (Google allows plain
     http only for localhost)

   Create, then **copy the client secret now**: Google shows it only once.
4. **Who may sign in.** *Audience*: while it says *Testing*, only the emails you add
   under *Test users* can sign in. Click *Publish app* to let anyone in. With only the
   `openid` and `email` scopes this app asks for, no Google review is needed.
5. **Tell the server.** As `deploy`, add to `~/app/.env`:
   ```
   GOOGLE_CLIENT_ID=<the client id>
   GOOGLE_CLIENT_SECRET=<the client secret>
   PRIVACY_CONTACT=<an email people can write to about their data>
   ```
   then `cd ~/app && docker compose up -d --force-recreate app` (the copies only read
   `.env` when they start).

A "redirect_uri_mismatch" error from Google means the address in step 3 differs from the
site's address by even one character (http vs https, a trailing slash, www).

## Everyday commands (server)

| Command | What it does |
|---|---|
| `docker compose ps` | What is running, and whether it's healthy |
| `docker compose logs -f app` | Follow both app copies' output |
| `docker compose restart app` | Restart the app copies |
| `docker compose exec db psql -U tax -d tax` | Look inside the database |
| `deploy/backup.sh` | Back up the database now (see RUNBOOK.md) |
| `curl -s https://<domain>/ready` | Can the app reach its database and Redis? (`docker compose ps` shows the same per copy: *healthy* means `/ready` passes) |
| `docker compose exec app python -m api.observability 24` | Model calls, retries, p50/p95 latency, tokens, cost estimate (last 24 h) |
| `docker compose logs app \| grep <request id>` | Everything one request did (the id is in its `X-Request-ID` header) |
| `deploy/restore.sh check <dump>` | Prove a backup restores, without touching live data |
| `docker system df` | Disk used by images, containers and volumes |
| `sudo ufw status` | Firewall rules |
| `sudo fail2ban-client status sshd` | Addresses banned for SSH guessing |

## When something goes wrong

- **No certificate, the browser warns:** DNS doesn't point at the server yet (step 5),
  or port 80/443 is blocked by the provider's firewall. Caddy retries by itself; check
  with `docker compose logs proxy`.
- **`ssh: Permission denied (publickey)`:** your key isn't on the server for that user.
  Log in through the provider's web console, then fix `~/.ssh/authorized_keys`.
- **502 Bad Gateway:** Caddy is up but no app copy answers. `docker compose ps` and
  `docker compose logs app`.
- **Out of memory during the build:** `free -h` should show the 2 GB swap. Rerun
  `setup-server.sh` if it doesn't.
