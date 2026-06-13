"""
parsing/form16.py

Phase 4 — extract figures from a Form 16 / salary-slip PDF and pre-fill a partial
TaxProfile so the user confirms rather than types everything.

This is a heuristic text-extraction scaffold: it pulls the PDF's text and scans for
common labels (gross salary, TDS, 80C, etc.). Form 16 layouts vary a lot, so this is
intentionally conservative — it returns a *partial* profile plus the raw matches, and
the conversation layer should ALWAYS have the user confirm before computing. The
parser never computes tax; it only proposes inputs.

Dependency: `pypdf` (pure-Python). Install with `pip install pypdf`.
"""

from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation
from pathlib import Path

from engine.models import Deductions, SalaryIncome, TaxProfile

# label -> regex that captures the rupee amount following it. Tuned loosely; treat
# the output as a draft for user confirmation, not ground truth. The gap matcher
# `[^0-9\n]{0,60}` tolerates the wide column alignment common in Form-16 text dumps
# but excludes newlines, so a label can't accidentally grab a number from a later line.
_GAP = r"[^0-9\n]{0,60}"
_AMOUNT = r"([\d,]+(?:\.\d+)?)"
_PATTERNS: dict[str, re.Pattern[str]] = {
    "gross_salary": re.compile(rf"gross\s+salary{_GAP}{_AMOUNT}", re.IGNORECASE),
    "basic_salary": re.compile(rf"basic{_GAP}{_AMOUNT}", re.IGNORECASE),
    "hra_received": re.compile(rf"house\s+rent\s+allowance{_GAP}{_AMOUNT}", re.IGNORECASE),
    "section_80c": re.compile(rf"80\s*c{_GAP}{_AMOUNT}", re.IGNORECASE),
    "tds": re.compile(rf"(?:tax\s+deducted|tds){_GAP}{_AMOUNT}", re.IGNORECASE),
}


def _to_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


def extract_text(pdf_path: str | Path) -> str:
    """Return all extractable text from the PDF. Raises if pypdf is missing so the
    caller gets a clear message instead of a silent empty parse."""
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:  # pragma: no cover - dependency hint
        raise RuntimeError("Install pypdf to parse PDFs: pip install pypdf") from exc

    reader = PdfReader(str(pdf_path))
    return "\n".join(page.extract_text() or "" for page in reader.pages)


def parse_amounts(text: str) -> dict[str, Decimal]:
    """Scan extracted text for known labels and return the amounts found.
    Returns only labels that matched and parsed to a valid Decimal."""
    found: dict[str, Decimal] = {}
    for key, pattern in _PATTERNS.items():
        match = pattern.search(text)
        if match:
            value = _to_decimal(match.group(1))
            if value is not None:
                found[key] = value
    return found


def prefill_profile(pdf_path: str | Path) -> tuple[TaxProfile, dict[str, Decimal]]:
    """Best-effort: parse a Form 16 PDF into a draft TaxProfile plus the raw matches.

    The returned profile is a STARTING POINT for the conversation to confirm — never
    treat it as final, and never compute on it without user confirmation. Returns
    (draft_profile, raw_matches) so the caller can show the user what was detected.
    """
    text = extract_text(pdf_path)
    found = parse_amounts(text)

    salary = SalaryIncome(
        basic_salary=found.get("basic_salary", Decimal("0")),
        hra_received=found.get("hra_received", Decimal("0")),
        # If only gross was found, park the remainder in other_allowances so totals
        # are preserved; the user can re-split it during confirmation.
        other_allowances=max(
            Decimal("0"),
            found.get("gross_salary", Decimal("0"))
            - found.get("basic_salary", Decimal("0"))
            - found.get("hra_received", Decimal("0")),
        ),
    )
    deductions = Deductions(section_80c=found.get("section_80c", Decimal("0")))

    profile = TaxProfile(salary=salary, deductions=deductions)
    return profile, found
