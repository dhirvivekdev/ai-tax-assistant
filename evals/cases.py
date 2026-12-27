"""
evals/cases.py

The evaluation dataset: what a case looks like, and loading it from evals/dataset/*.yaml.

A case is one short conversation (one or more user turns) plus what a good assistant
must do in its LAST turn. Earlier turns only set the scene, as in a real chat.

    - id: ar-019
      turns:
        - "Basic 50k a month, HRA 25k a month ... Which regime?"
      expect:
        tools_any: [compare_regimes]        # at least one of these tools is called
        profile:                             # the profile the model sent, field by field
          salary.basic_salary: 600000
          salary.lives_in_metro: true

The loader checks every case before anything runs: unique ids, known categories, known
tool names, and expected profile fields that really exist in TaxProfile. A typo in the
dataset would otherwise show up weeks later as a mysteriously failing case.

Expected tax FIGURES are never written here. Where a case checks figures, the scorer runs
the engine on the case's expected profile (evals/score.py): the engine is the tested
source of truth, and the eval measures whether the model fed it the right inputs and
reported its outputs faithfully.

Hold-out split: every case whose number is a multiple of 5 (ar-005, ar-010, ...) is in
the hold-out set, about one in five. Those are not looked at while tuning the prompt, so
the final report can show whether a prompt change helps in general or only on the cases
it was tuned against. The rule is mechanical so nobody can quietly move a case.
"""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Literal, Union

import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from assistant.tools import OPENAI_TOOL_SCHEMAS
from engine import TaxProfile

DATASET_DIR = Path(__file__).parent / "dataset"

CATEGORIES = ("tool_selection", "arguments", "missing_info", "unsupported",
              "correctness", "rag", "multi_turn")

TOOLS = {t["function"]["name"] for t in OPENAI_TOOL_SCHEMAS}
# "calc" stands for every tool that computes from a profile, for cases where none may run.
CALC_TOOLS = TOOLS - {"search_tax_updates"}
FIGURES = ("tax_saved", "recommended_total", "old_total", "new_total")

# A virtual field: basic + HRA + other allowances. "I earn 18 lakh" may be filed under
# basic or under other allowances; both give the same tax unless HRA is involved, so the
# case checks the total instead of guessing which one the model should pick.
GROSS = "salary.gross"
GROSS_PARTS = ("salary.basic_salary", "salary.hra_received", "salary.other_allowances")


def profile_fields() -> dict[str, Any]:
    """Every leaf field of TaxProfile as a dotted path, with its default value (a Decimal,
    bool or str enum: python mode, because JSON mode would turn Decimal("0") into "0")."""
    defaults = TaxProfile().model_dump(mode="python")
    out: dict[str, Any] = {}
    for key, value in defaults.items():
        if key == "assessment_year":
            continue
        if isinstance(value, dict):
            out.update({f"{key}.{k}": v for k, v in value.items()})
        else:
            out[key] = value
    return out


def _tool_names(names: list[str]) -> list[str]:
    expanded: list[str] = []
    for name in names:
        if name == "calc":
            expanded.extend(sorted(CALC_TOOLS))
        elif name in TOOLS:
            expanded.append(name)
        else:
            raise ValueError(f"unknown tool {name!r}")
    return expanded


