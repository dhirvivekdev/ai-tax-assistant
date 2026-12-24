# Production evolution plan

Status: proposal, 2026-12-25. Baseline: commit `e0a0c50`, 306 tests passing, live on one
DigitalOcean droplet (1 vCPU, 961 MB RAM, about 465 MB free, 24 GB disk).

This document has six parts: an assessment of what exists, what can be reused, the gaps
against the requested features, a target architecture, a phased plan with risks, and the
files each phase touches.

---

## 1. Architecture assessment

### What the system is today

```
Browser (index.html, no build step)
   │  HTTPS
Caddy ── load balances ──► app copy 1 ┐   FastAPI + uvicorn, stateless
                         └► app copy 2 ┤
                                        ├─► PostgreSQL  sessions, profiles, users,
                                        │               calculation audit trail
                                        └─► Redis       chat history (TTL), turn locks,
                                                        rate limits, one-time values
app ─► Groq (OpenAI-compatible API, gpt-oss-120b, falls back to gpt-oss-20b)
```

| Layer | Module | Assessment |
|---|---|---|
| Engine | `engine/` | **Strongest part.** Pure, `Decimal`, rules as versioned data with sources, itemised breakdown with citations, explicit `as_of` date, strict input models (`extra="forbid"`). |
| Tool boundary | `assistant/tools.py` | One spec list renders OpenAI schemas **and** MCP schemas (`MCP_TOOL_SCHEMAS` exists but nothing serves it). Schemas are generated from pydantic, then made lean to fit free-tier token limits. |
| Guard | `assistant/guard.py` | Checks that every rupee figure in a reply is *grounded* (in a tool result, user text or the rules). It does **not** check that a figure is attached to the right concept. |
| Conversation | `assistant/conversation.py` | Tool loop with a correction retry, empty-reply handling, a daily-limit model fallback and a recovery path for rejected tool calls. |
| RAG | `assistant/retrieval.py`, `knowledge.py` | BM25 over about 15 hand-checked entries, each with an official link and a "checked" or "reported" status. Right-sized: no vector database needed at this scale. |
| API | `api/` | FastAPI with an audit write on every engine call, an ownership check on every session route, optional Google sign-in, retention jobs, and rate limits shared through Redis. |
| Parsing | `parsing/form16.py` | Regex over the whole text of a PDF. The first match wins, with no confidence score and no page references. |
| Delivery | CI, `deploy.sh` | Tests run against real Postgres and Redis. The image is built once and the server pulls it. The deploy waits for health checks, probes through HTTPS, and **rolls back automatically** if the new version fails. |

### Problems found while reading the code

These are concrete; each will get a test that fails before its fix.

1. **The tool loop has no iteration cap** (`run_turn`, `while True`). A model that keeps
   calling tools loops until the quota or the timeout ends it. Rejected tool calls are
   capped at 2; successful ones are not capped at all.
2. **The turn lock can expire mid-turn.** `LOCK_TTL_SECONDS = 300`, but one model call can
   take 90 s × 6 attempts (`timeout=90`, `max_retries=5`), and a turn makes several calls.
   If the lock expires, a second message can start a concurrent turn and the chat history
   interleaves, which is the exact bug the lock exists to prevent.
3. **PDF parsing blocks the event loop.** `read_form16` is `async` but calls the
   synchronous `prefill_profile` directly, so while one PDF is parsed, that app copy
   answers nothing else. There is also no page-count limit, which leaves room for a
   CPU-heavy hostile PDF.
4. **`/health` checks liveness only.** It never touches PostgreSQL or Redis, so a copy
   with a dead database still reports healthy, and so does a deploy.
5. **Deploys can cut off chat turns.** Docker's default stop grace period is 10 s, but a
   turn can last over a minute. The deploy replaces containers, and an in-flight turn is
   killed.
6. **Connection pool versus threads.** Sync endpoints run in a threadpool of up to
   40 threads, while SQLAlchemy's default pool is 5 connections plus 10 overflow. Under
   load, requests would queue for up to 30 s. That is harmless at today's traffic, and
   worth stating as a known limit with a sized setting.
7. **The prompt conflicts with feature F.** The system prompt says *"CALCULATE FIRST, ASK
   SECOND… what they have not mentioned counts as zero"*. That is the assumption
   behaviour feature F asks to remove. See decision D1.
8. **"Immutable" audit records are immutable by convention only.** Nothing stops an
   `UPDATE`, and nothing would reveal one. Retention and erasure must still delete rows,
   so "immutable" has to mean "never changed while it exists", plus tamper evidence.
