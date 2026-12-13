"""
assistant/tools.py

Tool/function-calling schemas that expose the engine to the LLM, plus the dispatch
layer that actually runs them. THIS is the boundary that enforces the cardinal rule:
the model may only *call* these tools; it never computes tax itself. Whatever the
engine returns is the source of truth and is what gets shown to the user.

The same tools are emitted in two shapes from a single source of truth:
  - OPENAI_TOOL_SCHEMAS  → OpenAI-compatible (Ollama / Groq / Llama, vLLM, etc.).
                           This is what the conversation layer uses by default.
  - MCP_TOOL_SCHEMAS     → MCP tool shape, for an optional MCP server.

The TaxProfile argument schema is generated from the pydantic model (so it never
drifts from the engine's real input contract) and then has its internal $defs/$ref
inlined — many local tool-calling runtimes don't resolve JSON-Schema references.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from pydantic_core import to_jsonable_python

from engine import (
    Regime,
    TaxProfile,
    calculate_tax,
    compare_regimes,
    filing_requirements,
    prepare_return,
    suggest_deductions,
)

from .retrieval import as_tool_result


# --------------------------------------------------------------------------- #
# Build a self-contained JSON schema for TaxProfile (no $ref / $defs).
# --------------------------------------------------------------------------- #

def _inline_defs(schema: dict[str, Any]) -> dict[str, Any]:
    """Recursively replace every {"$ref": "#/$defs/X"} with the actual definition,
    producing a self-contained schema. TaxProfile is not self-referential, so a plain
    recursive expansion terminates."""
    defs = schema.get("$defs", {})

    def resolve(node: Any) -> Any:
        if isinstance(node, dict):
            if "$ref" in node:
                ref_name = node["$ref"].split("/")[-1]
                return resolve(defs[ref_name])
            # additionalProperties is dropped on purpose: the engine models reject
            # unknown fields themselves, and that error goes back to the model as a tool
            # result it can fix. Left in, hosts like Groq reject the call with a 400
            # before we see it, and the whole turn fails.
            return {k: resolve(v) for k, v in node.items()
                    if k not in ("$defs", "additionalProperties")}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve({k: v for k, v in schema.items() if k != "$defs"})


def _allow_null(schema: dict[str, Any]) -> dict[str, Any]:
    """Let every profile field be null, meaning "the user hasn't told me".

    Models often send `"tds_deducted": null` for an unknown amount, and hosts such as
    Groq validate tool arguments against the schema before we ever see them, so a
    strict schema turns a reasonable answer into a hard 400 error. Accepting null here
    and dropping it in `drop_nulls` gives the same result as leaving the field out:
    the TaxProfile default applies.
    """
    def widen(prop: dict[str, Any]) -> dict[str, Any]:
        prop = _allow_null(prop)
        if "anyOf" in prop:
            return {**prop, "anyOf": [*prop["anyOf"], {"type": "null"}]}
        if "type" in prop:
            types = prop["type"] if isinstance(prop["type"], list) else [prop["type"]]
            prop = {**prop, "type": [*types, "null"]}
            if "enum" in prop:
                prop["enum"] = [*prop["enum"], None]
        return prop

    if "properties" not in schema:
        return schema
    return {**schema, "properties": {k: widen(v) for k, v in schema["properties"].items()}}


def drop_nulls(value: Any) -> Any:
    """Remove null entries so the TaxProfile defaults fill them in."""
    if isinstance(value, dict):
        return {k: drop_nulls(v) for k, v in value.items() if v is not None}
    return value


def _lean(schema: Any, top: bool = True) -> Any:
    """Shrink the schema the model is sent, without changing what it may send.

    The profile schema is repeated in every tool and sent on every request, and hosted
    free tiers cap tokens per minute (Groq: 8,000). Pydantic's full schema made one
    request cost about that much on its own. Dropped here: titles, defaults (the model
    should omit what it doesn't know), object-level docstrings (the system prompt covers
    them) and the "or a numeric string" money alternative. Field descriptions stay: they
    are what tells the model what a field means.
    """
    if isinstance(schema, list):
        return [_lean(s, False) for s in schema]
    if not isinstance(schema, dict):
        return schema
    if "anyOf" in schema and {"type": "number", "minimum": 0.0} in [
            {k: v for k, v in alt.items()} for alt in schema["anyOf"]]:
        # Money: Decimal accepts a JSON number, so number-or-null is all the model needs.
        lean = {"type": ["number", "null"]}
    else:
        lean = {k: _lean(v, False) for k, v in schema.items()
                if k not in ("title", "default")}
    if "description" in schema and not (top is False and "properties" in schema):
        lean["description"] = schema["description"]
    if "properties" in schema and not top:
        lean.pop("description", None)
    return lean


_PROFILE_SCHEMA = _lean(_allow_null(_inline_defs(TaxProfile.model_json_schema())))
# The year picks the rules module; it is not the model's to choose.
_PROFILE_SCHEMA["properties"].pop("assessment_year", None)

# One line per group, so the model knows each is an object of components (without
# them it once sent "salary": 1800000). All amounts are annual, in rupees.
_GROUP_HINTS = {
    "salary": "Object of annual salary components in rupees, with rent and city for the HRA exemption, e.g. {\"basic_salary\": 1400000, \"hra_received\": 400000, \"rent_paid_annual\": 360000, \"lives_in_metro\": true}",
    "house_property": "Object: self-occupied home-loan interest for the year",
    "other_income": "Object: interest and other income for the year",
    "deductions": "Object: amounts invested or paid under each section; the engine applies the caps",
}
for _name, _hint in _GROUP_HINTS.items():
    _PROFILE_SCHEMA["properties"][_name]["description"] = _hint


# --------------------------------------------------------------------------- #
# Single source of truth for the tools, then render per provider.
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class _ToolSpec:
    name: str
    description: str
    properties: dict[str, Any]
    required: list[str]

    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": self.properties, "required": self.required}


_SPECS: list[_ToolSpec] = [
    _ToolSpec(
        name="calculate_tax",
        description=(
            "Compute income tax for ONE regime (old or new) for AY 2026-27 from a "
            "structured tax profile. Returns a fully itemized breakdown. Use this when "
            "the user has chosen a regime or wants one regime's numbers."
        ),
        properties={
            "profile": _PROFILE_SCHEMA,
            "regime": {"type": "string", "enum": ["old", "new"]},
        },
        required=["profile", "regime"],
    ),
    _ToolSpec(
        name="compare_regimes",
        description=(
            "Compute tax under BOTH the old and new regime from the same profile and "
            "return the cheaper one with the amount saved. Use this whenever the user "
            "asks which regime is better, or by default before recommending one."
        ),
        properties={"profile": _PROFILE_SCHEMA},
        required=["profile"],
    ),
    _ToolSpec(
        name="suggest_deductions",
        description=(
            "Given a profile, list old-regime Chapter VI-A deductions the user has not "
            "fully used (e.g. unused 80C / 80D / 80CCD(1B) headroom). Hints only."
        ),
        properties={"profile": _PROFILE_SCHEMA},
        required=["profile"],
    ),
    _ToolSpec(
        name="check_filing_requirements",
        description=(
            "Tell the user whether they must file, which ITR form applies, the due date and "
            "belated-return deadline, any late fee, whether the old regime is still open, and "
            "which documents to gather. Call this when the user asks about filing."
        ),
        properties={"profile": _PROFILE_SCHEMA, "regime": {"type": "string", "enum": ["old", "new"]}},
        required=["profile", "regime"],
    ),
    _ToolSpec(
        name="prepare_return",
        description=(
            "Build a structured return draft (income, deductions, tax, taxes paid, refund or "
            "amount payable) for ONE regime. Use after the regime is chosen and the user has "
            "confirmed their TDS / taxes paid. It is a worksheet, not a filed return."
        ),
        properties={"profile": _PROFILE_SCHEMA, "regime": {"type": "string", "enum": ["old", "new"]}},
        required=["profile", "regime"],
    ),
    _ToolSpec(
        name="search_tax_updates",
        description=(
            "Search the site's tax updates and filing tips: new laws (Income-tax Act 2025), "
            "Budget changes, ITR forms, deadlines (late/belated and revised returns) and "
            "practical tips. Returns matching entries with official links, plus any deadline "
            "still ahead. Use it for news, deadline or 'what changed' questions, and once "
            "after a comparison to add one relevant tip. Information only, never a tax amount."
        ),
        properties={"query": {"type": "string", "description": "The question in a few words"}},
        required=["query"],
    ),
]

# OpenAI-compatible (Ollama, Groq, vLLM, …) — the default for the Llama-based layer.
OPENAI_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": spec.name,
            "description": spec.description,
            "parameters": spec.parameters(),
        },
    }
    for spec in _SPECS
]

# MCP tool shape, kept for an optional MCP server.
MCP_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "name": spec.name,
        "description": spec.description,
        "inputSchema": spec.parameters(),
    }
    for spec in _SPECS
]


# --------------------------------------------------------------------------- #
# Dispatch — the model calls a tool by name; we run the real engine and return
# JSON-serialisable output. Numbers here come straight from the engine.
# --------------------------------------------------------------------------- #

def run_tool(name: str, arguments: dict[str, Any], as_of: date | None = None) -> dict[str, Any]:
    """`as_of` is today's date. It is passed in (defaulting to the real date here, at the
    edge) so the engine never reads the clock and tests can pin a date."""
    today = as_of or date.today()
    arguments = drop_nulls(arguments)
    if name == "calculate_tax":
        profile = TaxProfile.model_validate(arguments["profile"])
        regime = Regime(arguments["regime"])
        return calculate_tax(profile, regime).model_dump(mode="json")

    if name == "compare_regimes":
        profile = TaxProfile.model_validate(arguments["profile"])
        return compare_regimes(profile).model_dump(mode="json")

    if name == "suggest_deductions":
        profile = TaxProfile.model_validate(arguments["profile"])
        # Suggestions are dataclasses holding Decimals; convert them the same way
        # pydantic does for the other tools (Decimal -> string) so json.dumps works.
        return {"suggestions": to_jsonable_python([s.__dict__ for s in suggest_deductions(profile)])}

    if name == "check_filing_requirements":
        profile = TaxProfile.model_validate(arguments["profile"])
        return filing_requirements(profile, Regime(arguments["regime"]), today).model_dump(mode="json")

    if name == "prepare_return":
        profile = TaxProfile.model_validate(arguments["profile"])
        return prepare_return(profile, Regime(arguments["regime"]), today).model_dump(mode="json")

    if name == "search_tax_updates":
        # Retrieval, not calculation: entries from assistant/knowledge.py with their links.
        return as_tool_result(str(arguments.get("query", "")), today)

    raise ValueError(f"Unknown tool: {name!r}")
