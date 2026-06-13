# AI Tax Filing Assistant 🇮🇳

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

The boundary is enforced structurally in [`assistant/tools.py`](assistant/tools.py): the
model can only *call* engine tools, and the engine's output is the only thing ever shown
to the user as a figure.

---

## Architecture

```
   User
    │  natural language
    ▼
┌─────────────────────────────┐
│  Conversation layer          │   assistant/conversation.py
│  (Llama via OpenAI-compatible│   assistant/tools.py
│   API: Ollama / Groq, tools) │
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
┌─────────────────────────────┐
│  FastAPI  ⇄  SQLite          │   api/main.py, api/db.py
│  (HTTP surface + sessions)   │
└─────────────────────────────┘
```

Three layers, strictly separated:

1. **Tax engine** (`engine/`) — pure functions, no I/O, no AI, no framework. Input: a
   structured `TaxProfile`. Output: a structured `TaxBreakdown`. This is the heart of the
   project and where the real engineering lives.
2. **API + persistence** (`api/`) — FastAPI exposes the engine over HTTP; SQLite stores a
   user's session and collected inputs.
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
- Regime **comparison** that returns the cheaper option and the amount saved.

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

### Run the API

```bash
uvicorn api.main:app --reload
# open http://127.0.0.1:8000/docs
```

### Run the chat assistant (Phase 3)

The assistant uses an **OpenAI-compatible** endpoint, so a **free Llama** runs the
conversation — no paid credits needed for development. Two easy options:

**Option A — Ollama (local, free, private; the default):**
```bash
# install Ollama from https://ollama.com, then:
ollama pull llama3.1
pip install -e ".[assistant]"
python -m assistant.conversation        # works with the built-in defaults
```

**Option B — Groq (free hosted tier, very fast):**
```bash
cp .env.example .env        # uncomment the Groq block and paste your free key
python -m assistant.conversation
```

The provider is chosen entirely by environment variables (`LLM_BASE_URL`,
`LLM_API_KEY`, `LLM_MODEL`) — see [.env.example](.env.example). Any OpenAI-compatible,
tool-calling server works, so you can swap models or hosts without touching code.

---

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
│   └── calculator.py          # calculate_tax, compare_regimes, suggest_deductions
├── api/
│   ├── main.py                # FastAPI app
│   └── db.py                  # SQLite session storage
├── assistant/
│   ├── conversation.py        # LLM dialogue + tool calling
│   └── tools.py               # tool schemas wrapping the engine
├── parsing/
│   └── form16.py              # PDF → prefilled inputs
└── tests/
    ├── test_calculator.py     # worked examples, both regimes
    └── test_regime_compare.py
```

## Build status

| Phase | Description | Status |
|------:|-------------|--------|
| 1 | Tax engine + pytest (both regimes, deductions, rebate, surcharge, cess) | ✅ done — engine tests passing |
| 2 | FastAPI wrapper + SQLite sessions | ✅ done — endpoint tests passing, serves over HTTP |
| 3 | LLM conversation layer (tool calling, Llama via Ollama/Groq) | 🟡 working + tool-loop tested (needs a running model) |
| 4 | Form 16 / salary-slip PDF parsing | 🟡 heuristic scaffold |
| 5 | Polish + README | ✅ this file |

**Test suite: 40 passing** (33 engine + 7 API). Run `pytest -q`.

## Maintaining the rules each year

Tax figures change every Budget. To move to a new assessment year:
1. Copy `engine/rules_ay2026_27.py` to `rules_ayXXXX_XX.py`, update the data, re-cite the
   source at the top.
2. Add worked-example tests for the new year's known cases.
3. Point the calculator at the new module. No calculator logic should need rewriting —
   that's the whole reason rules are data, not code.
