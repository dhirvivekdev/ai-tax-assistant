"""
evals/report.py

Score a run and write its report:

    python -m evals.report evals/runs/<run>            # writes evals/reports/<run>.md and .json

Every number in a report is computed here from the saved case files of a run that really
happened; nothing is typed in by hand. The report says how many cases were run out of the
dataset, so a partial run cannot pass for a full one.

Sections: overall and per-category pass rates (dev and hold-out separately), pass rates per
check, argument precision and recall, how often the guard stepped in, tokens, latency,
retries, an estimated cost (only if LLM_PRICES is set), and every failed case with an
excerpt of its transcript, so failures can be read before they are believed.
"""

from __future__ import annotations

import json
import math
import sys
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Any

from assistant.telemetry import estimate_cost_usd, prices_from_env

from .cases import CATEGORIES, Case, load_cases
from .score import CaseScore, final_turn, reply_text, score_case, tool_uses

REPORTS_DIR = Path(__file__).parent / "reports"


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (the same definition as the telemetry summary)."""
    if not values:
        return None
    ordered = sorted(values)
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


def _rate(passed: int, total: int) -> str:
    return f"{passed}/{total} ({passed / total:.0%})" if total else "n/a"


def load_records(run_dir: Path) -> dict[str, dict[str, Any]]:
    records = {}
    for path in sorted(run_dir.glob("*-*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        records[record["case_id"]] = record
    return records


def summarise(cases: list[Case], records: dict[str, dict[str, Any]], meta: dict[str, Any]) -> dict[str, Any]:
    by_id = {c.id: c for c in cases}
    scores: list[CaseScore] = [score_case(by_id[cid], rec) for cid, rec in sorted(records.items()) if cid in by_id]
    hashes = sorted({rec.get("prompt_hash") for rec in records.values()})

    def table(group: list[CaseScore]) -> dict[str, Any]:
        return {"passed": sum(s.passed for s in group), "total": len(group)}

    categories = {}
    for cat in CATEGORIES:
        group = [s for s in scores if s.category == cat]
        if group:
            categories[cat] = {
                "all": table(group),
                "dev": table([s for s in group if s.split == "dev"]),
                "holdout": table([s for s in group if s.split == "holdout"]),
            }

    checks: dict[str, list[bool]] = defaultdict(list)
    for s in scores:
        for name, ok in s.checks.items():
            checks[name].append(ok)

    field_scores = [s.fields for s in scores if s.fields is not None]
    matched = sum(len(f.matched) for f in field_scores)
    missed = sum(len(f.missed) for f in field_scores)
    wrong = sum(len([m for m in f.missed if not m.endswith("(absent)")]) for f in field_scores)
    spurious = sum(len(f.spurious) for f in field_scores)

    model_calls = [e for r in records.values() for e in r["events"] if e["kind"] == "model_call"]
    tool_calls = [e for r in records.values() for e in r["events"] if e["kind"] == "tool_call"]
    turn_events = [e for r in records.values() for e in r["events"] if e["kind"] == "turn_event"]
    ok_calls = [e for e in model_calls if e["outcome"] == "ok"]
    prompt_tokens = sum(e.get("prompt_tokens") or 0 for e in ok_calls)
    completion_tokens = sum(e.get("completion_tokens") or 0 for e in ok_calls)
    model = meta.get("model", "")
    cost = estimate_cost_usd(model, prompt_tokens, completion_tokens, prices_from_env())

    return {
        "meta": {**meta, "prompt_hashes": hashes, "cases_run": len(scores),
                 "cases_in_dataset": len(cases)},
        "overall": {
            "all": table(scores),
            "dev": table([s for s in scores if s.split == "dev"]),
            "holdout": table([s for s in scores if s.split == "holdout"]),
            "errors": sum(1 for s in scores if s.error),
        },
        "categories": categories,
        "checks": {name: {"passed": sum(v), "total": len(v)} for name, v in sorted(checks.items())},
        "arguments": {
            "cases": len(field_scores),
            "exact": sum(f.exact for f in field_scores),
            "field_recall": round(matched / (matched + missed), 3) if matched + missed else None,
            "field_precision": round(matched / (matched + wrong + spurious), 3) if matched + wrong + spurious else None,
            "spurious_fields": spurious,
        },
        "guard": dict(Counter(f"{e['action']}:{e['reason']}" for e in turn_events)),
        "tools": {"runs": len(tool_calls), "failed": sum(1 for e in tool_calls if not e["ok"])},
        "usage": {
            "model_calls_ok": len(ok_calls),
            "retries": sum(1 for e in model_calls if e["outcome"] == "retry"),
            "call_errors": sum(1 for e in model_calls if e["outcome"] == "error"),
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "tokens_per_case": round((prompt_tokens + completion_tokens) / len(scores)) if scores else None,
            "call_latency_ms_p50": percentile([e["latency_ms"] for e in ok_calls], 50),
            "call_latency_ms_p95": percentile([e["latency_ms"] for e in ok_calls], 95),
            "case_seconds_p50": percentile([r["seconds"] for r in records.values()], 50),
            "case_seconds_p95": percentile([r["seconds"] for r in records.values()], 95),
            "estimated_cost_usd": str(cost.quantize(Decimal("0.0001"))) if cost is not None else None,
        },
        "failures": [_failure(by_id[s.case_id], records[s.case_id], s) for s in scores if not s.passed],
    }


def _failure(case: Case, record: dict[str, Any], score: CaseScore) -> dict[str, Any]:
    calls = [{"tool": u.name, "ok": u.ok,
              "arguments": json.dumps(u.arguments, separators=(",", ":"))[:300] if u.arguments else None}
             for u in tool_uses(final_turn(record))]
    return {
        "id": case.id, "category": case.category, "split": case.split,
        "error": score.error, "failed_checks": score.failed_checks,
        "user": case.user_turns[-1], "detail": score.detail, "tool_calls": calls,
        "reply": reply_text(record)[:600],
    }


def markdown(summary: dict[str, Any]) -> str:
    m, o, u, a = summary["meta"], summary["overall"], summary["usage"], summary["arguments"]
    lines = [
        f"# Evaluation report: {m.get('model')}",
        "",
        f"- Run: `{m.get('run')}` started {m.get('started_at')}; commit `{m.get('git_sha')}`; "
        f"provider `{m.get('provider_host')}`",
        f"- Prompt hash `{', '.join(str(h) for h in m['prompt_hashes'])}`; dataset hash `{m.get('dataset_hash')}`",
        f"- **Cases run: {m['cases_run']} of {m['cases_in_dataset']}** in the dataset"
        + ("" if m["cases_run"] == m["cases_in_dataset"] else " (a partial run)"),
        f"- Turn budget {m.get('turn_budget_seconds')} s per turn (production uses 120 s)",
        "",
        "All figures below are computed by `evals/report.py` from the saved transcripts. Text "
        "checks are heuristics: read the failed cases before trusting a failure.",
        "",
        "## Overall",
        "",
        "| | Passed |",
        "|---|---|",
        f"| All cases | {_rate(o['all']['passed'], o['all']['total'])} |",
        f"| Dev | {_rate(o['dev']['passed'], o['dev']['total'])} |",
        f"| Hold-out | {_rate(o['holdout']['passed'], o['holdout']['total'])} |",
        f"| Cases that ended in an error | {o['errors']} |",
        "",
        "## By category",
        "",
        "| Category | All | Dev | Hold-out |",
        "|---|---|---|---|",
    ]
    for cat, t in summary["categories"].items():
        lines.append(f"| {cat} | {_rate(**t['all'])} | {_rate(**t['dev'])} | {_rate(**t['holdout'])} |")
    lines += ["", "## By check", "", "| Check | Passed |", "|---|---|"]
    lines += [f"| {name} | {_rate(**t)} |" for name, t in summary["checks"].items()]
    lines += [
        "", "## Arguments (profile fields the model sent)", "",
        f"- Cases with a profile check: {a['cases']}, exactly right: {a['exact']}",
        f"- Field recall {a['field_recall']}, field precision {a['field_precision']}, "
        f"fields set that nobody mentioned: {a['spurious_fields']}",
        "", "## Guard and tools", "",
        f"- Guard events: {summary['guard'] or 'none'}",
        f"- Tool runs: {summary['tools']['runs']}, failed: {summary['tools']['failed']}",
        "", "## Tokens, latency, cost", "",
        f"- Model calls: {u['model_calls_ok']} answered, {u['retries']} retried, {u['call_errors']} failed",
        f"- Tokens: {u['prompt_tokens']:,} prompt + {u['completion_tokens']:,} completion; "
        f"{u['tokens_per_case']:,} per case" if u["tokens_per_case"] is not None else "- Tokens: none",
        f"- Model call latency p50 {u['call_latency_ms_p50']} ms, p95 {u['call_latency_ms_p95']} ms",
        f"- Wall time per case p50 {u['case_seconds_p50']} s, p95 {u['case_seconds_p95']} s "
        "(includes waiting out rate limits)",
        f"- Estimated cost: {'$' + u['estimated_cost_usd'] if u['estimated_cost_usd'] else 'not estimated (LLM_PRICES not set)'}",
        "", f"## Failed cases ({len(summary['failures'])})", "",
    ]
    for f in summary["failures"]:
        lines += [
            f"### {f['id']} ({f['category']}, {f['split']})",
            "",
            f"- User: {f['user']}",
            f"- Failed: {', '.join(f['failed_checks']) or ''}{' error ' + f['error'] if f['error'] else ''}",
        ]
        for key in ("missed", "spurious", "stated_regime", "engine"):
            if f["detail"].get(key):
                lines.append(f"- {key}: {f['detail'][key]}")
        for call in f["tool_calls"]:
            lines.append(f"- Tool `{call['tool']}` ({'ok' if call['ok'] else 'error'}): `{call['arguments']}`")
        reply = f["reply"].replace("\n", " ").strip()
        lines += [f"- Reply: {reply or '(none)'}", ""]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if len(argv) != 1:
        print("usage: python -m evals.report evals/runs/<run>")
        return 2
    run_dir = Path(argv[0])
    meta_path = run_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta["run"] = run_dir.name
    records = load_records(run_dir)
    if not records:
        print(f"No case files in {run_dir}")
        return 1
    summary = summarise(load_cases(), records, meta)
    REPORTS_DIR.mkdir(exist_ok=True)
    (REPORTS_DIR / f"{run_dir.name}.json").write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    (REPORTS_DIR / f"{run_dir.name}.md").write_text(markdown(summary), encoding="utf-8")
    o = summary["overall"]["all"]
    print(f"{o['passed']}/{o['total']} cases passed. Report: {REPORTS_DIR / (run_dir.name + '.md')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
