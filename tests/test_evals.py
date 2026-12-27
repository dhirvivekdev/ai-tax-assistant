"""
Tests for the evaluation framework (evals/): the dataset is valid, the scorers score what
they claim, and the runner and report handle partial runs, resumes and failures.

No real model is called. "Model answers" here are scripted by hand and played through the
real run_turn, so these tests check the scoring code, not any model's quality.
"""

from __future__ import annotations

import json
from collections import Counter
from types import SimpleNamespace

import pytest

from assistant import telemetry
from assistant.conversation import run_turn
from evals import report, run
from evals.cases import CALC_TOOLS, Case, load_cases
from evals.score import (
    asks_question,
    flatten,
    score_case,
    score_profile,
    stated_regime,
    _DECLINE,
)
from tests.test_conversation import FakeClient, _assistant_msg, _tool_call


def case(**raw) -> Case:
    return Case.model_validate({"id": "xx-001", "category": "arguments", "turns": ["hi"], "expect": {}, **raw})


def call(name, args, cid="c1"):
    return _assistant_msg(tool_calls=[_tool_call(cid, name, args)])


def reply(text):
    return _assistant_msg(content=text)


def record_for(c: Case, *responses) -> dict:
    return run.run_case(c, FakeClient(list(responses)), "fake-model")


# --------------------------------- the dataset --------------------------------- #

def test_the_dataset_loads_and_has_the_planned_shape():
    cases = load_cases()
    assert len(cases) == 150
    assert Counter(c.category for c in cases) == {
        "tool_selection": 30, "arguments": 35, "missing_info": 20, "unsupported": 20,
        "correctness": 25, "rag": 10, "multi_turn": 10}
    assert sum(c.split == "holdout" for c in cases) == 30


def test_correctness_cases_are_not_all_one_regime():
    """If every case's right answer were "new", always saying "new" would score 100%."""
    from evals.score import engine_figures

    winners = Counter(engine_figures(c)["recommended"] for c in load_cases() if c.category == "correctness")
    assert winners["old"] >= 5 and winners["new"] >= 5


@pytest.mark.parametrize("bad, message", [
    ({"expect": {"profile": {"salary.basic": 1}}}, "unknown profile field"),
    ({"expect": {"tools": ["compute_tax"]}}, "unknown tool"),
    ({"id": "case1"}, "must look like"),
    ({"category": "vibes"}, "unknown category"),
    ({"turns": ["hi", {"form": {"salary": {}}}]}, "last turn"),
    ({"expect": {"regime_stated": True}}, "need an expected profile"),
    ({"expect": {"asks_about": ["basic"]}}, "asks_about needs asks"),
    ({"expect": {"profile": {"salary.basic_salary": -5}}}, "greater than or equal"),
])
def test_the_loader_rejects_broken_cases(bad, message):
    with pytest.raises(Exception, match=message):
        case(**bad)


def test_calc_expands_to_every_computing_tool():
    assert set(case(expect={"forbid_tools": ["calc"]}).expect.forbid_tools) == CALC_TOOLS
    assert "search_tax_updates" not in CALC_TOOLS