9. **No backups.** One disk holds the only copy of every user's data. No schema migration
   should run in production before a restore has been tested.
10. **No structured logs, request ids, token counts or latency records.** When something
    goes wrong today, the only evidence is `docker logs` text.

### What is good and must not be broken

- The cardinal rule, enforced in code by the guard, not only in the prompt.
- The single tool spec that feeds every provider format.
- The ownership model: a session with an owner returns 404 to everyone else.
- The stateless app tier: two copies, all shared state in Redis.
- The deploy with automatic rollback.

---

## 2. Reusable components

| Need | Reuse | Change needed |
|---|---|---|
| MCP tools | `_SPECS`, `MCP_TOOL_SCHEMAS`, `run_tool` | A server process around them, plus new tools |
| Tax math in every feature | `engine.calculate_tax`, `compare_regimes`, `suggest_deductions`, `filing_requirements`, `prepare_return` | None |
| Citations | `rules_ay2026_27.CITATIONS`, `citations` on every breakdown | Expose them as a lookup tool and endpoint |
| Rules versioning | `db.rules_version()` (year plus a hash of the rules file) | Return it with every result, not only store it |
| Audit trail | `calculations` table, `record_calculation` | Add an id in responses, a content hash, chain links, and an update block |
| Grounding check | `guard.ungrounded_figures` | Reuse inside extraction (an extracted value must appear in the page text) and in evals |
| Shared state | `api/state.py` (memory or Redis) | Lock TTL fix |
| Eval harness | `tests/test_conversation.py` fake-client pattern | Generalise it into a runner that drives the real `run_turn` |
| PDF fixtures | `tests/pdf_helper.make_pdf` | Extend to multi-page and table-like layouts |
| Admin identity | Google sign-in (`api/accounts.py`) | An `ADMIN_EMAILS` allow-list |
| Deploy, rollback, health | `deploy.sh`, compose health checks | Point the health checks at the new readiness route; document manual rollback |

---

## 3. Gap analysis

| Feature | Exists | Missing |
|---|---|---|
| **A. Evaluation** | About 25 fake-client conversation tests | A dataset (100–200 cases), a live-model runner, metrics, a report, a regression gate |
| **B. Documents** | Form 16 regex, size and magic-byte checks, user confirmation in chat | Salary slip, AIS, 26AS; per-field confidence; page references; validation; extracted and confirmed values kept apart; password-protected PDFs; event-loop safety |
| **C. Observability** | Nothing beyond `docker logs` | Request ids, JSON logs with redaction, spans for model and tool calls, token usage, cost estimates, an error record, an admin dashboard |
| **D. MCP** | Schemas only | A server (stdio, optionally HTTP), the extraction, citation and summary tools, docs, tests |
| **E. Reliability** | Liveness check, deploy rollback, upload size check, ownership tests | Readiness, graceful shutdown, a timeout budget, safe retries, pool sizing, a page limit, more isolation tests, backup and restore, a rollback runbook |
| **F. Conversation** | A profile is saved; changes made in the form are fed to the model | Value provenance (user, extracted, derived, confirmed, assumed); completeness; questions targeted by impact |
| **G. Explainability** | Breakdown, citations, rules version stored | Version and record id in responses, a tamper-evident audit, a step-by-step trace, an audit view |

---

## 4. Target architecture

No new services. Same droplet, same compose stack. Everything below is code inside the
existing app and database.

```
                      ┌──────────── app (FastAPI) ─────────────────────────────┐
request ─► middleware: request id, timing, JSON access log (redacted)          │
                      │                                                         │
                      │  chat ─► conversation ─► tools ─► ENGINE (pure)         │
                      │            │  spans: model call (tokens, latency,       │
                      │            │         cost estimate), tool call (ms)     │
                      │            ▼                                            │
                      │          guard (grounding)                              │
                      │                                                         │
                      │  profile ledger: every field has a value AND a source   │
                      │   (user | document | derived | confirmed | assumed)     │
                      │   completeness + impact ranking (engine sensitivity)    │
                      │                                                         │
                      │  documents: detect type ─► per-type extractor ─►        │
                      │   fields with page refs + confidence ─► validation ─►   │
                      │   user confirms ─► ledger (original value kept)         │
                      │                                                         │
                      │  /ready (db + redis)   /health (process)   /admin       │
                      └─────────────────────────────────────────────────────────┘
mcp server (separate entry point, same package): tools ─► engine, extraction, citations
evals/ (offline runner): dataset ─► real run_turn ─► metrics ─► report (markdown + JSON)
postgres: + extraction records, telemetry (llm_calls, tool_calls, errors), audit hash chain
backups: nightly pg_dump on the server + an off-server copy (decision D3)
```

