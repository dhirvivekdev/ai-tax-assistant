"""
tests/test_tax_updates.py

The "Tax updates" page states facts about the law, so its entries are held to the same
standard as the tax rules: every one names an official source and a date it was checked.
"""

from __future__ import annotations

from datetime import date
from urllib.parse import urlparse

import pytest
from fastapi.testclient import TestClient

from api import tax_updates
from api.main import app
from api.tax_updates import OFFICIAL_SITES, UPDATES, Update  # the entries live in assistant/knowledge.py


@pytest.mark.parametrize("u", UPDATES, ids=lambda u: u.title[:40])
def test_every_entry_links_to_an_official_site_over_https(u: Update):
    link = urlparse(u.link)
    assert link.scheme == "https"
    assert link.hostname in OFFICIAL_SITES, f"{u.link} is not an official site"


@pytest.mark.parametrize("u", UPDATES, ids=lambda u: u.title[:40])
def test_every_entry_is_complete_and_dated(u: Update):
    assert u.title.strip() and u.summary.strip() and u.applies_to.strip() and u.link_label.strip()
    assert u.status in ("checked", "reported")
    assert u.category in ("Deadline", "New law", "Forms", "Budget", "Tip")
    assert isinstance(u.when, date) and isinstance(u.checked_on, date)


def test_tips_carry_no_rupee_amounts():
    """Tips are general advice. An amount someone owes or saves comes only from the engine."""
    from assistant.guard import figures_in
    for u in UPDATES:
        if u.category == "Tip":
            assert not figures_in(u.title + " " + u.summary), u.title


def test_tips_have_their_own_section():
    assert all(u.category == "Tip" for u in tax_updates.sorted_updates(tips=True))
    assert all(u.category != "Tip" for u in tax_updates.sorted_updates())
    assert tax_updates.sorted_updates(tips=True)


def test_titles_are_unique():
    titles = [u.title for u in UPDATES]
    assert len(titles) == len(set(titles))


def test_newest_first():
    dates = [u.when for u in tax_updates.sorted_updates()]
    assert dates == sorted(dates, reverse=True)


def test_a_deadline_still_ahead_is_marked_coming_up():
    html = tax_updates.render(today=date(2026, 12, 14))
    assert html.count("Coming up</span>") == 1          # 31 Dec 2026 belated-return date
    assert tax_updates.render(today=date(2027, 1, 1)).count("Coming up</span>") == 0


def test_text_from_the_data_is_escaped(monkeypatch):
    bad = Update(title="<script>x</script>", when=date(2026, 1, 1), category="Budget",
                 summary="a & b", applies_to="now", link="https://www.incometax.gov.in/'>",
                 link_label="here", status="reported", checked_on=date(2026, 1, 1))
    monkeypatch.setattr(tax_updates, "UPDATES", (bad,))
    html = tax_updates.render(today=date(2026, 1, 1))
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "a &amp; b" in html and "'>'" not in html


def test_page_is_served_with_entries_and_the_calculator_year():
    with TestClient(app) as client:
        r = client.get("/updates")
    assert r.status_code == 200
    page = r.text
    assert "{{" not in page                              # every placeholder filled
    assert "AY 2026-27" in page
    for u in UPDATES:
        assert u.link.replace("&", "&amp;") in page
    assert "www.incometax.gov.in" in page


def test_home_page_links_to_the_updates():
    with TestClient(app) as client:
        assert 'href="/updates"' in client.get("/").text