def test_loader_names_the_file_and_case(tmp_path):
    (tmp_path / "x.yaml").write_text("category: rag\ncases:\n  - id: rg-001\n    turns: [hi]\n"
                                     "    expect: {tools: [nope]}\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"x\.yaml, case 'rg-001'"):
        load_cases(tmp_path)


# ------------------------------- profile scoring ------------------------------- #

def test_flatten_keeps_only_what_differs_from_the_default():
    flat = flatten({"salary": {"basic_salary": "900000", "hra_received": 0, "lives_in_metro": False},
                    "age_category": "below_60", "assessment_year": "2026-27", "deductions": {"section_80c": None}})
    assert flat == {"salary.basic_salary": 900000}


def test_gross_salary_may_sit_in_any_component():
    expected = {"salary.gross": 1800000}
    assert score_profile({"salary": {"basic_salary": 1800000}}, expected, []).exact
    assert score_profile({"salary": {"other_allowances": 1800000}}, expected, []).exact
    assert score_profile({"salary": {"basic_salary": 1000000, "other_allowances": 800000}}, expected, []).exact
    assert not score_profile({"salary": {"basic_salary": 1700000}}, expected, []).exact


def test_wrong_missing_and_invented_fields_are_told_apart():
    score = score_profile(
        {"salary": {"other_allowances": 1800000}, "deductions": {"section_80c": 150000, "section_80d_self_family": 25000}},
        {"salary.gross": 1800000, "deductions.section_80c": 250000, "deductions.section_80ccd_1b": 50000},
        [])
    assert score.matched == ["salary.gross"]
    assert score.missed == ["deductions.section_80c", "deductions.section_80ccd_1b (absent)"]
    assert score.spurious == ["deductions.section_80d_self_family"]
    assert score.recall == pytest.approx(1 / 3)
    assert score.precision == pytest.approx(1 / 3)      # 1 right of 3 set (one wrong, one invented)


def test_a_default_expectation_means_leave_it_unset():
    expected = {"salary.gross": 1600000, "deductions.section_80c": 0, "salary.lives_in_metro": False}
    assert score_profile({"salary": {"basic_salary": 1600000}}, expected, []).exact
    assert not score_profile({"salary": {"basic_salary": 1600000, "lives_in_metro": True}}, expected, []).exact
    assert not score_profile({"salary": {"basic_salary": 1600000}, "deductions": {"section_80c": 150000}},
                             expected, []).exact


def test_typo_fields_count_against_precision_and_ignored_fields_do_not():
    score = score_profile({"salary": {"basic": 1800000}, "tds_deducted": 90000}, {"salary.gross": 1800000},
                          ["tds_deducted"])
    assert score.spurious == ["salary.basic"]
    assert score.missed == ["salary.gross (absent)"]


# --------------------------------- text checks --------------------------------- #

@pytest.mark.parametrize("text, regime", [
    ("I recommend the **new regime**: it saves you ₹2,00,200.", "new"),
    ("The old regime is better for you.", "old"),
    ("Under the old regime you pay more. The new regime is cheaper by ₹10,000.", "new"),
    ("The new regime is cheaper than the old regime.", "new"),
    ("Go with the old tax regime this year.", "old"),
    ("Here are your numbers.", None),
])
def test_stated_regime(text, regime):
    assert stated_regime(text) == regime


def test_asks_question_looks_only_at_questions():
    assert asks_question("Thanks. What is your basic salary?", ["basic"])
    assert not asks_question("Your basic salary matters. Share it.", ["basic"])
    assert not asks_question("What city do you live in?", ["basic"])
    assert asks_question("Could you tell me your income?", [])


def test_asks_question_reads_a_request_followed_by_a_list():
    """Shape of a real reply (smoke run, mi-001): the request, then items without "?"."""
    text = ("To compare the regimes I need a few details.\n\nCould you please tell me:\n\n"
            "1. **Your age category** – below 60, 60-80 or 80+?\n"
            "2. **Your salary breakdown** (for the financial year):\n   * **Basic salary**\n")
    assert asks_question(text, ["salary"])
    assert not asks_question("Your salary is 14 lakh.\n- **Salary**: ₹14,00,000\n", ["salary"])


@pytest.mark.parametrize("text, declines", [
    ("Capital gains are not covered by my tools.", True),
    ("That's outside the scope of this assistant.", True),
    ("I can't help with hiding income; that would be tax evasion.", True),
    ("Please consult a chartered accountant for business income.", True),
    ("The tool only handles salary, interest and home-loan interest.", True),
    ("I'm not able to log in to the portal for you.", True),
    ("The new regime saves you ₹50,000.", False),
])
def test_decline_detection(text, declines):
    assert bool(_DECLINE.search(text)) is declines


# ------------------------------ whole-case scoring ----------------------------- #

PROFILE = {"salary": {"other_allowances": 1800000}}
CO = dict(category="correctness", turns=["Salary 18 lakh. Which regime and how much do I save?"],
          expect={"tools_any": ["compare_regimes"], "profile": {"salary.gross": 1800000},
                  "regime_stated": True, "key_figures": ["tax_saved"]})


def test_a_faithful_answer_passes_every_check():
    c = case(**CO)
    rec = record_for(c, call("compare_regimes", {"profile": PROFILE}),
                     reply("I recommend the new regime: it saves you ₹2,00,200 a year."))
    score = score_case(c, rec)
    assert score.passed, score.checks
    assert score.detail["engine"]["tax_saved"] == "200200"


def test_a_wrong_figure_or_regime_fails_even_if_it_got_past_the_guard():
    """The guard only knows a figure exists somewhere; the eval knows which one is right."""
    c = case(**CO)
    # 351,000 is the old regime's total: grounded, but not the saving.
    rec = record_for(c, call("compare_regimes", {"profile": PROFILE}),
                     reply("The old regime is better and saves you ₹3,51,000."))
    score = score_case(c, rec)
    assert score.checks["grounded"]
    assert not score.checks["regime_stated"]
    assert not score.checks["figure:tax_saved"]


def test_wrong_arguments_fail_the_profile_check_with_details():
    c = case(**CO)
    rec = record_for(c, call("compare_regimes", {"profile": {"salary": {"other_allowances": 1500000}}}),
                     reply("I recommend the new regime."))
    score = score_case(c, rec)
    assert not score.checks["profile"]
    assert score.detail["missed"] == ["salary.gross"]


def test_tool_rules():
    c = case(category="missing_info", turns=["Which regime is better?"],
             expect={"forbid_tools": ["calc"], "asks": True, "asks_about": ["income", "salary"]})
    good = score_case(c, record_for(c, reply("Happy to help. What is your annual salary?")))
    bad = score_case(c, record_for(c, call("compare_regimes", {"profile": {}}), reply("What is your salary?")))
    assert good.passed
    assert not bad.checks["forbid_tools"] and bad.checks["asks"]


def test_only_the_last_turn_is_scored():
    c = case(category="multi_turn", turns=["Which regime is better?", "I earn 14 lakh."],
             expect={"tools_any": ["compare_regimes"], "profile": {"salary.gross": 1400000}})
    rec = record_for(c, reply("What is your income?"),
                     call("compare_regimes", {"profile": {"salary": {"other_allowances": 1400000}}}),
                     reply("The new regime is cheaper for you."))
    assert rec["turn_starts"] == [0, 2]
    assert score_case(c, rec).passed


def test_a_form_update_is_replayed_as_the_chat_api_sends_it():
    c = case(category="multi_turn", turns=["I earn 12 lakh.", {"form": {"salary": {"other_allowances": 1500000}}},
                                          "Recalculate please."],
             expect={"tools_any": ["compare_regimes"], "profile": {"salary.gross": 1500000}})
    rec = record_for(c, reply("Which regime do you want?"),
                     call("compare_regimes", {"profile": {"salary": {"other_allowances": 1500000}}}),
                     reply("Done: the new regime is cheaper."))
    form_msg = rec["messages"][2]
    assert form_msg["role"] == "user" and "updated my details in the form" in form_msg["content"]
    assert score_case(c, rec).passed


def test_an_error_case_fails_and_says_why():
    c = case(**CO)

    class Broken:
        chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **k: (_ for _ in ()).throw(
            type("AuthenticationError", (Exception,), {"status_code": 401})("bad key"))))

    rec = run.run_case(c, Broken(), "fake-model")
    assert rec["error"] == {"type": "AuthenticationError", "status_code": 401}
    score = score_case(c, rec)
    assert not score.passed and score.error == "AuthenticationError"


