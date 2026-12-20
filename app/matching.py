"""Shared confidence scoring between metadata sources (Open Library, Google
Books, any future source): how confident we are that (title, author) is the
book a cleaned release query means.

Pulled out of app/openlibrary.py so both sources score matches the same way -
confidence numbers need to mean the same thing regardless of which source
found the book, since crawl.py compares them directly to pick the better one.
"""

import difflib
import re


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def score_candidate(query: str, title: str, author: "str | None") -> float:
    """Confidence that (title, author) is the book the query means.

    A source's own field order ("title author") doesn't always match ours
    ("author title"), and comparing only one order silently rejected real,
    exact matches over word order alone (confirmed live 2026-12-19:
    "dennis lehane shutter island" vs "Shutter Island"/"Dennis Lehane" scored
    0.5 on a single order). Scores both orders and keeps the higher one, and
    short-circuits to a perfect score when the query is a literal match
    (ignoring case/punctuation) in either order, so an exact hit is never
    left to chance on string-similarity rounding.
    """
    title_author = f"{title} {author or ''}"
    author_title = f"{author or ''} {title}"

    norm_query = normalize(query)
    if norm_query in (normalize(title_author), normalize(author_title)):
        return 1.0

    query_lower = query.lower()
    return max(
        difflib.SequenceMatcher(None, query_lower, title_author.lower()).ratio(),
        difflib.SequenceMatcher(None, query_lower, author_title.lower()).ratio(),
    )