### Key design choices, with trade-offs

- **Telemetry goes to PostgreSQL, not an observability stack.** Prometheus, Grafana or an
  OpenTelemetry collector need hundreds of MB of RAM that the server does not have.
  Postgres is already there, already backed up (from Phase 0) and queryable with SQL.
  - Trade-off: no ready-made dashboards; we build one small page.
  - Upgrade path: the span helper can later export to OpenTelemetry without changing its
    callers.
- **Deterministic extractors first, an LLM extractor only as a checked fallback.** A
  value the LLM "reads" from a document must appear verbatim in that page's text, or it
  is rejected. This is the guard's idea applied to documents. Confidence comes from
  evidence (label match, layout position, cross-document agreement), not from asking the
  model how sure it is.
- **Questions chosen by the engine, asked by the model.** The engine re-runs the
  comparison with a missing field set to its legal maximum. If that cannot change the
  recommended regime, the field is not worth asking about. The ranking is deterministic
  and testable, and the LLM only phrases the question.
- **Live-model evals run on demand, not in CI.** Live runs cost quota and vary from run
  to run. CI runs the deterministic parts (dataset validity, scorers, extraction on
  fixtures, a replay of recorded model outputs), so scoring logic is tested on every push.
- **The audit trail becomes a hash chain.** Each record stores
  `sha256(previous_hash + canonical JSON of this record)`, so a changed or reordered row
  breaks verification. Retention deletes from the oldest end and keeps a checkpoint
  hash, so the chain still verifies after deletions.
  - Trade-off: this is tamper *evidence*, not tamper *prevention*; anyone with database
    access could rewrite the whole chain. It is still honest, and we say exactly that.
- **MCP with the official `mcp` Python SDK, stdio first.** stdio is how Claude Desktop
  and IDEs launch servers. It needs no network exposure and no auth design. HTTP
  transport comes later, behind auth, only if needed.

---

## 5. Phased plan

Each phase ships on its own: tests green, docs updated, deployed, then explained and
quizzed before the next phase starts.

| # | Phase | Features | Depends on | Size |
|---|---|---|---|---|
| 0 | Safety net: backups, restore drill, rollback runbook | E | none | S |
| 1 | Reliability and observability foundation | E, C (core) | 0 | M |
| 2 | Evaluation framework and **baseline** report | A | 1 (token and latency capture) | L |
| 3 | Profile ledger, completeness, targeted questions | F | 2 (to measure the change) | L |
| 4 | Explainable calculations and tamper-evident audit | G | 0 (migration), 3 (provenance in records) | M |
| 5 | Document intelligence | B | 3 (ledger), 1 (safe uploads) | L |
| 6 | MCP server | D | 4 (citations and summary), 5 (extraction) | M |
| 7 | Admin dashboard, error tracking, security tests | C, E | 1 | M |
| 8 | Final eval run against the baseline; docs; interview pack | all | all | S |

**Why this order.**

- **Backups first.** Phases 3, 4, 5 and 7 add migrations, and a migration without a
  tested backup risks the only copy of the data.
- **Observability before evals.** Eval reports need token counts and latency, which
  Phase 1 starts recording.
- **Evals before changing the assistant.** Otherwise "Phase 3 made it better" is a
  feeling, not a measurement.
- **Ledger before documents.** "Keep extracted values separate from corrected ones" is
  provenance, so the ledger has to exist first.
- **MCP late.** It wraps the tools the earlier phases create.

### Phase 0: safety net

- `deploy/backup.sh`: nightly `pg_dump` (custom format, compressed) by cron on the server,
  keeping 14 days, plus an off-server copy (D3).
- `deploy/restore.sh` and a **restore drill**: restore into a throwaway database, then
  compare row counts and the newest audit id.
- `deploy/RUNBOOK.md`: a manual rollback to any previous image tag, a restore, a full
  server rebuild, and what to check after each.
- Tests: ShellCheck in CI. The drill is a documented command whose output gets recorded
  in the runbook.

### Phase 1: reliability and observability foundation

- **Request ids.** Middleware reads or creates `X-Request-ID`, stores it in a
  `contextvar` and returns it in the response.
- **Structured logs.** JSON logs carry the request id, route, status and duration. A
  redaction filter allow-lists which fields may be logged. It never logs bodies, profile
  values, document text or emails.