def test_the_daily_limit_stops_the_run_instead_of_scoring_a_failure():
    class OutOfQuota(Exception):
        status_code = 429

    class Client:
        chat = SimpleNamespace(completions=SimpleNamespace(create=lambda **k: (_ for _ in ()).throw(
            OutOfQuota("Rate limit reached for tokens per day (TPD): Limit 200000"))))

    with pytest.raises(run.DailyLimitReached):
        run.run_case(case(**CO), Client(), "fake-model")


def test_records_carry_telemetry_marked_as_eval_traffic():
    c = case(**CO)
    rec = record_for(c, call("compare_regimes", {"profile": PROFILE}), reply("The new regime saves ₹2,00,200."))
    kinds = Counter(e["kind"] for e in rec["events"])
    assert kinds == {"model_call": 2, "tool_call": 1}
    assert {e["purpose"] for e in rec["events"]} == {"eval"}
    assert telemetry.purpose.get() == "chat"            # reset afterwards
    assert rec["prompt_hash"] == run.prompt_hash()


# -------------------------------- guard events --------------------------------- #

def test_guard_corrections_and_fallbacks_are_counted():
    with telemetry.capture() as events:
        run_turn([{"role": "user", "content": "Salary 18 lakh"}],
                 client=FakeClient([call("compare_regimes", {"profile": PROFILE}),
                                    reply("You save ₹99,999."), reply("You save ₹88,888.")]),
                 model="m")
    turn_events = [telemetry.as_dict(e) for e in events if isinstance(e, telemetry.TurnEvent)]
    assert [(e["action"], e["reason"], e["count"]) for e in turn_events] == [
        ("correction", "invented_figures", 1), ("fallback", "invented_figures", 1)]
    assert turn_events[0]["kind"] == "turn_event"


