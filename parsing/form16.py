"""
parsing/form16.py

Phase 4 — extract figures from a Form 16 / salary-slip PDF and pre-fill a partial
TaxProfile so the user confirms rather than types everything.

This is a heuristic text-extraction scaffold: it pulls the PDF's text and scans for
common labels (gross salary, TDS, 80C, 80CCD(1B), 80D etc.). Form 16 layouts vary a lot, so this is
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
    # `basic` alone would also match "basic exemption limit" lines.
    "basic_salary": re.compile(rf"\bbasic(?!\s+exemption)(?:\s+(?:salary|pay))?{_GAP}{_AMOUNT}", re.IGNORECASE),
    "hra_received": re.compile(rf"house\s+rent\s+allowance{_GAP}{_AMOUNT}", re.IGNORECASE),
    # Negative lookahead: "80CCD(1B)" must not be read as "80C" followed by the amount "1".
    "section_80c": re.compile(rf"\b80\s*c(?![a-z0-9]){_GAP}{_AMOUNT}", re.IGNORECASE),
    "section_80ccd_1b": re.compile(rf"80\s*ccd\s*\(\s*1b\s*\){_GAP}{_AMOUNT}", re.IGNORECASE),
    "section_80d": re.compile(rf"\b80\s*d(?![a-z0-9]){_GAP}{_AMOUNT}", re.IGNORECASE),
    "tds": re.compile(rf"(?:total\s+tax\s+deducted|tax\s+deducted(?:\s+at\s+source)?|\btds\b){_GAP}{_AMOUNT}", re.IGNORECASE),
}


def _to_decimal(raw: str) -> Decimal | None:
    try:
        return Decimal(raw.replace(",", ""))
    except (InvalidOperation, AttributeError):
        return None


class DocumentError(ValueError):
    """A PDF we will not read, with a message that can be shown to the user as is."""


class EncryptedPdf(DocumentError):
    pass


class TooManyPages(DocumentError):
    pass


def extract_text(pdf_path: str | Path, max_pages: int | None = None) -> str:
    """Return all extractable text from the PDF. Raises if pypdf is missing so the
    caller gets a clear message instead of a silent empty parse.

    `max_pages` is checked BEFORE any text is extracted: extraction is the slow part, and
    a hostile file with thousands of pages should cost almost nothing to refuse."""
    try:
        from pypdf import PdfReader  # type: ignore
    except ImportError as exc:  # pragma: no cover - dependency hint
        raise RuntimeError("Install pypdf to parse PDFs: pip install pypdf") from exc

    reader = PdfReader(str(pdf_path))
    if reader.is_encrypted:
        raise EncryptedPdf("This PDF is password-protected. Upload a copy without a password.")
    if max_pages is not None and len(reader.pages) > max_pages:
        raise TooManyPages(f"This PDF has {len(reader.pages)} pages; the limit is {max_pages}.")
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


def prefill_profile(pdf_path: str | Path, max_pages: int | None = None) -> tuple[TaxProfile, dict[str, Decimal]]:
    """Best-effort: parse a Form 16 PDF into a draft TaxProfile plus the raw matches.

    The returned profile is a STARTING POINT for the conversation to confirm — never
    treat it as final, and never compute on it without user confirmation. Returns
    (draft_profile, raw_matches) so the caller can show the user what was detected.
    """
    text = extract_text(pdf_path, max_pages)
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
    deductions = Deductions(
        section_80c=found.get("section_80c", Decimal("0")),
        section_80ccd_1b=found.get("section_80ccd_1b", Decimal("0")),
        section_80d_self_family=found.get("section_80d", Decimal("0")),
    )

    profile = TaxProfile(
        salary=salary,
        deductions=deductions,
        tds_deducted=found.get("tds", Decimal("0")),
    )
    return profile, found


# Fields Form 16 cannot tell us — the conversation must still ask for these.
ALWAYS_ASK = ["age category", "rent paid (for HRA)", "home-loan interest", "interest income", "metro city or not"]


def describe_prefill(found: dict[str, Decimal]) -> str:
    """Human-readable summary of what was detected, for the user to confirm. Pure
    formatting of parsed values: no tax is computed here."""
    labels = {
        "gross_salary": "Gross salary", "basic_salary": "Basic salary",
        "hra_received": "HRA received", "section_80c": "Section 80C",
        "section_80ccd_1b": "Section 80CCD(1B)", "section_80d": "Section 80D",
        "tds": "TDS deducted",
    }
    if not found:
        return "No known figures were detected in the document."
    lines = [f"- {labels.get(k, k)}: ₹{v:,}" for k, v in found.items()]
    return "Detected in the document (please confirm):\n" + "\n".join(lines)