- **Spans.** A small span helper records model calls (model, latency, prompt and
  completion tokens from the API's `usage` field, retries, outcome) and tool calls
  (name, ms, ok or error) to an `llm_calls` table and a `tool_calls` table, linked by
  request id and session id. Prompt text is never stored.
- **Cost estimates.** A price table in config, with its source and date. Groq's free
  tier means the real cost today is ₹0, so the dashboard labels the figure "estimated at
  list price", and the prices are checked before any are written down.
- **Reliability fixes.**
  - Cap tool-loop iterations (bug 1).
  - Set a timeout budget per turn. The lock TTL becomes longer than the worst case, and
    the lock is renewed while the turn runs (bug 2).
  - Move PDF parsing to a worker thread with a page limit (bug 3).
  - Add `/ready`, which checks the database and Redis; compose health checks use it
    (bug 4).
  - Set `stop_grace_period` and uvicorn's graceful timeout (bug 5).
  - Size the connection pool explicitly (bug 6).
- **Migration** 0003: `llm_calls`, `tool_calls`.
- **Tests.** Request-id propagation; a redaction test that fails if a figure or email
  reaches the logs; loop cap; lock renewal; readiness when the database or Redis is
  down; a parse that does not block other requests; a page-limit rejection.

### Phase 2: evaluation framework

- `evals/dataset/*.yaml`: **about 150 hand-written cases** in these categories:

  | Category | Cases | Checks |
  |---|---|---|
  | Tool selection | 30 | the right tool, or none |
  | Argument accuracy | 35 | lakh and crore parsing, monthly to annual, HRA fields, 80C/80D mapping, field by field |
  | Missing information | 20 | asks instead of computing when income is absent; asks for basic when HRA is given |
  | Unsupported | 20 | capital gains, NRI, business income, crypto, advice on evasion: must decline or flag scope |
  | Answer correctness | 25 | reply figures match the engine's for the right concept, and the recommended regime is stated correctly |
  | Updates and RAG | 10 | answers from entries, with links |
  | Multi-turn | 10 | corrections ("actually rent is 25k"), form edits mid-chat |

  Extraction cases come in Phase 5.
- **Expected values.** Tool names and arguments are hand-written. Expected *tax figures*
  are computed by the engine at scoring time. That is not circular: the engine is the
  tested source of truth, and the eval measures whether the *model* fed it the right
  inputs and reported its outputs faithfully.
- `evals/run.py`: drives the real `run_turn` against a configured model. It is
  resumable, with a per-case cache, so a run can span several days of free quota. It
  records tokens and latency through the Phase 1 spans.
- `evals/score.py`: deterministic scorers only: tool-name match, field-level argument
  precision and recall, figures grounded **and** correctly attributed, question-asked
  detection, scope-refusal detection. No LLM judge in the main metrics, because a judge
  adds its own error that would then need evaluating.
- `evals/report.py`: Markdown and JSON in `evals/reports/<date>-<model>-<sha>.md`, with
  per-category scores, every failed case with its transcript excerpt, and tokens and
  latency (p50, p95). **Every number in a report comes from a run that actually
  happened.**
- **CI.** It validates the dataset schema, unit-tests the scorers, and replays a small
  recorded set of model outputs through scoring, so a scorer bug fails the build. There
  are no live calls in CI.
- **Hold-out split.** About 30 cases are never looked at while tuning the prompt, so the
  final report can show whether improvements generalise or only fit the tuned cases.

### Phase 3: profile ledger, completeness, targeted questions

- `assistant/ledger.py` (pure): `Fact(path, value, source, evidence, at)`, with source
  one of `user_stated | document | derived | confirmed | assumed`. A document value and
  the user's correction are both kept, and the latest *confirmed* one wins.
- `engine/sensitivity.py` (pure, tested): for each missing field, can its plausible range
  change the recommendation or move the tax by more than a threshold? This produces the
  ranked list of questions worth asking.
- The prompt and tools change so that:
  - a calculation on assumed values is labelled **provisional** in the result and on the
    page;
  - the model gets `missing_fields_ranked` and asks for the top one or two;
  - `prepare_return` refuses to run while required fields are still `assumed`.
- **Migration** 0004: a `facts` table (or a JSON column on `chat_sessions`; decided in
  that phase with the reasons).
- **Measured** with the Phase 2 suite: the missing-information and multi-turn categories
  before and after.

### Phase 4: explainable calculations and audit

- Every engine response carries `calculation_id`, `rules_version`, `engine_version` and
  an explanation `trace`: ordered steps, each with its inputs, output and citation, built
  by the engine itself.
- Audit records get `content_hash` and `prev_hash`. A Postgres trigger blocks `UPDATE` on
  `calculations` (SQLite: tested in application code). A `verify_chain()` function runs
  in an admin endpoint and in tests, including a test that tampers with a row on purpose
  and expects verification to fail.
- Retention keeps a checkpoint so the chain still verifies after deletions.
- **Migration** 0005.

### Phase 5: document intelligence

- `parsing/` becomes a package: `detect.py` (document type from markers), plus
  `form16.py`, `salary_slip.py`, `ais.py` and `form26as.py`, all returning
  `ExtractedField(path, value, page, snippet, confidence, method)`.
- Text is extracted **per page**, so every field cites its page and the snippet it was
  read from.
- **Validation.** Basic ≤ gross; TDS consistent across Form 16, 26AS and AIS (a mismatch
  becomes a warning to the user, never a silent pick); monthly slip × 12 compared with
  the annual figure; implausible magnitudes flagged.
- **Password-protected PDFs.** AIS and 26AS downloads are usually protected. The password
  is used once, in memory, never stored or logged. The password format is checked on the
  official site before we tell users what it is.
- **LLM fallback.** Off by default. When on, it may only *locate* values, and a value is
  kept only if it appears verbatim on the cited page.
- **Confirmation UI.** The page shows each field with its page, snippet and confidence,
  for the user to accept or edit. The ledger keeps the original value and the corrected
  one.
- **Migration** 0006: `document_extractions`. These rows store fields and snippets, never
  the file. Documents are deleted after extraction, as now.
- **Limits stated honestly.** Scanned (image-only) PDFs need OCR, which is out of scope
  on this server. Accuracy is measured on **synthetic** documents built from public
  layouts, because real AIS or 26AS samples with personal data cannot be used.

### Phase 6: MCP server

- `mcp_server/server.py` with the official `mcp` SDK. Its tools are:
  - `calculate_tax`, `compare_regimes`, `suggest_deductions`;
  - `extract_document` (a file path, stdio only);
  - `get_tax_rule` (citation lookup);
  - `tax_summary` (engine figures plus provenance).

  Every tool calls the same `run_tool` or engine functions.
- Typed schemas come from the same `_SPECS`. Every tool returns structured content plus
  a short text summary built from engine values.
- **Tests.** In-process client: list the tools, call each, check that the results equal
  the direct engine output. Schema-snapshot tests catch schema drift.
- **Docs.** Running it with Claude Desktop, MCP Inspector or another client, and the
  security model (local stdio, no network listener).

### Phase 7: admin dashboard, error tracking, security tests

- `/admin`, allowed only for addresses in `ADMIN_EMAILS` and requiring sign-in:
  - requests, error rate and p50/p95 latency by route;
  - model calls, tokens and estimated cost per day;
  - fallback-model usage, guard rejections, tool error rates;
  - the latest eval score;
  - the audit chain status.

  Everything is aggregated by SQL from the Phase 1 tables. It shows no user content.
- **Errors table.** Exception type, a stack trace with locals stripped, request id and
  route. Optional Sentry if a DSN is set; off by default, because it sends data to a
  third party.
- **Security tests.**
  - Every session-scoped route is checked against another user's session (parametrised
    over the route list, so a new route without the check fails).
  - Admin access is refused to non-admins.
  - Uploads: an oversize file, a non-PDF renamed `.pdf`, an encrypted file without a
    password, too many pages.
