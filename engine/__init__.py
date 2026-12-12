"""
engine — the pure, tested Indian income-tax calculation core.

Nothing in here does I/O, talks to a network, imports a web framework, or calls an
LLM. Input: a structured TaxProfile. Output: a structured TaxBreakdown. The API and
assistant layers import from here; they never reimplement tax logic.
"""

from .calculator import (
    DeductionSuggestion,
    calculate_tax,
    compare_regimes,
    suggest_deductions,
)
from .filing import filing_requirements, prepare_return
from .models import (
    AgeCategory,
    Deductions,
    FilingRequirements,
    FilingStatus,
    HousePropertyIncome,
    OtherIncome,
    Regime,
    RegimeComparison,
    ReturnDraft,
    SalaryIncome,
    TaxBreakdown,
    TaxProfile,
)

__all__ = [
    "calculate_tax",
    "compare_regimes",
    "suggest_deductions",
    "filing_requirements",
    "prepare_return",
    "FilingRequirements",
    "FilingStatus",
    "ReturnDraft",
    "DeductionSuggestion",
    "TaxProfile",
    "TaxBreakdown",
    "RegimeComparison",
    "Regime",
    "AgeCategory",
    "SalaryIncome",
    "HousePropertyIncome",
    "OtherIncome",
    "Deductions",
]
