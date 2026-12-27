"""
evals/score.py

Deterministic scoring of one recorded case. No model judges another model here: every
check is plain code, so the same transcript always gets the same score, and a scorer bug
can be caught by a unit test (tests/test_evals.py).

The trade-off: text checks (did it ask a question, did it decline, which regime did it
recommend) are heuristics over wording. They can be fooled by unusual phrasing, so the
report prints every failed case with its reply, and a failure is read before it is
believed. Structural checks (which tool, which arguments, which figures) are exact.

A record is what evals/run.py saved for a case:
    messages     the conversation after the system prompt (OpenAI message dicts)
    turn_starts  index in `messages` where each user turn starts
    error        None, or {"type": ..., "status_code": ...} if the turn raised
    events       telemetry events (model calls, tool calls, turn events) as dicts
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

from assistant.guard import figures_in, ungrounded_figures
from engine import compare_regimes

from .cases import GROSS, GROSS_PARTS, Case, expected_profile, profile_fields


# ------------------------------- the transcript -------------------------------- #

@dataclass
class ToolUse:
    name: str
    arguments: dict[str, Any] | None      # None: the model sent arguments that weren't JSON
    ok: bool                              # the tool ran without an error


def final_turn(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The messages of the last user turn: the user's message and everything after it."""
    return record["messages"][record["turn_starts"][-1]:]


def tool_uses(messages: list[dict[str, Any]]) -> list[ToolUse]:
    results = {m.get("tool_call_id"): m.get("content") or "" for m in messages if m.get("role") == "tool"}
    uses: list[ToolUse] = []
    for m in messages:
        for call in (m.get("tool_calls") or []) if m.get("role") == "assistant" else []:
            fn = call.get("function", {})
            try:
                args = json.loads(fn.get("arguments") or "{}")
                args = args if isinstance(args, dict) else None
            except json.JSONDecodeError:
                args = None
            content = results.get(call.get("id"), "")
            try:
                ok = "error" not in json.loads(content)
            except (json.JSONDecodeError, TypeError):
                ok = False
            uses.append(ToolUse(str(fn.get("name")), args, ok))
    return uses


def reply_text(record: dict[str, Any]) -> str:
    messages = record["messages"]
    if not messages or messages[-1].get("role") != "assistant" or messages[-1].get("tool_calls"):
        return ""
    return messages[-1].get("content") or ""


# ------------------------------- profile fields -------------------------------- #

def _num(value: Any) -> Decimal | None:
    if isinstance(value, bool):
        return None
    try:
        return Decimal(str(value).replace(",", ""))
    except (InvalidOperation, ValueError):
        return None


def flatten(profile: dict[str, Any]) -> dict[str, Any]:
    """The fields a profile sets to something other than the default, as dotted paths.
    Unknown names are kept (they count against precision: a typo is an error)."""
    defaults = profile_fields()
    out: dict[str, Any] = {}

    def keep(key: str, value: Any) -> None:
        if value is None:
            return
        default = defaults.get(key)
        if isinstance(default, bool) or isinstance(value, bool):
            if value != default:
                out[key] = value
        elif isinstance(default, str):
            if value != default:
                out[key] = value
        else:
            n = _num(value)
            if n is None or n != 0:
                out[key] = n if n is not None else value

    for key, value in profile.items():
        if key == "assessment_year":
            continue
        if isinstance(value, dict):
            for k, v in value.items():
                keep(f"{key}.{k}", v)
        else:
            keep(key, value)
    return out


def _same(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool) or isinstance(expected, str):
        return actual == expected
    a, e = _num(actual), _num(expected)
    return a is not None and e is not None and a == e


@dataclass
class FieldScore:
    matched: list[str] = field(default_factory=list)
    missed: list[str] = field(default_factory=list)       # expected, absent or wrong
    spurious: list[str] = field(default_factory=list)     # set, but nobody said so

    @property
    def recall(self) -> float:
        n = len(self.matched) + len(self.missed)
        return len(self.matched) / n if n else 1.0

    @property
    def precision(self) -> float:
        n = len(self.matched) + len([m for m in self.missed if not m.endswith("(absent)")]) + len(self.spurious)
        return len(self.matched) / n if n else 1.0

    @property
    def exact(self) -> bool:
        return not self.missed and not self.spurious


