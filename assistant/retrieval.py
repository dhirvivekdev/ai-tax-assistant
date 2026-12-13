"""
assistant/retrieval.py

The retrieval half of RAG (retrieval-augmented generation): given the user's question,
find the few knowledge-base entries (assistant/knowledge.py) that are about it. The
model is then handed those entries, with their official links, and answers from them
instead of from memory.

How the search works: BM25, the ranking formula classic search engines use.
  - Split the question and every entry into words ("tokens").
  - A word counts for more if it is RARE across the entries ("belated" appears in one,
    "tax" in nearly all, so matching "belated" means much more). That is the IDF part.
  - Repeats of a word in one entry help, but less and less (saturation, k1), and long
    entries are not favoured just for being long (length normalisation, b).

Why not embeddings and a vector database? With a dozen entries, keyword search is exact,
instant, free, has no extra service to run, and you can explain every score by hand.
Embeddings pay off with thousands of documents phrased differently from the questions.
The search sits behind one function, `search`, so swapping the method later changes
nothing else. A short synonym list covers the common mismatches ("late" -> "belated").

Pure: no I/O, no network, no clock (today's date is passed in).
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date

from .knowledge import UPDATES, Update

K1 = 1.5     # how quickly repeats of a word stop adding score
B = 0.75     # how much long entries are scaled down

_STOP = frozenset(
    "a an and are as at be by can do does for from has have how i if in is it its me my "
    "of on or so that the this to was what when where which who will with you your".split()
)

# A user's word -> words the entries use for the same idea.
_SYNONYMS: dict[str, tuple[str, ...]] = {
    "late": ("belated",),
    "missed": ("belated",),
    "deadline": ("due", "date", "last"),
    "correct": ("revise", "revised"),
    "mistake": ("revise", "revised"),
    "fix": ("revise", "revised"),
    "slab": ("rates",),
    "rate": ("slabs",),
    "law": ("act",),
    "itr": ("return", "form"),
    "verify": ("verified",),
    "tds": ("ais", "26as"),
    "advice": ("tip",),
    "suggestion": ("tip",),
}


def tokens(text: str) -> list[str]:
    """Lower-case words, stop words dropped, a plural 's' folded ("returns" -> "return")."""
    out = []
    for word in re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower()):
        if word in _STOP:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return out


def _expand(query_tokens: list[str]) -> list[str]:
    expanded = list(query_tokens)
    for t in query_tokens:
        expanded.extend(tokens(" ".join(_SYNONYMS.get(t, ()))))
    return list(dict.fromkeys(expanded))        # unique, order kept


def _text(u: Update) -> str:
    # The title counts twice: it says what the entry is about most directly.
    return f"{u.title} {u.title} {u.category} {u.applies_to} {u.summary}"


@dataclass(frozen=True)
class Hit:
    entry: Update
    score: float


def search(query: str, entries: tuple[Update, ...] = UPDATES, limit: int = 3) -> list[Hit]:
    """The entries most about `query`, best first. Entries sharing no word are left out."""
    docs = [Counter(tokens(_text(u))) for u in entries]
    if not docs:
        return []
    lengths = [sum(d.values()) for d in docs]
    avg_len = sum(lengths) / len(lengths)
    n = len(docs)

    hits = []
    for entry, doc, length in zip(entries, docs, lengths):
        score = 0.0
        for term in _expand(tokens(query)):
            tf = doc.get(term, 0)
            if not tf:
                continue
            df = sum(1 for d in docs if term in d)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            score += idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * length / avg_len))
        if score > 0:
            hits.append(Hit(entry, score))
    hits.sort(key=lambda h: h.score, reverse=True)
    return hits[:limit]


def upcoming_deadlines(today: date, entries: tuple[Update, ...] = UPDATES) -> list[Update]:
    """Deadlines that have not passed yet, soonest first."""
    return sorted((u for u in entries if u.category == "Deadline" and u.when >= today),
                  key=lambda u: u.when)


def as_tool_result(query: str, today: date) -> dict:
    """What the model receives from search_tax_updates: the matching entries, any
    deadline still ahead, and the rules for using them."""
    def entry(u: Update) -> dict:
        return {
            "title": u.title, "category": u.category, "date": u.when.isoformat(),
            "summary": u.summary, "applies_to": u.applies_to,
            "link": u.link, "link_label": u.link_label,
            "status": u.status, "checked_on": u.checked_on.isoformat(),
        }

    return {
        "query": query,
        "today": today.isoformat(),
        "matches": [entry(h.entry) for h in search(query)],
        "upcoming_deadlines": [entry(u) for u in upcoming_deadlines(today)],
        "how_to_use": (
            "Answer only from these entries and give the link for each fact. If an entry's "
            "status is 'reported', say it should be confirmed at the link. If nothing "
            "matches, say the site's updates do not cover it; do not answer from memory. "
            "These are information, not calculations: never use them to work out a tax amount."
        ),
    }
