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

from engine import (
    Regime,
    TaxProfile,
    calculate_tax,
    compare_regimes,
    filing_requirements,
    prepare_return,
    suggest_deductions,
)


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
            return {k: resolve(v) for k, v in node.items() if k != "$defs"}
        if isinstance(node, list):
            return [resolve(item) for item in node]
        return node

    return resolve({k: v for k, v in schema.items() if k != "$defs"})


_PROFILE_SCHEMA = _inline_defs(TaxProfile.model_json_schema())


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
    if name == "calculate_tax":
        profile = TaxProfile.model_validate(arguments["profile"])
        regime = Regime(arguments["regime"])
        return calculate_tax(profile, regime).model_dump(mode="json")

    if name == "compare_regimes":
        profile = TaxProfile.model_validate(arguments["profile"])
        return compare_regimes(profile).model_dump(mode="json")

    if name == "suggest_deductions":
        profile = TaxProfile.model_validate(arguments["profile"])
        return {"suggestions": [s.__dict__ for s in suggest_deductions(profile)]}

    if name == "check_filing_requirements":
        profile = TaxProfile.model_validate(arguments["profile"])
        return filing_requirements(profile, Regime(arguments["regime"]), today).model_dump(mode="json")

    if name == "prepare_return":
        profile = TaxProfile.model_validate(arguments["profile"])
        return prepare_return(profile, Regime(arguments["regime"]), today).model_dump(mode="json")

    raise ValueError(f"Unknown tool: {name!r}")