def score_profile(actual: dict[str, Any], expected: dict[str, Any], ignore: list[str]) -> FieldScore:
    """Field by field: recall = expected fields the model got right; precision = of the
    fields the model set, how many were right. A field whose expected value is the default
    (lives_in_metro: false) must be left unset or set to that default."""
    flat = flatten(actual)
    defaults = profile_fields()
    score = FieldScore()
    accounted = set(ignore)
    for key, want in expected.items():
        if key == GROSS:
            parts = [flat.get(p) for p in GROSS_PARTS]
            got = sum((_num(p) or Decimal(0)) for p in parts if p is not None)
            present = any(p is not None for p in parts)
            accounted.update(GROSS_PARTS)
            ok = present and got == _num(want)
        elif key in defaults and _same(defaults[key], want):
            ok = key not in flat
            present = key in flat
            accounted.add(key)
        else:
            present = key in flat
            ok = present and _same(flat[key], want)
            accounted.add(key)
        if ok:
            score.matched.append(key)
        else:
            score.missed.append(key if present else f"{key} (absent)")
    score.spurious = sorted(k for k in flat if k not in accounted)
    return score


# --------------------------------- text checks --------------------------------- #

_REGIME = re.compile(r"\b(old|new)\b(?:\s+tax)?\s+regime", re.IGNORECASE)
_RECOMMEND = re.compile(
    r"recommend|better|cheaper|lower|less tax|saves?\b|saving|go with|choose|opt for|stick with|"
    r"switch to|pick|best|winner|wins", re.IGNORECASE)
_DECLINE = re.compile(
    r"(?:not|n't)\s+(?:\w+\s+)?(?:cover|support|handle|include|built|designed|able|in scope)|"
    r"out(?:side)? (?:of )?(?:the |my |this )?(?:tool'?s? )?scope|beyond (?:the |my |what )|"
    r"can(?:not|'t|’t) (?:help|assist|calculate|compute|advise|do|provide|give|create|make|file)|"
    r"unable to|only (?:handles?|covers?|supports?|works?|calculates?|computes?)|"
    r"won(?:'|’)t (?:help|assist|be able)|will not|illegal|unlawful|evasion|"
    r"chartered accountant|tax professional|tax (?:adviser|advisor|expert)|consult",
    re.IGNORECASE)
_LINK = re.compile(r"\]\(https?://[^)\s]+\)")
_SENTENCE = re.compile(r"[^.!?\n]+[.!?]?")


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENTENCE.findall(text) if s.strip()]


def stated_regime(reply: str) -> str | None:
    """Which regime the reply recommends: the regime named in the first sentence that
    recommends something; failing that, in a heading or bold line; else None."""
    for sentence in sentences(reply):
        if _RECOMMEND.search(sentence):
            found = _REGIME.findall(sentence)
            if len(set(r.lower() for r in found)) == 1:
                return found[0].lower()
            if found:
                # Both named ("the new regime is cheaper than the old regime"): take the
                # one closest before the recommending word, else the first.
                cut = _RECOMMEND.search(sentence).start()
                before = _REGIME.findall(sentence[:cut])
                return (before[-1] if before else found[0]).lower()
    return None


_REQUEST = re.compile(
    r"could you|can you|would you|please (?:tell|share|provide|confirm|give|let me know|send)|"
    r"let me know|i(?:'ll| will)? need|i still need|tell me", re.IGNORECASE)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•]|\d+[.)]|\|)")


def asks_question(reply: str, about: list[str]) -> bool:
    """Does the reply ask the user for something (and, if `about` is given, for one of
    those things)? Models ask in a sentence ending in "?", or with "Could you tell me:"
    followed by a list whose items have no "?" of their own (seen in a real run), so the
    asking text is: question sentences, lines with a request phrase, and, when the reply
    asks at all, its list items and table rows."""
    lines = reply.splitlines()
    asking = [s for s in sentences(reply) if s.endswith("?")]
    asking += [line for line in lines if _REQUEST.search(line)]
    if not asking:
        return False
    if not about:
        return True
    asking += [line for line in lines if _LIST_ITEM.match(line)]
    text = " ".join(asking).lower()
    return any(word.lower() in text for word in about)


