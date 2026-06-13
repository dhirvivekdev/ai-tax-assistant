"""
tests/test_parsing.py

Tests the Form 16 / salary-slip parser's logic without depending on a real PDF or on
pypdf: we exercise the text heuristics directly (parse_amounts) and the profile draft
(prefill_profile) by monkeypatching extract_text with canned Form-16-like text.

The parser proposes inputs only — it never computes tax — so these tests assert what
was *detected*, not any tax figure.
"""

from decimal import Decimal

from parsing import form16

# A trimmed-down sample resembling Form 16 / salary-slip wording.
SAMPLE_TEXT = """
    PART B - ANNEXURE
    Gross Salary                                 12,75,000.00
    Basic Salary                                  6,00,000.00
    House Rent Allowance                          3,00,000.00
    Deduction under Section 80C                    1,50,000.00
    Tax Deducted at Source (TDS)                     45,000.00
"""


def test_parse_amounts_extracts_known_labels():
    found = form16.parse_amounts(SAMPLE_TEXT)
    assert found["gross_salary"] == Decimal("1275000")
    assert found["basic_salary"] == Decimal("600000")
    assert found["hra_received"] == Decimal("300000")
    assert found["section_80c"] == Decimal("150000")
    assert found["tds"] == Decimal("45000")


def test_parse_amounts_ignores_missing_labels():
    found = form16.parse_amounts("Basic Salary 5,00,000.00")
    assert found == {"basic_salary": Decimal("500000")}


def test_prefill_profile_builds_draft(monkeypatch):
    """prefill_profile should turn the detected amounts into a draft TaxProfile.
    The leftover of gross − basic − hra lands in other_allowances so totals survive."""
    monkeypatch.setattr(form16, "extract_text", lambda _path: SAMPLE_TEXT)

    profile, found = form16.prefill_profile("ignored.pdf")

    assert profile.salary.basic_salary == Decimal("600000")
    assert profile.salary.hra_received == Decimal("300000")
    # 12,75,000 − 6,00,000 − 3,00,000 = 3,75,000 remainder
    assert profile.salary.other_allowances == Decimal("375000")
    assert profile.deductions.section_80c == Decimal("150000")
    # The raw matches are returned alongside for user confirmation in the chat.
    assert found["tds"] == Decimal("45000")


def test_prefill_profile_handles_no_matches(monkeypatch):
    monkeypatch.setattr(form16, "extract_text", lambda _path: "nothing useful here")
    profile, found = form16.prefill_profile("ignored.pdf")
    assert found == {}
    assert profile.salary.basic_salary == Decimal("0")
    assert profile.salary.other_allowances == Decimal("0")
