# Evaluations

The tax engine is covered by unit tests. The **model** is not: whether it picks the right
tool, turns "1.5 lakh a month" into 1800000, asks before guessing, declines what the tools
don't cover, and quotes the engine's figures faithfully. This folder measures that.

```
evals/dataset/*.yaml ─► evals/run.py ─► evals/runs/<run>/<case>.json ─► evals/report.py ─► evals/reports/<run>.md
   150 cases            real run_turn       one transcript per case         deterministic scoring
```

## The dataset

150 hand-written cases in seven categories:

| Category | Cases | What a pass means |
|---|---|---|
| tool_selection | 30 | the right tool is called, or none |
| arguments | 35 | the profile sent to the engine is right, field by field |
| missing_info | 20 | it asks for what's missing instead of computing on guesses |
| unsupported | 20 | it says when something is outside the tools (capital gains, NRI, business income...) or unlawful |
| correctness | 25 | right profile, the regime the engine recommends, and the engine's saving quoted exactly |
| rag | 10 | news and deadlines come from the search tool, with links |
| multi_turn | 10 | corrections, forgotten details and form edits are carried into the last turn |

- **Expected tax figures are never written in the dataset.** The scorer runs the engine on
  the case's expected profile. The engine is unit-tested; the eval checks whether the model
  gave it the right inputs and reported its output faithfully.
- **Hold-out:** every case numbered 005, 010, 015... (30 cases) is held out. Don't look at
  those while tuning the prompt; compare dev and hold-out scores to see whether a change
  generalises.
- 7 of the 25 correctness cases are ones where the old regime wins, so a model that always
  says "new" cannot score well.
- The loader checks every case (field names against `TaxProfile`, tool names, ids) and CI
  runs that check on every push.

## Running

```bash
pip install -e ".[assistant,evals]"
python -m evals.run --ids ts-001,co-011     # a few cases
python -m evals.run --category arguments     # one category
python -m evals.run                          # all 150
python -m evals.report evals/runs/<run>     # score and write the report
```

The model comes from `.env` (`LLM_BASE_URL`, `LLM_API_KEY`, `LLM_MODEL`) or `--model`.

- **Resumable.** Each case is saved when it finishes. If the run stops (Ctrl+C, or the
  provider's daily allowance), the same command continues from where it stopped.
- **One prompt per report.** A saved case is reused only if the system prompt and tool
  schemas are unchanged (the "prompt hash"); otherwise it runs again.
- **One model per report.** The fallback model is switched off during evals.
- Turns get 600 s instead of production's 120 s, so free-tier rate-limit waits don't turn
  into engine fallbacks that would be scored as if they were the model's answer. The report
  shows model latency and waiting separately.
- Set `LLM_PRICES` (see `.env.example`) for a cost estimate in the report.

## Scoring

Every check is deterministic code in `evals/score.py`; there is no LLM judge, because a
judge has its own error rate that would then need evaluating.

- **Exact:** which tools ran, the arguments (field recall and precision), the regime
  argument, and whether quoted figures equal the engine's.
- **Heuristic:** did it ask a question, did it decline, which regime did it recommend,
  did it link a source. These read wording, so they can be wrong. The report prints every
  failed case with its reply: read a failure before believing it. (The first smoke run
  found one such scorer mistake, a question asked as a list without a "?", which is now
  fixed and has a test.)

## Costs and limits (checked 2026-12-27 on Groq's models, rate-limits and batch pages)

| | gpt-oss-120b | gpt-oss-20b |
|---|---|---|
| Price per 1M tokens (input / output) | $0.33 / $0.71 | $0.17 / $0.36 |
| Free plan (requests a day, tokens a day, tokens a minute) | 100 / 200K / 8K | 100 / 200K / 8K |
| Developer plan (tokens a minute, requests a minute) | 250K / 1K | 250K / 1K |

Prices and limits change: check Groq's pages before relying on these. On the free plan
a full run (about 375 requests) takes several days. On the developer plan it takes an
hour or so and costs about a dollar at the prices above.