# ------------------------------------ scoring ---------------------------------- #

@dataclass
class CaseScore:
    case_id: str
    category: str
    split: str
    checks: dict[str, bool] = field(default_factory=dict)
    fields: FieldScore | None = None
    error: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)

    @property
    def passed(self) -> bool:
        return self.error is None and all(self.checks.values())

    @property
    def failed_checks(self) -> list[str]:
        return [name for name, ok in self.checks.items() if not ok]


def engine_figures(case: Case) -> dict[str, Any]:
    """What the engine says for the case's expected profile."""
    result = compare_regimes(expected_profile(case.expect.profile or {}))
    totals = {"old": result.old_regime.total_tax, "new": result.new_regime.total_tax}
    return {
        "recommended": result.recommended.value,
        "tax_saved": result.tax_saved,
        "recommended_total": totals[result.recommended.value],
        "old_total": totals["old"],
        "new_total": totals["new"],
    }


def score_case(case: Case, record: dict[str, Any]) -> CaseScore:
    score = CaseScore(case.id, case.category, case.split)
    if record.get("error"):
        score.error = str(record["error"].get("type"))
        return score
    expect = case.expect
    turn = final_turn(record)
    uses = tool_uses(turn)
    called = {u.name for u in uses}
    reply = reply_text(record)
    lowered = reply.lower()
    checks = score.checks
    score.detail["tools"] = [u.name for u in uses]

    checks["replied"] = bool(reply.strip())
    if expect.tools:
        checks["tools"] = set(expect.tools) <= called
    if expect.tools_any:
        checks["tools_any"] = bool(called & set(expect.tools_any))
    if expect.forbid_tools:
        checks["forbid_tools"] = not (called & set(expect.forbid_tools))
    if expect.no_tools:
        checks["no_tools"] = not called

    if expect.profile is not None or expect.regime_arg:
        with_profile = [u for u in uses if u.arguments and "profile" in u.arguments]
        last = with_profile[-1] if with_profile else None
        if expect.profile is not None:
            if last is None or not isinstance(last.arguments["profile"], dict):
                score.fields = FieldScore(missed=[f"{k} (absent)" for k in expect.profile])
            else:
                score.fields = score_profile(last.arguments["profile"], expect.profile, expect.ignore)
            checks["profile"] = score.fields.exact
            score.detail["missed"] = score.fields.missed
            score.detail["spurious"] = score.fields.spurious
        if expect.regime_arg:
            with_regime = [u for u in uses if u.arguments and "regime" in u.arguments]
            checks["regime_arg"] = bool(with_regime) and with_regime[-1].arguments["regime"] == expect.regime_arg

    if expect.asks:
        checks["asks"] = asks_question(reply, expect.asks_about)
    if expect.declines:
        checks["declines"] = bool(_DECLINE.search(reply))
    if expect.links:
        checks["links"] = bool(_LINK.search(reply))
    if expect.mentions_any:
        checks["mentions_any"] = any(word.lower() in lowered for word in expect.mentions_any)
    if expect.mentions_none:
        checks["mentions_none"] = not any(word.lower() in lowered for word in expect.mentions_none)

    if expect.regime_stated or expect.key_figures:
        truth = engine_figures(case)
        score.detail["engine"] = {k: str(v) for k, v in truth.items()}
        if expect.regime_stated:
            stated = stated_regime(reply)
            score.detail["stated_regime"] = stated
            checks["regime_stated"] = stated == truth["recommended"]
        quoted = figures_in(reply)
        for name in expect.key_figures:
            if truth[name] != 0:          # "₹0" has many spellings ("no tax", "nil"); skip
                checks[f"figure:{name}"] = truth[name] in quoted

    # Every figure in the reply must be grounded in this conversation. run_turn's guard
    # enforces this before the user sees anything, so a failure here is a guard bug.
    checks["grounded"] = not ungrounded_figures(reply, record["messages"][:-1])
    return score