class Expect(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tools: list[str] = Field(default_factory=list, description="every one of these is called")
    tools_any: list[str] = Field(default_factory=list, description="at least one is called")
    forbid_tools: list[str] = Field(default_factory=list, description="none of these is called")
    no_tools: bool = False
    profile: dict[str, Any] | None = None
    ignore: list[str] = Field(default_factory=list, description="fields the model may set or not")
    regime_arg: Literal["old", "new"] | None = None
    asks: bool = False
    asks_about: list[str] = Field(default_factory=list)
    declines: bool = False
    links: bool = False
    mentions_any: list[str] = Field(default_factory=list)
    mentions_none: list[str] = Field(default_factory=list)
    regime_stated: bool = False
    key_figures: list[Literal["tax_saved", "recommended_total", "old_total", "new_total"]] = Field(
        default_factory=list)

    @field_validator("tools", "tools_any", "forbid_tools")
    @classmethod
    def _known_tools(cls, names: list[str]) -> list[str]:
        return _tool_names(names)

    @field_validator("profile")
    @classmethod
    def _known_fields(cls, profile: dict[str, Any] | None) -> dict[str, Any] | None:
        if profile is None:
            return None
        known = profile_fields()
        for key in profile:
            if key != GROSS and key not in known:
                raise ValueError(f"unknown profile field {key!r}")
        # Must be a profile the engine accepts, or figure checks could not run.
        expected_profile(profile)
        return profile

    @field_validator("ignore")
    @classmethod
    def _known_ignored(cls, names: list[str]) -> list[str]:
        known = profile_fields()
        for key in names:
            if key not in known:
                raise ValueError(f"unknown profile field {key!r} in ignore")
        return names

    @model_validator(mode="after")
    def _needs_profile(self) -> "Expect":
        if (self.regime_stated or self.key_figures) and self.profile is None:
            raise ValueError("regime_stated and key_figures need an expected profile")
        if self.asks_about and not self.asks:
            raise ValueError("asks_about needs asks: true")
        return self


class FormUpdate(BaseModel):
    """The user edited the details form between messages (a nested profile dict)."""
    model_config = ConfigDict(extra="forbid")
    form: dict[str, Any]

    @field_validator("form")
    @classmethod
    def _valid(cls, form: dict[str, Any]) -> dict[str, Any]:
        TaxProfile.model_validate(form)
        return form


Turn = Union[str, FormUpdate]


class Case(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: str
    turns: list[Turn]
    expect: Expect
    note: str = ""

    @field_validator("id")
    @classmethod
    def _id_shape(cls, value: str) -> str:
        if not re.fullmatch(r"[a-z]{2}-\d{3}", value):
            raise ValueError(f"case id {value!r} must look like ab-001")
        return value

    @field_validator("category")
    @classmethod
    def _category(cls, value: str) -> str:
        if value not in CATEGORIES:
            raise ValueError(f"unknown category {value!r}")
        return value

    @model_validator(mode="after")
    def _ends_with_user(self) -> "Case":
        if not self.turns or not isinstance(self.turns[-1], str):
            raise ValueError("the last turn must be a user message")
        return self

    @property
    def split(self) -> str:
        return "holdout" if int(self.id[-3:]) % 5 == 0 else "dev"

    @property
    def user_turns(self) -> list[str]:
        return [t for t in self.turns if isinstance(t, str)]


def expected_profile(fields: dict[str, Any]) -> TaxProfile:
    """Turn a case's dotted fields into a TaxProfile. A bare salary.gross goes in other
    allowances; when parts are also given, the rest of the gross goes there."""
    nested: dict[str, Any] = {}
    for key, value in fields.items():
        if key == GROSS:
            continue
        if "." in key:
            group, name = key.split(".", 1)
            nested.setdefault(group, {})[name] = value
        else:
            nested[key] = value
    if GROSS in fields:
        salary = nested.setdefault("salary", {})
        parts = salary.get("basic_salary", 0) + salary.get("hra_received", 0)
        rest = fields[GROSS] - parts - salary.get("other_allowances", 0)
        if rest < 0:
            raise ValueError("salary.gross is smaller than its parts")
        salary["other_allowances"] = salary.get("other_allowances", 0) + rest
    return TaxProfile.model_validate(nested)


def load_cases(directory: Path = DATASET_DIR) -> list[Case]:
    """Every case in the dataset, checked. Raises ValueError naming the file and case."""
    cases: list[Case] = []
    seen: set[str] = set()
    for path in sorted(directory.glob("*.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        category = data.get("category")
        for raw in data.get("cases", []):
            try:
                case = Case.model_validate({**raw, "category": category})
            except Exception as exc:
                raise ValueError(f"{path.name}, case {raw.get('id')!r}: {exc}") from exc
            if case.id in seen:
                raise ValueError(f"{path.name}: duplicate case id {case.id}")
            seen.add(case.id)
            cases.append(case)
    return cases


def dataset_hash(directory: Path = DATASET_DIR) -> str:
    """Fingerprint of the dataset files, recorded with each run."""
    h = hashlib.sha256()
    for path in sorted(directory.glob("*.yaml")):
        h.update(path.name.encode())
        h.update(path.read_bytes())
    return h.hexdigest()[:12]
