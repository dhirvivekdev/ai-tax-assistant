# AI Tax Filing Assistant 🇮🇳

[![CI](https://github.com/dhirvivekdev/ai-tax-assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/dhirvivekdev/ai-tax-assistant/actions/workflows/ci.yml)

A conversational assistant that helps Indian taxpayers understand their income tax,
compare the **old vs new regime**, find applicable deductions, and prepare for filing —
through a natural chat interface backed by a **deterministic, auditable tax engine**.

> ⚠️ **Educational tooling, not certified tax advice.** All rate figures are encoded for
> **Assessment Year 2026-27 (FY 2025-26)** and must be verified against
> [incometax.gov.in](https://incometax.gov.in) before any real use. See
> [`engine/rules_ay2026_27.py`](engine/rules_ay2026_27.py).

---

## The one rule that defines this project

**The LLM never computes tax. Ever.**

All tax math lives in a pure-Python rule engine that is fully unit-tested and contains
zero AI. The LLM is only a conversation + explanation layer: it collects the user's
financial inputs in natural language, calls the engine as a tool, and narrates the
results back in plain English.

Why this matters:
- Tax numbers must be correct and reproducible. LLMs hallucinate numbers.
- A deterministic engine can be tested against known examples and audited line by line.
- It cleanly produces *explainable* output — the engine emits a full breakdown; the LLM
  just describes it.

The boundary is enforced in code, not just in the prompt:

- [`assistant/tools.py`](assistant/tools.py): the model can only *call* engine tools.
- [`assistant/guard.py`](assistant/guard.py): after every reply, each rupee figure is
  checked against the tool results, the user's own words and the rules module. If the
  model invented one, it is asked once to fix it; if it still does, the user sees the
  engine's own text ([`assistant/render.py`](assistant/render.py)) instead of the model's.

What this does and does not guarantee: no *figure* reaches the user unless the engine,
the user or a rule produced it. It does not check the model's prose (for example, a
wrong claim about which regime suits someone), which is why every recommendation also
carries the engine's `citations`.

---

## Architecture

```
   User
    │  natural language
    ▼
┌─────────────────────────────┐
│  Conversation layer          │   assistant/conversation.py
│  (Llama via OpenAI-compatible│   assistant/tools.py
│   API: Ollama / Groq, tools) │   assistant/guard.py, render.py
└──────────────┬──────────────┘
               │ calls tools (never computes)
               ▼
┌─────────────────────────────┐        ┌───────────────────────────┐
│  Tax engine (pure Python)    │◀───────│  Document parser           │
│  engine/                     │ prefill│  parsing/form16.py (PDF)   │
│   • models.py   (contract)   │        └───────────────────────────┘
│   • rules_ay2026_27.py (data)│
│   • calculator.py (math)     │        tools exposed:
└──────────────┬──────────────┘          • calculate_tax(profile, regime)
               │                          • compare_regimes(profile)
               ▼                          • suggest_deductions(profile)
                                          • check_filing_requirements(...)
                                          • prepare_return(...)
┌─────────────────────────────┐
│  FastAPI  ⇄  PostgreSQL      │   api/main.py, api/db.py, api/tables.py
│  (HTTP surface + sessions    │   (SQLite file when DATABASE_URL is unset)
│   + calculation audit trail) │   schema changes: migrations/ (Alembic)
└─────────────────────────────┘
```

Three layers, strictly separated:

1. **Tax engine** (`engine/`) — pure functions, no I/O, no AI, no framework. Input: a
   structured `TaxProfile`. Output: a structured `TaxBreakdown`. This is the heart of the
   project and where the real engineering lives.
2. **API + persistence** (`api/`) — FastAPI exposes the engine over HTTP. The database
   (PostgreSQL in Docker, a SQLite file otherwise) stores each session's inputs and an
   append-only **audit trail**: every engine calculation with its inputs, outputs and a
   fingerprint of the exact rules file that produced it. Chat history and message
   limits live in Redis when `REDIS_URL` is set, so several copies of the app can run
   side by side (see *Run in Docker*).
3. **Conversation layer** (`assistant/`) — a tool-calling LLM collects inputs through chat
   and calls the engine. It uses an **OpenAI-compatible** endpoint, so a free Llama (local
   via Ollama, or hosted on Groq's free tier) drives it during development; the provider is
   pure configuration (`LLM_BASE_URL` / `LLM_MODEL`), so swapping models or hosts needs no code change.

---

## What the engine does (AY 2026-27)

- Slab-wise tax for **both** the old and new regime.
- Standard deduction, HRA exemption (old), home-loan interest u/s 24(b) (old),
  Chapter VI-A deductions (80C, 80CCD(1B), 80D, 80TTA/80TTB) with statutory caps applied.
- Section **87A rebate**, including **marginal relief** just above the new-regime ₹12 lakh
  rebate threshold.
- **Surcharge** with marginal relief, and the new-regime 25% surcharge cap.
- 4% **health & education cess**, and §288B rounding of the final tax to the nearest ₹10.
- Regime **comparison** that returns the cheaper option, the amount saved, and a
  plain-language `explanation` built from the two breakdowns.
- **Rule citations** on every deduction line, suggestion and breakdown (for example
  "Section 80C", "Section 87A", "Section 115BAC(1A)"), so each recommendation names the
  provision behind it.
- **Filing requirements** (`engine/filing.py`): whether you must file (section 139(1)),
  ITR-1 vs ITR-2, due date, belated-return window, section 234F late fee, and whether the
  old regime is still open (section 115BAC(6)). "Today" is passed in; the engine never
  reads the clock.
- **Return draft**: ITR-shaped sections (salary, other sources, deductions, tax, taxes
  paid) with refund or amount payable. A worksheet to review, not a filed return. Interest
  under 234A/B/C is not computed, and the draft says so.

### Deduction hints
`suggest_deductions` flags unused 80C / 80CCD(1B) / 80D headroom, prompts for rent when HRA
is received but no rent is entered, and flags home-loan interest below the 24(b) cap. Each
hint names its section and says it only helps under the old regime.

### Documents (Form 16)
`parsing/form16.py` reads a Form 16 / salary-slip PDF and proposes a draft profile. It is
heuristic, so it never computes and never saves on its own:
- API: `POST /sessions/{id}/documents/form16` (PDF, 10 MB limit) returns the detected
  figures and a draft profile for the user to confirm, then `PUT /sessions/{id}/profile`.
- Chat: type `/load path\to\form16.pdf`; the figures are read back for confirmation.

### Scope of v1
- Resident individual taxpayer (NRI / RNOR out of scope).
- Salary, self-occupied house-property interest, and other-sources income.
- Capital gains and business/professional income are **out of scope** for v1.

---

## Setup

Requires Python 3.11+.

```bash
# 1. (recommended) create a virtual environment
python -m venv .venv
# Windows:  .venv\Scripts\activate     macOS/Linux:  source .venv/bin/activate

# 2. install — engine only needs pydantic; extras pull in each phase
pip install -e ".[api,assistant,parsing,dev]"

# 3. run the test suite (the engine must be green)
pytest -q
```

### Run the web app

```bash
uvicorn api.main:app --reload
# chat page:        http://127.0.0.1:8000
# interactive API:  http://127.0.0.1:8000/docs
```

The page has the chat on the left and the engine's results on the right: the cheaper
regime, both totals, the slab-by-slab working, deduction hints, filing dates and the
return draft. The right side is drawn only from raw engine output returned with each
reply, never from the model's text. A **Your details** form calls the engine directly
(no AI), so it also works when the model is unavailable or rate-limited; edits made there
are passed to the model with the next message.

### Run in Docker

The whole system, each part in its own Linux container, whatever your own machine
runs. Needs Docker Desktop (Windows: with WSL 2), and `POSTGRES_PASSWORD` in `.env`
(see [.env.example](.env.example)).

```
browser ──► proxy (Caddy, :8000) ──┬──► app copy 1 ──┐
                                   └──► app copy 2 ──┼──► db (PostgreSQL)
                                                     └──► redis
```

```bash
docker compose up --build -d      # build the image and start everything in the background
# open http://localhost:8000
docker compose logs -f app        # follow both app copies' output
docker compose exec db psql -U tax -d tax    # look inside the database
docker compose exec redis redis-cli          # look inside Redis
docker compose down               # stop and remove the containers (data is kept)
```

- [Dockerfile](Dockerfile) is the recipe for the image; every step is commented.
- [.dockerignore](.dockerignore) keeps `.env`, the virtualenv and local data out of it.
- [compose.yaml](compose.yaml) runs, in start-up order: `db` (PostgreSQL 17, data in the
  `pgdata` volume) and `redis`; `migrate` (runs `alembic upgrade head` once, then exits);
  **two copies** of `app` (settings from `.env` passed in at start-up, never stored in
  the image); and `proxy`, the only part your browser can reach.
  `docker compose down -v` deletes the data.
- [Caddyfile](Caddyfile) configures the proxy: it hands requests to the app copies in
  turn, and if one is down it retries on another and skips the dead one for 30 s.
- The app is **stateless**: no copy keeps anything of its own. Chat history and message
  counts are in Redis ([api/state.py](api/state.py)), lasting data in PostgreSQL, so
  any copy can answer any request. Redis keeps nothing on disk; if it is wiped, chats
  resume from their saved profile. Each chat's history expires after a day idle.
- Two messages to the same chat at once are answered one after the other (a lock in
  Redis); one still waiting after two minutes gets a "still answering" reply.
- See the load balancing: `curl localhost:8000/health` names the copy that answered.
- The app runs as an unprivileged user, and Docker checks `/health` every 30 seconds.

**Changing the database tables.** Edit [api/tables.py](api/tables.py), then generate a
migration and check what it wrote before committing it:

```bash
alembic revision --autogenerate -m "what changed"   # writes migrations/versions/…
alembic upgrade head                                # applies it
```

`tests/test_db.py` fails if the tables and the migrations ever disagree.

**Audit trail.** Every calculation (from the form, the chat or the API) is stored with
its inputs, outputs, the app version and `rules_version`, e.g. `AY2026-27@a5e66d98736d`:
the year plus a fingerprint of the rules file. If a figure is ever questioned, you can
see exactly which inputs and which rules produced it. See a session's history at
`GET /sessions/{id}/calculations`.

### Run the chat assistant (Phase 3)

The assistant uses an **OpenAI-compatible** endpoint, so a **free Llama** runs the
conversation — no paid credits needed for development. Two easy options:

**Option A — Ollama (local, free, private; the default):**
```bash
# install Ollama from https://ollama.com, then:
ollama pull llama3.1
pip install -e ".[assistant]"
python -m assistant.conversation        # works with the built-in defaults
# resume a saved chat:  python -m assistant.conversation <session_id>
```

**Option B — Groq (free hosted tier, very fast):**
```bash
cp .env.example .env        # uncomment the Groq block and paste your free key
python -m assistant.conversation
```

On Groq use a chat model that supports tool calling (`openai/gpt-oss-120b` or
`openai/gpt-oss-20b`; the `prompt-guard` models are classifiers and cannot chat). The
free tier allows about 8,000 tokens a minute and 200,000 a day per model; each request
costs roughly 2,200 tokens, which is why the tool schemas are kept deliberately lean.

The provider is chosen entirely by environment variables (`LLM_BASE_URL`,
`LLM_API_KEY`, `LLM_MODEL`) — see [.env.example](.env.example). Any OpenAI-compatible,
tool-calling server works, so you can swap models or hosts without touching code.

---

## Deploy to your own server

The full system from *Run in Docker* on a rented Linux server, at its own domain with
HTTPS: step by step in [deploy/DEPLOY.md](deploy/DEPLOY.md).

- [deploy/setup-server.sh](deploy/setup-server.sh) prepares a fresh Ubuntu server once:
  updates, a key-only SSH user, firewall (22/80/443), fail2ban, swap, Docker.
- [compose.prod.yaml](compose.prod.yaml) is layered over `compose.yaml`: Caddy listens
  on 80/443, the database and Redis publish no ports, logs are capped.
- [deploy/Caddyfile.prod](deploy/Caddyfile.prod) serves the domain: automatic Let's
  Encrypt certificates, HTTP→HTTPS and www→bare-domain redirects, security headers,
  compression.
- **CI/CD** ([.github/workflows/ci.yml](.github/workflows/ci.yml)): every push and pull
  request runs the tests against real PostgreSQL and Redis, lints the scripts, compose
  files and Caddyfiles, and builds the image. On `main` the image is stored in GitHub's
  container registry and [deploy/deploy.sh](deploy/deploy.sh) releases it on the server
  over a key that can do nothing else, waits for health checks, and rolls back if the
  new version isn't healthy.
- **Backups and recovery** ([deploy/RUNBOOK.md](deploy/RUNBOOK.md)): every deploy dumps the
  database first (no backup, no deploy), and cron dumps it nightly, keeping 14 days.
  [deploy/restore.sh](deploy/restore.sh) `check` proves a dump restores into a scratch
  database without touching live data; `production` replaces the live database after
  backing it up. Known gap: the dumps stay on the server's own disk.

## Reliability and observability

How the running system is kept predictable and visible
([api/observability.py](api/observability.py), [assistant/telemetry.py](assistant/telemetry.py)):

- **Bounded chat turns.** At most 8 model calls and 120 s per message, with each call
  timing out at 45 s. The chat lock (300 s) and the containers' shutdown grace period
  (180 s) are set above the longest possible turn, and a test checks that arithmetic.
  When a limit is hit after the engine has produced figures, the user gets the engine's
  own rendering of them instead of an error.
- **Safe retries.** Provider overloads, 5xx errors, network failures and per-minute rate
  limits are retried, up to 4 attempts. The wait honours the provider's `Retry-After`,
  otherwise exponential backoff with jitter, and is skipped if it would overrun the
  turn's budget. Bad requests and bad keys are not retried; a daily limit switches to the
  fallback model. The SDK's own retries are off, so there is one retry layer, not two.
- **Liveness vs readiness.** `/health` means the process answers. `/ready` also checks the
  database and Redis; Docker's health check uses it, so a release that can't reach its
  database never counts as healthy and is rolled back.
- **Graceful shutdown.** On a deploy, uvicorn stops taking requests and lets running chat
  turns finish (up to 170 s) before the container stops.
- **Request ids and JSON logs.** Every response carries `X-Request-ID`, and every log line
  is one JSON object with that id. Logs use an allow-list of fields, never contain
  figures, messages, emails or session ids (the access log shows the route template), and
  record exceptions as type and stack frames without their message.
- **Telemetry.** Every model call (model, latency, tokens, retries, outcome) and every
  tool run (tool, latency, ok) is stored in `llm_calls` and `tool_calls`. No content is
  stored, rows are deleted after 30 days, and they are erased with their session.
  `python -m api.observability [hours]` prints p50 and p95 latency, token totals and
  cost estimates (prices from `LLM_PRICES`; none are guessed).
- **Uploads.** PDFs are parsed in a worker thread, so one upload no longer freezes the
  app. Files over 20 pages or password-protected files are refused before parsing.

## Evaluations

The engine has unit tests; the model has an evaluation suite ([evals/README.md](evals/README.md)).
150 hand-written cases in seven categories (tool choice, arguments, asking for missing
details, declining what isn't supported, end-to-end correctness, news with links, and
multi-turn corrections). Each runs through the real conversation loop, and the transcripts
are scored by deterministic code, not by another model. Expected tax figures are never written
in the dataset: the scorer computes them with the engine from the case's expected profile.
30 cases are held out from prompt tuning. Reports, with every failed case printed, are kept
in [evals/reports/](evals/reports/).

```bash
python -m evals.run --category arguments && python -m evals.report evals/runs/<run>
```

## Accounts and privacy

Sign-in is optional: the assistant works without it. With `GOOGLE_CLIENT_ID` and
`GOOGLE_CLIENT_SECRET` set (how: [deploy/DEPLOY.md](deploy/DEPLOY.md), *Google sign-in*), a
**Sign in** button appears. [api/accounts.py](api/accounts.py) explains the flow step by step.

- **Sign in with Google** (OpenID Connect authorization-code flow with `state`, `nonce` and
  PKCE). Only the email and Google's account id are kept; no name or photo. The login
  cookie is HttpOnly, Secure and SameSite=Lax, and the database keeps only a hash of it.
- **Private sessions:** a signed-in user's sessions open only for them; anyone else gets
  the same 404 as for a session that doesn't exist.
- **Fairer limits:** signed-in users are counted per account (default 60 AI messages an
  hour), not per IP address, which a whole office or college shares.
- **Data rights** (India's DPDP Act, 2023): *Download my data* returns everything stored as
  JSON, and *Delete my account* erases the account, sessions, calculations and chats.
- **Retention** ([api/retention.py](api/retention.py)): data from visitors who did not
  sign in is deleted 30 days after last use; accounts unused for 365 days go with all
  their data.
- **Privacy notice** at `/privacy`. It fills in its numbers from the same settings the
  code uses, so it always describes what the code actually does.

## Tax updates and retrieval (RAG)

`/updates` lists new laws, forms, deadlines, Budget changes and filing tips. Each entry in
[assistant/knowledge.py](assistant/knowledge.py) has an official link (tests allow only
government sites), the date it was last checked, and whether it was read on the official
page (*checked*) or only reported by tax publications (*reported*).

The assistant answers news and tips questions from the same entries
(retrieval-augmented generation). It calls the `search_tax_updates` tool,
[assistant/retrieval.py](assistant/retrieval.py) ranks the entries with BM25, and the model
answers from what comes back, with the links. After a regime comparison it may add one
tip that fits the user. Keyword search (not embeddings) because the knowledge base is a few
dozen entries: exact, instant, free, explainable; the method sits behind one function.

Retrieval never touches the calculation. Entries hold no amounts a user owes (tips are
tested to contain no rupee figures), and the figure guard still checks every reply: a
fee quoted from a retrieved entry passes, an invented one is sent back.

## Deploy (Render, free tier)

[`render.yaml`](render.yaml) describes the service, so deploying is a few clicks:

1. Sign in at [render.com](https://render.com) with GitHub.
2. **New > Blueprint**, choose this repository, and approve.
3. Render asks for the two secrets: `LLM_API_KEY` (your Groq key) and `APP_PASSWORD`
   (what visitors must type). Neither ever goes into git.
4. Wait for the build, then open the `onrender.com` URL. The browser asks for the
   password; any username works.

Every push to `main` redeploys. What protects a public copy:

| Setting | Default | Why |
|---|---|---|
| `APP_PASSWORD` | unset (open) | Every chat message spends one shared model quota. With a password, only people you give it to can use it. `/health` stays open for Render's checks. |
| `CHAT_LIMIT_PER_HOUR` | 30 (20 in `render.yaml`) | AI messages per visitor per hour. Counted by address, which a visitor can spoof, hence the cap below. |
| `CHAT_LIMIT_PER_DAY` | 150 (120 in `render.yaml`) | AI messages for the whole site per day, sized to Groq's free 200,000 tokens a day. |
| `DATABASE_URL` | unset (SQLite file) | A PostgreSQL URL, e.g. `postgresql+psycopg://user:pass@host:5432/db`. |
| `TAX_DB_PATH` | `tax_assistant.db` in the repo | The SQLite file, when `DATABASE_URL` is unset. |

The engine-only endpoints and the **Your details** form are not limited: they cost
nothing. Free instances sleep after about 15 minutes idle, so the first visit after a
pause takes around 30 seconds. They also have no persistent disk, so saved sessions are
lost on each deploy or restart; chats still work, they just start fresh.

## Example runs

**New regime — the Budget 2025 headline.** A salaried person earning ₹12.75 lakh pays
**₹0** tax: the ₹75,000 standard deduction brings taxable income to ₹12,00,000, fully
covered by the 87A rebate.

```python
from engine import TaxProfile, Regime, calculate_tax
from engine.models import SalaryIncome
from decimal import Decimal

bd = calculate_tax(TaxProfile(salary=SalaryIncome(basic_salary=Decimal("1275000"))), Regime.NEW)
print(bd.taxable_income, bd.total_tax)   # 1200000  0
```

**Compare both regimes** for someone with heavy deductions:

```python
from engine import TaxProfile, compare_regimes
from engine.models import SalaryIncome, Deductions
from decimal import Decimal

profile = TaxProfile(
    salary=SalaryIncome(basic_salary=Decimal("1000000"), hra_received=Decimal("400000"),
                        rent_paid_annual=Decimal("360000"), lives_in_metro=True),
    deductions=Deductions(section_80c=Decimal("150000"), section_80ccd_1b=Decimal("50000")),
)
cmp = compare_regimes(profile)
print(cmp.recommended, cmp.tax_saved, cmp.note)
```

---

## Project layout

```
ai-tax-assistant/
├── README.md
├── pyproject.toml
├── .env.example
├── engine/                    # PURE, TESTED CORE — no I/O, no AI
│   ├── models.py              # TaxProfile, TaxBreakdown (pydantic)
│   ├── rules_ay2026_27.py     # versioned rules as data; cite source at top
│   ├── calculator.py          # calculate_tax, compare_regimes, suggest_deductions
│   └── filing.py              # filing_requirements, prepare_return
├── api/
│   ├── main.py                # FastAPI app
│   ├── chat.py                # web chat endpoints (wrap the same run_turn loop)
│   ├── uploads.py             # Form 16 upload checks, shared by both endpoints
│   ├── security.py            # optional site password, AI message limits
│   ├── accounts.py            # Google sign-in, private sessions, download/delete my data
│   ├── retention.py           # deletes data past its retention period
│   ├── observability.py       # request ids, JSON logs (allow-list), telemetry sinks, summary
│   ├── static/index.html      # the chat page: plain HTML + JS, no build step
│   ├── static/privacy.html    # the privacy notice (served at /privacy)
│   ├── tax_updates.py         # renders /updates from assistant/knowledge.py
│   ├── static/updates.html    # the tax updates page around those entries
│   ├── state.py               # chat history, locks, limits: memory or Redis
│   ├── tables.py              # database tables (SQLAlchemy)
│   └── db.py                  # sessions + audit trail; PostgreSQL or SQLite
├── migrations/                # Alembic: one file per schema change
├── alembic.ini
├── compose.yaml, Dockerfile   # the containers (see Run in Docker)
├── Caddyfile                  # the proxy / load balancer
├── compose.prod.yaml          # production changes (ports 80/443, HTTPS)
├── deploy/                    # server setup, deploy/backup/restore scripts, Caddyfile, DEPLOY.md, RUNBOOK.md
├── assistant/
│   ├── conversation.py        # LLM dialogue + tool calling
│   ├── tools.py               # tool schemas wrapping the engine
│   ├── guard.py               # rejects figures the engine did not produce
│   ├── telemetry.py           # model/tool call events (no content), cost estimates
│   ├── knowledge.py           # tax news and tips, each with an official link (the RAG source)
│   ├── retrieval.py           # BM25 search over knowledge.py (the search_tax_updates tool)
│   └── render.py              # engine-only text, used as the fallback
├── parsing/
│   └── form16.py              # PDF → prefilled inputs
├── evals/                     # model evaluation: dataset/, run.py, score.py, report.py, reports/
└── tests/
    ├── test_calculator.py     # worked examples, both regimes
    ├── test_regime_compare.py
    ├── test_filing.py         # filing rules, return draft, citations
    ├── test_guard.py          # the model cannot show an invented figure
    ├── test_parsing.py        # Form 16 parser incl. a real generated PDF
    ├── test_api.py            # endpoints, upload
    ├── test_chat_api.py       # web chat endpoints, with a fake model
    ├── test_security.py       # site password and AI message limits
    ├── test_accounts.py       # sign-in, private sessions, data rights, retention
    ├── test_tax_updates.py    # every update has an official https link and a checked date
    ├── test_retrieval.py      # questions find the right entries; the guard still holds
    ├── test_evals.py          # dataset checks, scorers, runner resume, report
    ├── test_db.py             # migrations, sessions, audit trail (SQLite + Postgres)
    └── test_state.py          # chat state, locks, shared limits (memory + Redis)
```

## Build status

| Phase | Description | Status |
|------:|-------------|--------|
| 1 | Tax engine + pytest (both regimes, deductions, rebate, surcharge, cess) | ✅ done — engine tests passing |
| 2 | FastAPI wrapper + SQLite sessions | ✅ done — endpoint tests passing, serves over HTTP |
| 3 | LLM conversation layer (tool calling, via Ollama/Groq) | ✅ tested with a fake model and run live against Groq (`gpt-oss-120b` / `gpt-oss-20b`) |
| 3b | Web chat page with engine results panel | ✅ served at `/`, endpoint tests passing |
| 4 | Form 16 / salary-slip PDF parsing | ✅ wired into the API and chat; heuristic, always confirmed by the user |
| 5 | Polish + README | ✅ this file |

**Test suite: 430 passing** (more when the storage and account tests also run against
real PostgreSQL and Redis, as CI does; see the top of [tests/test_db.py](tests/test_db.py) and
[tests/test_state.py](tests/test_state.py)). Run `pytest -q`.

### Known limits
- Smaller models (such as `gpt-oss-20b`) misquote figures more often. The guard catches
  this, and the user then sees the engine's plain-text summary instead of the model's.
- The Form 16 parser is label-matching; unusual layouts can be missed, which is why
  nothing is calculated until the user confirms the figures.
- Rates, limits and filing rules were checked against Income Tax Department pages on
  12 December 2026; sources are listed in
  [`engine/rules_ay2026_27.py`](engine/rules_ay2026_27.py). Re-check after any circular.
- Not modelled: employer NPS (80CCD(2)), which also applies in the new regime; let-out
  property; capital gains; business income.
- The 80D cap for self and family follows the taxpayer's age; a senior spouse is not
  captured.

## Maintaining the rules each year

Tax figures change every Budget. To move to a new assessment year:
1. Copy `engine/rules_ay2026_27.py` to `rules_ayXXXX_XX.py`, update the data, re-cite the
   source at the top.
2. Add worked-example tests for the new year's known cases.
3. Point the calculator at the new module. No calculator logic should need rewriting —
   that's the whole reason rules are data, not code.