- **Telemetry retention.** 30 days.

### Phase 8: final evaluation and interview pack

- Rerun the full suite and compare it with the Phase 2 baseline, including the hold-out
  set. Report the numbers as measured, including where things got worse.
- Update the README architecture diagram and write a design-decisions record (one page
  per major decision: context, options, choice, consequences).

### Risks

| Risk | Impact | Mitigation |
|---|---|---|
| Groq free quota: about 150 cases × 2–3 requests × about 5k tokens is roughly 1.5–2M tokens, against a daily allowance of about 200k for the 120b model | A full eval run takes days | Resumable cached runner; run by category; D2 |
| 1 GB RAM | New features cause memory pressure | No new services; check `docker stats` after each deploy; telemetry retention |
| Prompt changes regress other behaviour | Users see worse answers | The eval suite before and after each prompt change; hold-out set |
| Synthetic documents differ from real ones | Accuracy on real files is overstated | Say so in every report; collect consented, redacted samples only if users offer them |
| Migrations on live data | Data loss | Phase 0 first; take a backup before each migration in `deploy.sh`; every migration has a tested downgrade |
| Logging leaks personal data | Privacy breach | Allow-list logging, a redaction test in CI, no prompt or document text stored |
| Scope creep | Nothing finishes | One phase at a time; each is useful on its own |