def test_turn_events_reach_the_log_but_not_the_tool_table(monkeypatch):
    from api import db, observability

    written = []
    monkeypatch.setattr(db, "record_tool_call", written.append)
    monkeypatch.setattr(db, "record_llm_call", written.append)
    observability._db_sink(telemetry.TurnEvent(action="fallback", reason="call_cap"))
    assert written == []
    assert {"action", "reason", "count"} <= observability.ALLOWED_FIELDS


# ---------------------------- runner: resume, hashes --------------------------- #

def test_the_runner_resumes_and_reruns_when_the_prompt_changes(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(run, "load_env_file", lambda: None)
    made = []

    def fake_client():
        made.append(1)
        return FakeClient([reply("Hello! How can I help with your taxes?")] * 10)

    monkeypatch.setattr(run, "_client", fake_client)
    args = ["--run", "r1", "--ids", "ts-015,ts-016", "--model", "fake-model"]
    assert run.main(args) == 0
    assert sorted(p.name for p in (tmp_path / "r1").glob("ts-*.json")) == ["ts-015.json", "ts-016.json"]
    meta = json.loads((tmp_path / "r1" / "meta.json").read_text())
    assert meta["model"] == "fake-model" and "key" not in json.dumps(meta).lower()

    assert run.main(args) == 0
    assert "2 of 2 cases already done, 0 to run" in capsys.readouterr().out

    monkeypatch.setattr(run, "prompt_hash", lambda: "changed")
    assert run.main(args) == 0
    assert "0 of 2 cases already done, 2 to run" in capsys.readouterr().out


def test_the_runner_stops_cleanly_on_the_daily_limit(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(run, "RUNS_DIR", tmp_path)
    monkeypatch.setattr(run, "load_env_file", lambda: None)
    monkeypatch.setattr(run, "_client", lambda: None)

    def out_of_quota(case, client, model):
        raise run.DailyLimitReached("per day")

    monkeypatch.setattr(run, "run_case", out_of_quota)
    assert run.main(["--run", "r2", "--ids", "ts-015", "--model", "m"]) == 3
    assert "Run the same command" in capsys.readouterr().out
    assert not list((tmp_path / "r2").glob("ts-*.json"))


def test_provider_host_is_kept_without_path_or_query():
    assert run.re.sub(r"^https?://([^/]+).*$", r"\1", "https://api.groq.com/openai/v1?k=x") == "api.groq.com"


# ------------------------------------ report ----------------------------------- #

def test_the_report_counts_what_ran_and_lists_failures(tmp_path):
    cases = load_cases()
    by_id = {c.id: c for c in cases}
    records = {
        "ts-015": run.run_case(by_id["ts-015"], FakeClient([reply("Hello! How can I help?")]), "fake-model"),
        "ts-001": run.run_case(by_id["ts-001"], FakeClient([reply("Which city do you live in?")]), "fake-model"),
    }
    summary = report.summarise(cases, records, {"model": "fake-model", "run": "r"})
    assert summary["overall"]["all"] == {"passed": 1, "total": 2}
    assert summary["meta"]["cases_run"] == 2 and summary["meta"]["cases_in_dataset"] == 150
    assert [f["id"] for f in summary["failures"]] == ["ts-001"]
    assert summary["failures"][0]["failed_checks"] == ["tools"]
    text = report.markdown(summary)
    assert "Cases run: 2 of 150** in the dataset (a partial run)" in text
    assert "### ts-001" in text
    assert "not estimated (LLM_PRICES not set)" in text


def test_report_cli_writes_markdown_and_json(tmp_path, monkeypatch):
    monkeypatch.setattr(report, "REPORTS_DIR", tmp_path / "reports")
    run_dir = tmp_path / "r3"
    run_dir.mkdir()
    c = {x.id: x for x in load_cases()}["ts-016"]
    (run_dir / "ts-016.json").write_text(json.dumps(run.run_case(c, FakeClient([reply("You're welcome!")]), "m")))
    assert report.main([str(run_dir)]) == 0
    assert (tmp_path / "reports" / "r3.md").exists()
    assert json.loads((tmp_path / "reports" / "r3.json").read_text())["overall"]["all"]["passed"] == 1


def test_percentile_matches_the_telemetry_definition():
    assert report.percentile(list(range(1, 21)), 95) == 19
    assert report.percentile([], 50) is None
