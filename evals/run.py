"""
evals/run.py

Run the evaluation cases against a real model, through the real conversation loop
(assistant.conversation.run_turn: same prompt, tools, guard and retries as production).

    python -m evals.run                          # every case, model from .env (LLM_MODEL)
    python -m evals.run --category rag           # one category
    python -m evals.run --ids ar-001,ar-002      # chosen cases
    python -m evals.run --split holdout          # dev, holdout or all (default)
    python -m evals.run --run 20261227-gpt-oss-120b-abc1234   # resume / add to a run

Each case's transcript is saved to evals/runs/<run>/<case id>.json as soon as it finishes,
so a run can stop at any point (Ctrl+C, the provider's daily allowance running out) and the
same command picks up where it stopped. That matters on a free tier: about 150 cases at
2-3 model calls each is more tokens than one day's allowance.

A saved case is reused only if it was produced with the same prompt and tools (the
"prompt hash"). Change the system prompt and every case runs again, so a report never
mixes answers from two prompts.

Then score and write the report:   python -m evals.report evals/runs/<run>

Nothing here writes to the app's database: telemetry is collected per case in memory and
saved in the case file (tokens, latency, retries, guard corrections).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from assistant import telemetry
from assistant.conversation import (
    SYSTEM_PROMPT,
    _client,
    _config,
    form_update_message,
    is_daily_limit,
    load_env_file,
    new_conversation,
    run_turn,
)
from assistant.tools import OPENAI_TOOL_SCHEMAS

from .cases import Case, FormUpdate, dataset_hash, load_cases

RUNS_DIR = Path(__file__).parent / "runs"
# Free tiers allow only a few thousand tokens a minute, so a case can spend most of its
# time waiting out rate limits. The production budget (120 s) would then cut cases short
# and score the engine fallback instead of the model. Evals measure answers, not
# patience, so they get more time; the report shows the waiting separately.
EVAL_TURN_BUDGET_SECONDS = 600


class DailyLimitReached(Exception):
    """The model's daily allowance ran out. The run stops; rerun later to resume."""


def prompt_hash() -> str:
    """Fingerprint of everything the model is told: system prompt plus tool schemas."""
    blob = SYSTEM_PROMPT + json.dumps(OPENAI_TOOL_SCHEMAS, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:12]


def git_sha() -> str:
    try:
        sha = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True,
                             text=True, check=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def default_run_name(model: str) -> str:
    slug = re.sub(r"[^a-z0-9.]+", "-", model.lower().split("/")[-1]).strip("-")
    return f"{datetime.now():%Y%m%d}-{slug}-{git_sha().split('-')[0]}"


def run_case(case: Case, client: Any, model: str, *, budget_seconds: float = EVAL_TURN_BUDGET_SECONDS,
             clock: Callable[[], float] = time.monotonic) -> dict[str, Any]:
    """Play the case's turns through run_turn and return the record to save."""
    messages = new_conversation()
    turn_starts: list[int] = []
    error: dict[str, Any] | None = None
    started = clock()
    token = telemetry.purpose.set("eval")
    try:
        with telemetry.capture() as events:
            for turn in case.turns:
                if isinstance(turn, FormUpdate):
                    messages.append(form_update_message(turn.form))
                    continue
                turn_starts.append(len(messages) - 1)     # index after the system prompt
                messages.append({"role": "user", "content": turn})
                try:
                    # No fallback models: a report is about ONE model. on_tool is not
                    # needed: the transcript itself records every call and result.
                    messages = run_turn(messages, client=client, model=model, fallback_models=[],
                                        budget_seconds=budget_seconds)
                except Exception as exc:
                    if is_daily_limit(exc):
                        raise DailyLimitReached(str(exc)[:200]) from exc
                    error = {"type": type(exc).__name__, "status_code": getattr(exc, "status_code", None)}
                    break
    finally:
        telemetry.purpose.reset(token)
    return {
        "case_id": case.id,
        "model": model,
        "prompt_hash": prompt_hash(),
        "finished_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "seconds": round(clock() - started, 2),
        "messages": [_plain(m) for m in messages[1:]],          # without the system prompt
        "turn_starts": turn_starts,
        "error": error,
        "events": [telemetry.as_dict(e) for e in events],
    }


def _plain(message: Any) -> dict[str, Any]:
    """Messages are dicts already (run_turn stores _for_history copies); keep only JSON."""
    return json.loads(json.dumps(message, default=str))


def is_done(path: Path, current_hash: str) -> bool:
    if not path.exists():
        return False
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return False
    return record.get("prompt_hash") == current_hash


def write_meta(run_dir: Path, model: str, base_url: str) -> None:
    meta_path = run_dir / "meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.exists() else {}
    meta.setdefault("started_at", datetime.now(timezone.utc).isoformat(timespec="seconds"))
    meta.update({
        "model": model,
        # The host only: never the key, and never a full URL that might carry one.
        "provider_host": re.sub(r"^https?://([^/]+).*$", r"\1", base_url),
        "git_sha": git_sha(),
        "prompt_hash": prompt_hash(),
        "dataset_hash": dataset_hash(),
        "turn_budget_seconds": EVAL_TURN_BUDGET_SECONDS,
    })
    meta_path.write_text(json.dumps(meta, indent=2), encoding="utf-8")


def select(cases: list[Case], category: str | None, split: str, ids: str | None) -> list[Case]:
    chosen = [c for c in cases if (category is None or c.category == category)
              and (split == "all" or c.split == split)]
    if ids:
        wanted = {i.strip() for i in ids.split(",") if i.strip()}
        chosen = [c for c in chosen if c.id in wanted]
    return chosen


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the evaluation cases against a model.")
    parser.add_argument("--model", help="model name (default: LLM_MODEL from the environment)")
    parser.add_argument("--run", help="run name under evals/runs/ (default: date-model-commit)")
    parser.add_argument("--category")
    parser.add_argument("--split", choices=["dev", "holdout", "all"], default="all")
    parser.add_argument("--ids", help="comma-separated case ids")
    parser.add_argument("--limit", type=int, help="stop after this many new cases")
    parser.add_argument("--pause", type=float, default=0.0, help="seconds to wait between cases")
    args = parser.parse_args(argv)

    load_env_file()
    base_url, _, env_model = _config()
    model = args.model or env_model
    cases = select(load_cases(), args.category, args.split, args.ids)
    run_dir = RUNS_DIR / (args.run or default_run_name(model))
    run_dir.mkdir(parents=True, exist_ok=True)
    write_meta(run_dir, model, base_url)
    current = prompt_hash()
    todo = [c for c in cases if not is_done(run_dir / f"{c.id}.json", current)]
    if args.limit is not None:
        todo = todo[: args.limit]
    print(f"run {run_dir.name}: {len(cases) - len(todo)} of {len(cases)} cases already done, "
          f"{len(todo)} to run with {model}")

    client = _client()
    for n, case in enumerate(todo, 1):
        try:
            record = run_case(case, client, model)
        except DailyLimitReached:
            print(f"\nStopped: {model} has used its daily allowance. Run the same command "
                  "again later to continue from here.")
            return 3
        except KeyboardInterrupt:
            print("\nStopped. Finished cases are saved; run the same command to continue.")
            return 130
        (run_dir / f"{case.id}.json").write_text(json.dumps(record, indent=1), encoding="utf-8")
        status = "error " + record["error"]["type"] if record["error"] else "ok"
        print(f"[{n}/{len(todo)}] {case.id} {status} ({record['seconds']} s)", flush=True)
        if args.pause and n < len(todo):
            time.sleep(args.pause)
    print(f"\nDone. Score it with:  python -m evals.report {run_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
