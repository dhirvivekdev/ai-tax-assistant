"""
api/tax_updates.py

The entries on the "Tax updates" page (/updates): new laws, forms, deadlines and Budget
changes, each with a link to the official place to read or confirm it.

Why this is data and not HTML: like the tax rules in engine/, every fact here has a date
and a source, and tests/test_tax_updates.py refuses an entry without them. Adding next
year's items is adding entries to UPDATES, not editing a page.

`status` is honest about how each entry was checked:
  "checked"  - read on the official page linked, on `checked_on`.
  "reported" - reported the same way by several tax publications; the official link is
               where to confirm it. The government sites refuse automated reading, so
               these could not be read there directly.

This page is information, not part of the calculation: nothing here feeds the engine.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from html import escape
from typing import Literal

Status = Literal["checked", "reported"]
Category = Literal["Deadline", "New law", "Forms", "Budget"]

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
                 "a late fee (reported as Rs 1,000 if total income is up to Rs 5 lakh, Rs 5,000 "
                 "above that). After that the only route is an updated return (ITR-U)."),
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
                 "rates under either regime for 2026-27. It also announced a one-time window for "
                 "small taxpayers to disclose foreign assets."),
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
)


def sorted_updates() -> list[Update]:
    """Newest first, deadlines by their date like everything else."""
    return sorted(UPDATES, key=lambda u: u.when, reverse=True)


def day_label(d: date) -> str:
    return f"{d.day} {d:%B %Y}"


def render(today: date) -> str:
    """The entries as HTML for updates.html. Everything taken from the data is escaped."""
    rows = []
    for u in sorted_updates():
        upcoming = u.category == "Deadline" and u.when >= today
        badge = ("<span class='badge ok'>Checked on the official page</span>" if u.status == "checked"
                 else "<span class='badge rep'>Reported · confirm at the link</span>")
        soon_class = " soon" if upcoming else ""
        soon_tag = "<span class='upcoming'>Coming up</span>" if upcoming else ""
        rows.append(
            f"<article class='item{soon_class}'>"
            f"<div class='meta'><span class='cat'>{escape(u.category)}</span>"
            f"<time datetime='{u.when.isoformat()}'>{day_label(u.when)}</time>{soon_tag}</div>"
            f"<h2>{escape(u.title)}</h2>"
            f"<p>{escape(u.summary)}</p>"
            f"<p class='foot'><b>Applies to:</b> {escape(u.applies_to)} · "
            f"<a href='{escape(u.link)}' rel='noopener' target='_blank'>{escape(u.link_label)} ↗</a>"
            f"<br>{badge} <span class='checked'>Last checked {day_label(u.checked_on)}</span></p>"
            f"</article>"
        )
    return "\n".join(rows)


def render_sites() -> str:
    return "\n".join(
        f"<li><a href='https://{escape(host)}/' rel='noopener' target='_blank'>{escape(host)}</a>"
        f" — {escape(what)}</li>"
        for host, what in OFFICIAL_SITES.items()
    )


def last_checked() -> date:
    return max(u.checked_on for u in UPDATES)
