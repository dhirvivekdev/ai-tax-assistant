"""
assistant/knowledge.py

The assistant's knowledge base: tax news (new laws, forms, deadlines, Budget changes)
and filing tips, each with a link to the official place to read or confirm it.

Two readers use the same entries:
  - the "Tax updates" page (/updates, rendered by api/tax_updates.py), for people;
  - the search_tax_updates tool (assistant/retrieval.py), for the model. This is the
    "R" in RAG: the model answers news and tips questions from these entries, with
    their links, instead of from what it remembers from training.

Why this is data and not HTML: like the tax rules in engine/, every fact here has a date
and a source, and tests/test_tax_updates.py refuses an entry without them. Adding next
year's items is adding entries to UPDATES, not editing a page or a prompt.

`status` is honest about how each entry was checked:
  "checked"  - read on the official page linked, on `checked_on`.
  "reported" - reported the same way by several tax publications; the official link is
               where to confirm it. The government sites refuse automated reading, so
               these could not be read there directly.

Nothing here feeds the engine: an entry can never change a calculated tax figure.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Literal

Status = Literal["checked", "reported"]
Category = Literal["Deadline", "New law", "Forms", "Budget", "Tip"]

# Where official information is published. The test only allows links to these.
OFFICIAL_SITES: dict[str, str] = {
    "www.incometax.gov.in": "e-Filing portal (file returns, download forms)",
    "www.incometaxindia.gov.in": "Income Tax Department (Acts, Rules, circulars, press releases)",
    "www.indiabudget.gov.in": "Union Budget (speech, Finance Bill)",
    "egazette.gov.in": "Gazette of India (laws as notified)",
}


@dataclass(frozen=True)
class Update:
    title: str
    when: date                 # when it was announced, or the deadline itself
    category: Category
    summary: str               # plain text; escaped when shown
    applies_to: str            # which year(s) it concerns
    link: str                  # official page to read or confirm it
    link_label: str
    status: Status
    checked_on: date


CHECKED = date(2026, 12, 14)

UPDATES: tuple[Update, ...] = (
    Update(
        title="Last date for a late (belated) return for AY 2026-27",
        when=date(2026, 12, 31),
        category="Deadline",
        summary=("If you missed the 31 July 2026 due date, a belated return for income earned "
                 "from April 2025 to March 2026 can still be filed until 31 December 2026, with "
                 "a late fee under section 234F (reported as Rs 1,000 if total income is up to "
                 "Rs 5 lakh, Rs 5,000 above that). After that the only route is an updated return (ITR-U)."),
        applies_to="AY 2026-27 (income of 2025-26)",
        link="https://www.incometax.gov.in/iec/foportal/",
        link_label="e-Filing portal",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="More time to correct (revise) a return",
        when=date(2026, 2, 1),
        category="Budget",
        summary=("Reported as a Budget 2026 change: a revised return can be filed until 31 March "
                 "of the assessment year (for AY 2026-27, 31 March 2027) instead of 31 December, "
                 "with a fee if filed after 31 December. Some older pages still give 31 December, "
                 "so confirm on the portal before relying on the later date."),
        applies_to="AY 2026-27 onwards, as reported",
        link="https://www.indiabudget.gov.in/",
        link_label="Union Budget site",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="Audit cases: return due date extended to 21 November 2026",
        when=date(2026, 9, 28),
        category="Deadline",
        summary=("Reported as CBDT Circular 07/2026: for taxpayers whose accounts must be audited "
                 "(companies, audited businesses and their partners), the tax audit report moved "
                 "to 21 October 2026 and the return to 21 November 2026. This does not change "
                 "anything for salaried people, whose due date was 31 July 2026."),
        applies_to="AY 2026-27, audit cases only",
        link="https://www.incometaxindia.gov.in/",
        link_label="Income Tax Department",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="The Income-tax Act, 2025 is in force",
        when=date(2026, 4, 1),
        category="New law",
        summary=("A new Act replaced the Income-tax Act, 1961 from 1 April 2026. It uses one term, "
                 "'tax year' (the financial year in which you earn), in place of 'previous year' "
                 "and 'assessment year'. Income earned up to March 2026, including returns for "
                 "AY 2026-27, is still dealt with under the 1961 Act and its forms."),
        applies_to="Tax year 2026-27 onwards",
        link=("https://www.incometax.gov.in/iec/foportal/help/all-topics/e-filing-services/"
              "objective-and-scope-new-act-faq"),
        link_label="e-Filing portal: FAQs on the new Act",
        status="checked",
        checked_on=CHECKED,
    ),
    Update(
        title="Income-tax Rules, 2026 notified",
        when=date(2026, 3, 20),
        category="New law",
        summary=("The rules that go with the new Act (forms, procedures, valuation of perks and "
                 "so on) were notified on 20 March 2026 and apply from 1 April 2026, replacing "
                 "the Income-tax Rules, 1962."),
        applies_to="Tax year 2026-27 onwards",
        link="https://www.incometaxindia.gov.in/documents/d/guest/en-notified-it-rules-2026-20-03-2026-pdf",
        link_label="Notification (PDF), Income Tax Department",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="Budget 2026-27: income tax slabs unchanged",
        when=date(2026, 2, 1),
        category="Budget",
        summary=("The Budget presented on 1 February 2026 did not change the income tax slabs or "
                 "rates under either regime for tax year 2026-27 (income earned April 2026 to "
                 "March 2027, the year once called AY 2027-28). It also announced a one-time "
                 "window for small taxpayers to disclose foreign assets."),
        applies_to="Tax year 2026-27",
        link="https://www.indiabudget.gov.in/",
        link_label="Union Budget site",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="ITR forms and utilities for AY 2026-27",
        when=date(2026, 3, 30),
        category="Forms",
        summary=("All seven return forms (ITR-1 to ITR-7) for AY 2026-27 are out, with filing "
                 "utilities on the e-Filing portal; several have been updated since (ITR-2's "
                 "latest utility is dated 12 November 2026). ITR-1 (Sahaj) was widened this year, "
                 "so some people who used ITR-2 before can now use the simpler form."),
        applies_to="AY 2026-27 (income of 2025-26)",
        link="https://www.incometax.gov.in/iec/foportal/downloads/income-tax-returns",
        link_label="e-Filing portal: downloads",
        status="checked",
        checked_on=CHECKED,
    ),
    # Tips: general filing advice. `when` is the day the tip was added. No tax figures
    # here: amounts a user owes or saves only ever come from the engine.
    Update(
        title="Tip: a late return can only use the new regime",
        when=date(2026, 12, 14),
        category="Tip",
        summary=("For people without business income, the old regime can be chosen only in a "
                 "return filed by the due date. A belated return filed after that is taxed "
                 "under the new regime, so if the old regime would save you tax, file on time "
                 "next year."),
        applies_to="Salaried and other non-business taxpayers",
        link="https://www.incometax.gov.in/iec/foportal/",
        link_label="e-Filing portal",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="Tip: missed 31 December? An updated return (ITR-U) is still possible",
        when=date(2026, 12, 14),
        category="Tip",
        summary=("After the belated-return date, income can still be reported with an updated "
                 "return (ITR-U), reported as available until 31 March 2031 for AY 2026-27. It "
                 "comes with additional tax on top of the tax due, and it cannot be used to claim "
                 "a refund or lower the tax already assessed."),
        applies_to="AY 2026-27, after 31 December 2026",
        link="https://www.incometax.gov.in/iec/foportal/",
        link_label="e-Filing portal",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="Tip: match your TDS with AIS and Form 26AS before filing",
        when=date(2026, 12, 14),
        category="Tip",
        summary=("The Annual Information Statement (AIS) and Form 26AS on the e-Filing portal "
                 "show the income and tax deducted that the department already knows about: "
                 "salary TDS, bank interest, dividends. Check that your return matches them, "
                 "including savings and FD interest, which people often forget."),
        applies_to="Everyone filing a return",
        link="https://www.incometax.gov.in/iec/foportal/",
        link_label="e-Filing portal",
        status="reported",
        checked_on=CHECKED,
    ),
    Update(
        title="Tip: a return is not complete until it is verified",
        when=date(2026, 12, 14),
        category="Tip",
        summary=("After filing, verify the return (Aadhaar OTP, net banking or a signed ITR-V "
                 "sent by post) within 30 days. An unverified return is treated as not filed."),
        applies_to="Everyone filing a return",
        link="https://www.incometax.gov.in/iec/foportal/",
        link_label="e-Filing portal",
        status="reported",
        checked_on=CHECKED,
    ),
)
