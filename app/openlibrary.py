"""Thin client for Open Library's free search API: match a cleaned release
query to a real book, pulling a cover URL and summary along with it.

Rate-limited to one request per OPENLIBRARY_RATE_LIMIT_SECONDS (default 1s)
per Open Library's own etiquette guidance for unauthenticated use - no API
key exists to enforce this, so it is enforced client-side.
"""

import difflib
import time
from dataclasses import dataclass

import httpx

from app.config import (
    OPENLIBRARY_BASE,
    OPENLIBRARY_COVERS_BASE,
    OPENLIBRARY_RATE_LIMIT_SECONDS,
    OPENLIBRARY_USER_AGENT,
)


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


def _score(query: str, title: str, author: str | None) -> float:
    candidate = f"{title} {author or ''}".lower()
    return difflib.SequenceMatcher(None, query.lower(), candidate).ratio()


def search(query: str, client: httpx.Client) -> "OpenLibraryMatch | None":
    if not query:
        return None

    _throttle()
    resp = client.get(
        f"{OPENLIBRARY_BASE}/search.json",
        params={"q": query, "limit": 5, "fields": "key,title,author_name,cover_i,subject"},
        headers={"User-Agent": OPENLIBRARY_USER_AGENT},
        timeout=15.0,
    )
    resp.raise_for_status()
    docs = resp.json().get("docs", [])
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