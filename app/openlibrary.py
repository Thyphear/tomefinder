"""Thin client for Open Library's free search API: match a cleaned release
query to a real book, pulling a cover URL and summary along with it.

Rate-limited to one request per OPENLIBRARY_RATE_LIMIT_SECONDS (default 1s)
per Open Library's own etiquette guidance for unauthenticated use - no API
key exists to enforce this, so it is enforced client-side.

Confirmed live 2026-12-19: Open Library's search reliably returns zero
results for a long, noisy query even when it has the exact book under a
shorter form of the same string (e.g. "Maurice Gee Salt 01 Salt" -> nothing,
"Maurice Gee Salt" -> exact hit). build_search_query() in parsing.py already
trims most of this noise structurally, but as a bounded safety net this
client also retries with trailing words progressively dropped if the first
attempt comes back empty.
"""

import difflib
import re
import time
from dataclasses import dataclass

import httpx

from app.config import (
    OPENLIBRARY_BASE,
    OPENLIBRARY_COVERS_BASE,
    OPENLIBRARY_RATE_LIMIT_SECONDS,
    OPENLIBRARY_USER_AGENT,
)

# How many trailing-word-dropped retries to attempt when the first query
# comes back empty. Kept small: each attempt is its own rate-limited call,
# and build_search_query already handles the common noise patterns, so this
# is a safety net for the rest, not the primary strategy.
_MAX_FALLBACK_ATTEMPTS = 3


@dataclass
class OpenLibraryMatch:
    key: str
    title: str
    author: str | None
    cover_url: str | None
    summary: str | None
    subjects: list[str]
    confidence: float


_last_call = 0.0


def _throttle() -> None:
    global _last_call
    elapsed = time.monotonic() - _last_call
    wait = OPENLIBRARY_RATE_LIMIT_SECONDS - elapsed
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def _normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def _score(query: str, title: str, author: "str | None") -> float:
    """Confidence that (title, author) is the book the query means.

    Open Library's own field order ("title author") doesn't match ours
    ("author title"), and a plain single-order comparison silently rejected
    real, exact matches over word order alone (confirmed live 2026-12-19:
    "dennis lehane shutter island" vs "Shutter Island"/"Dennis Lehane" scored
    0.5 on a single order). Scored both orders and keep the higher one, and
    short-circuit to a perfect score when the query is a literal match
    (ignoring case/punctuation) in either order, so an exact hit is never
    left to chance on string-similarity rounding.
    """
    title_author = f"{title} {author or ''}"
    author_title = f"{author or ''} {title}"

    norm_query = _normalize(query)
    if norm_query in (_normalize(title_author), _normalize(author_title)):
        return 1.0

    query_lower = query.lower()
    return max(
        difflib.SequenceMatcher(None, query_lower, title_author.lower()).ratio(),
        difflib.SequenceMatcher(None, query_lower, author_title.lower()).ratio(),
    )


def _search_docs(query: str, client: httpx.Client) -> list[dict]:
    _throttle()
    resp = client.get(
        f"{OPENLIBRARY_BASE}/search.json",
        params={"q": query, "limit": 5, "fields": "key,title,author_name,cover_i,subject"},
        headers={"User-Agent": OPENLIBRARY_USER_AGENT},
        timeout=15.0,
    )
    resp.raise_for_status()
    return resp.json().get("docs", [])


def search(query: str, client: httpx.Client) -> "OpenLibraryMatch | None":
    if not query:
        return None

    docs = _search_docs(query, client)

    if not docs:
        words = query.split()
        for cutoff in range(len(words) - 1, max(len(words) - 1 - _MAX_FALLBACK_ATTEMPTS, 1), -1):
            trial = " ".join(words[:cutoff])
            docs = _search_docs(trial, client)
            if docs:
                break

    if not docs:
        return None

    best_doc = None
    best_title = ""
    best_author = None
    best_score = 0.0
    for doc in docs:
        title = doc.get("title", "")
        authors = doc.get("author_name") or []
        author = authors[0] if authors else None
        score = _score(query, title, author)
        if score > best_score:
            best_score = score
            best_doc = doc
            best_title = title
            best_author = author

    if best_doc is None:
        return None

    cover_id = best_doc.get("cover_i")
    cover_url = f"{OPENLIBRARY_COVERS_BASE}/b/id/{cover_id}-L.jpg" if cover_id else None
    work_key = best_doc.get("key")
    summary = _fetch_summary(work_key, client) if work_key else None

    return OpenLibraryMatch(
        key=work_key,
        title=best_title,
        author=best_author,
        cover_url=cover_url,
        summary=summary,
        subjects=best_doc.get("subject") or [],
        confidence=best_score,
    )


def _fetch_summary(work_key: str, client: httpx.Client) -> "str | None":
    _throttle()
    try:
        resp = client.get(
            f"{OPENLIBRARY_BASE}{work_key}.json",
            headers={"User-Agent": OPENLIBRARY_USER_AGENT},
            timeout=15.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError:
        return None

    data = resp.json()
    desc = data.get("description")
    if isinstance(desc, dict):
        return desc.get("value")
    if isinstance(desc, str):
        return desc
    return None
