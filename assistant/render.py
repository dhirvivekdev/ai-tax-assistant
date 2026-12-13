"""
assistant/render.py

Deterministic, engine-sourced text for each tool result. Two uses:
  1. The fallback shown when the guard rejects a model reply that quoted a figure the
     engine never produced (the user still gets a correct answer).
  2. A reference rendering for tests and docs.

Input is the JSON dict a tool returned (`run_tool`); output is plain text. Every number
is copied from that dict. Nothing is computed here.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any


def _inr(value: Any) -> str:
    return f"₹{Decimal(str(value)):,.0f}"


def _breakdown(bd: dict[str, Any], title: str) -> list[str]:
    lines = [
        f"{title}",
        f"  Gross total income: {_inr(bd['gross_total_income'])}",
        f"  Standard deduction: {_inr(bd['standard_deduction'])}",
    ]
    for d in bd["deduction_lines"]:
        lines.append(f"  {d['label']}: {_inr(d['allowed'])} ({d['note']})")
    lines += [
        f"  Taxable income: {_inr(bd['taxable_income'])}",
        f"  Tax on slabs: {_inr(bd['tax_before_rebate'])}; rebate u/s 87A: {_inr(bd['rebate_87a'])}",
    ]
    if Decimal(str(bd["surcharge"])) > 0:
        lines.append(f"  Surcharge: {_inr(bd['surcharge'])}")
    lines += [f"  Cess: {_inr(bd['cess'])}", f"  Total tax: {_inr(bd['total_tax'])}"]
    return lines


def _citations(items: list[str]) -> list[str]:
    return ["Rules applied:"] + [f"  - {c}" for c in items] if items else []


def render_tool_result(tool: str, result: dict[str, Any]) -> str:
    if "error" in result:
        return f"The calculator could not run: {result['error']}"

    if tool == "compare_regimes":
        out = [f"Recommended: {result['recommended']} regime. {result['note']}", result["explanation"], ""]
        out += _breakdown(result["old_regime"], "Old regime")
        out += _breakdown(result["new_regime"], "New regime")
        out += [""] + _citations(result["citations"])
        return "\n".join(out)

    if tool == "calculate_tax":
        return "\n".join(_breakdown(result, f"{result['regime'].title()} regime") + [""] + _citations(result["citations"]))

    if tool == "suggest_deductions":
        items = result["suggestions"]
        if not items:
            return "No unused deduction headroom found."
        return "\n".join(f"- {s['message']} ({s['citation']})" for s in items)

    if tool == "check_filing_requirements":
        out = [
            f"Filing required: {'yes' if result['filing_required'] else 'no'}. {result['filing_required_reason']}",
            f"Form: {result['itr_form']}. {result['itr_form_reason']}",
            f"Due date: {result['due_date']}; belated-return deadline: {result['belated_deadline']} "
            f"(status: {result['status']}).",
        ]
        if Decimal(str(result["late_fee_234f"])) > 0:
            out.append(f"Late-filing fee (234F): {_inr(result['late_fee_234f'])}")
        out.append(result["regime_note"])
        out += [f"Note: {w}" for w in result["warnings"]]
        out += ["Documents to keep ready:"] + [f"  - {d}" for d in result["documents"]]
        return "\n".join(out)

    if tool == "prepare_return":
        out = [f"Return draft: {result['itr_form']}, AY {result['assessment_year']}, {result['regime']} regime"]
        for section in result["sections"]:
            out.append(section["name"])
            out += [f"  {line['label']}: {_inr(line['amount'])}" for line in section["lines"]]
        out += [
            f"Tax liability: {_inr(result['tax_liability'])}; taxes paid: {_inr(result['taxes_paid'])}",
            f"Net payable: {_inr(result['net_payable'])}; refund due: {_inr(result['refund_due'])}",
        ]
        out += [f"Note: {w}" for w in result["warnings"]] + [result["disclaimer"]]
        return "\n".join(out)

    if tool == "search_tax_updates":
        entries = result["matches"] or result["upcoming_deadlines"]
        if not entries:
            return "The site's tax updates don't cover that. See /updates for what they do cover."
        out = []
        for e in entries:
            note = "" if e["status"] == "checked" else " (reported; confirm at the link)"
            out.append(f"- {e['title']}: {e['summary']} Source: {e['link']}{note}")
        return "\n".join(out)

    return "Result: " + str(result)