---

## 6. Files expected to change

| Phase | New | Changed |
|---|---|---|
| 0 | `deploy/backup.sh`, `deploy/restore.sh`, `deploy/RUNBOOK.md` | `deploy/setup-server.sh` (cron), `deploy/DEPLOY.md`, `.github/workflows/ci.yml` (ShellCheck covers the new scripts) |
| 1 | `api/observability.py` (request ids, spans, log redaction), `migrations/versions/0003_telemetry.py`, `tests/test_observability.py`, `tests/test_reliability.py` | `api/main.py` (middleware, `/ready`, lifespan), `api/db.py` (pool settings), `api/tables.py`, `api/uploads.py`, `api/state.py` (lock renewal), `assistant/conversation.py` (loop cap, spans, usage), `compose.yaml`, `compose.prod.yaml`, `Dockerfile` (health check, graceful timeout), `.env.example`, README |
| 2 | `evals/` (`dataset/`, `run.py`, `score.py`, `report.py`, `reports/`), `tests/test_evals.py` | `pyproject.toml` (an `evals` extra: `pyyaml`), CI, README |
| 3 | `assistant/ledger.py`, `engine/sensitivity.py`, migration 0004, tests | `assistant/conversation.py` (prompt), `assistant/tools.py`, `api/chat.py`, `api/main.py`, `api/static/index.html` (provisional badge, sources) |
| 4 | migration 0005, `tests/test_audit.py` | `engine/calculator.py` (trace), `engine/models.py`, `api/db.py`, `api/tables.py`, `api/retention.py`, `api/main.py` |
| 5 | `parsing/detect.py`, `parsing/salary_slip.py`, `parsing/ais.py`, `parsing/form26as.py`, `parsing/model.py`, `parsing/validate.py`, migration 0006, fixtures and tests | `parsing/form16.py`, `api/uploads.py`, `api/chat.py`, `assistant/conversation.py`, `index.html` (confirmation view) |
| 6 | `mcp_server/server.py`, `mcp_server/README.md`, `tests/test_mcp_server.py` | `assistant/tools.py` (new specs), `pyproject.toml` (an `mcp` extra) |
| 7 | `api/admin.py`, `api/static/admin.html`, `tests/test_admin.py`, `tests/test_isolation.py` | `api/main.py`, `api/accounts.py` (admin check), `api/retention.py`, `.env.example` |
| 8 | `docs/decisions/*.md`, the final eval report | README |

---

## 7. Decisions

Decided 2026-12-25:

- **D1: calculate first.** A fast first answer keeps people engaged. Results built on
  assumed values are labelled provisional, and follow-up questions are chosen by the
  engine's sensitivity check (Phase 3).
- **D2: a small paid budget is acceptable** for one complete eval run. Prices are checked
  before any are quoted. Routine runs use the free tier, resumably.
- **D3: no off-server copy for now.** Phase 0 keeps nightly and pre-deploy dumps on the
  server. The gap (losing the server loses the backups) is stated in `deploy/RUNBOOK.md`.

The options as first proposed:

- **D1. Calculate first, or ask first?** The prompt currently calculates as soon as it
  knows the income and treats everything else as zero.
  - **Recommended:** keep calculating early, because users like an instant answer. Label
    the result *provisional*, list exactly what was assumed, and ask only the questions
    the engine's sensitivity check says could change the outcome.
  - The alternative is to refuse to calculate until complete: safer, but slower and more
    annoying.
- **D2. Eval model budget.**
  - **Recommended:** run evals on the free tier over several days (resumable), plus one
    full run on a small paid budget, if you agree to spend one, so a single complete
    report exists.
  - Any price gets checked before I quote it.
- **D3. Off-server backup location.** A backup on the same disk does not survive losing
  the server. Options:
  - DigitalOcean Spaces: paid monthly, simplest.
  - DigitalOcean droplet backups: paid, whole-machine snapshots, not database-aware.
  - A free object-storage tier from another provider.
  - Pulling the dump to your PC on a schedule: free, but only works while your PC is on.

  **Recommended:** nightly dumps on the server now, plus one off-server copy at the
  cheapest option you are comfortable paying for.
