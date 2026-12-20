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

Also confirmed live 2026-12-19: Open Library's catalog comes from libraries,
so self-published / indie genre fiction that never got a library record
simply isn't in it, no matter how good the query is - that's what
app/googlebooks.py exists to catch as a fallback.
"""

import time
from dataclasses import dataclass

import httpx

from app.config import (
    OPENLIBRARY_BASE,
    OPENLIBRARY_COVERS_BASE,
    OPENLIBRARY_RATE_LIMIT_SECONDS,
    OPENLIBRARY_USER_AGENT,
)
from app.matching import score_candidate

# How many trailing-word-dropped retries to attempt when the first query
# comes back empty. Kept small: each attempt is its own rate-limited call,
# and build_search_query already handles the common noise patterns, so this
# is a safety net for the rest, not the primary strategy.
_MAX_FALLBACK_ATTEMPTS = 3


@dataclass
class OpenLibraryMatch:
    key: str
    title: str
    author: "str | None"
    cover_url: "str | None"
    summary: "str | None"
    subjects: list[str]
    confidence: float
    published_year: "int | None"


_last_call = 0.0


def _throttle() -> None:
    global _last_call
    elapsed = time.monotonic() - _last_call
    wait = OPENLIBRARY_RATE_LIMIT_SECONDS - elapsed
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def _search_docs(query: str, client: httpx.Client) -> list[dict]:
    _throttle()
    try:
        resp = client.get(
            f"{OPENLIBRARY_BASE}/search.json",
            params={
                "q": query,
                "limit": 5,
                "fields": "key,title,author_name,cover_i,subject,first_publish_year",
            },
            headers={"User-Agent": OPENLIBRARY_USER_AGENT},
            timeout=15.0,
        )
        resp.raise_for_status()
    except httpx.HTTPError:
        # A transient failure here (timeout, rate limit, 5xx) must not take
        # down the whole match batch - degrade to "no results" the same as
        # a genuine no-match, same hardening applied to googlebooks.py after
        # a real 429 there did exactly that (confirmed live 2026-12-19).
        return []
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
        score = score_candidate(query, title, author)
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
        published_year=best_doc.get("first_publish_year"),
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
