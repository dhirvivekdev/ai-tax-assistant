"""
api/tax_updates.py

Renders the "Tax updates" page (/updates) from the entries in assistant/knowledge.py,
the same entries the assistant searches. Everything taken from the data is escaped.
"""

from __future__ import annotations

from datetime import date
from html import escape

from assistant.knowledge import OFFICIAL_SITES, UPDATES, Update  # noqa: F401  (re-exported)


def sorted_updates(tips: bool = False) -> list[Update]:
    """News newest first (deadlines by their date like everything else), or the tips."""
    chosen = [u for u in UPDATES if (u.category == "Tip") == tips]
    return sorted(chosen, key=lambda u: u.when, reverse=True)


def day_label(d: date) -> str:
    return f"{d.day} {d:%B %Y}"


def render(today: date, tips: bool = False) -> str:
    """The news (or the tips) as HTML for updates.html. Everything taken from the data is
    escaped."""
    rows = []
    for u in sorted_updates(tips):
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
