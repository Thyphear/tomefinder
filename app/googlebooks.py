"""Thin client for the Google Books Volumes API: a fallback metadata source
for when Open Library comes up empty or low-confidence.

Confirmed live 2026-12-19: Open Library's catalog comes from libraries, so
self-published / indie genre fiction that never got a library record isn't
in it at all, regardless of query quality - a structural gap, not something
better parsing can fix. Google Books indexes much more of that long tail
(it ingests retailer/publisher listings, not just library catalogs).

Requires GOOGLE_BOOKS_API_KEY to return anything at all: confirmed live
2026-12-19 that Google's keyless tier has a hard zero-query daily quota
(every call 429s with "Queries per day" limit 0), not "moderate volume" as
first assumed before testing against the real endpoint. Without a key this
client quietly returns no match for every query rather than erroring, so the
app still runs - it just gets no benefit from this source until a key is set.
"""

import time
from dataclasses import dataclass

import httpx

from app.config import GOOGLE_BOOKS_API_KEY, GOOGLE_BOOKS_RATE_LIMIT_SECONDS
from app.matching import score_candidate

GOOGLE_BOOKS_BASE = "https://www.googleapis.com/books/v1/volumes"


@dataclass
class GoogleBooksMatch:
    volume_id: str
    title: str
    author: "str | None"
    cover_url: "str | None"
    summary: "str | None"
    categories: list[str]
    confidence: float
    published_year: "int | None"


def _parse_year(published_date: "str | None") -> "int | None":
    """publishedDate comes as "YYYY", "YYYY-MM" or "YYYY-MM-DD"."""
    if not published_date:
        return None
    try:
        return int(published_date[:4])
    except ValueError:
        return None


_last_call = 0.0


def _throttle() -> None:
    global _last_call
    elapsed = time.monotonic() - _last_call
    wait = GOOGLE_BOOKS_RATE_LIMIT_SECONDS - elapsed
    if wait > 0:
        time.sleep(wait)
    _last_call = time.monotonic()


def search(query: str, client: httpx.Client) -> "GoogleBooksMatch | None":
    if not query:
        return None

    _throttle()
    params = {"q": query, "maxResults": 5}
    if GOOGLE_BOOKS_API_KEY:
        params["key"] = GOOGLE_BOOKS_API_KEY

    try:
        resp = client.get(GOOGLE_BOOKS_BASE, params=params, timeout=15.0)
        resp.raise_for_status()
    except httpx.HTTPError:
        # Confirmed live 2026-12-19: Google's keyless tier has a hard zero-
        # query daily quota, not "moderate volume" as first assumed - every
        # call 429s without GOOGLE_BOOKS_API_KEY set. Degrade to "no match
        # from this source" rather than take down the whole match batch, the
        # same way a real no-match result is handled.
        return None

    items = resp.json().get("items") or []
    if not items:
        return None

    best_item = None
    best_title = ""
    best_author = None
    best_score = 0.0
    for item in items:
        info = item.get("volumeInfo", {})
        title = info.get("title", "")
        authors = info.get("authors") or []
        author = authors[0] if authors else None
        score = score_candidate(query, title, author)
        if score > best_score:
            best_score = score
            best_item = item
            best_title = title
            best_author = author

    if best_item is None:
        return None

    info = best_item.get("volumeInfo", {})
    image_links = info.get("imageLinks") or {}
    cover_url = image_links.get("thumbnail") or image_links.get("smallThumbnail")
    if cover_url:
        cover_url = cover_url.replace("http://", "https://")

    return GoogleBooksMatch(
        volume_id=best_item.get("id", ""),
        title=best_title,
        author=best_author,
        cover_url=cover_url,
        summary=info.get("description"),
        categories=info.get("categories") or [],
        confidence=best_score,
        published_year=_parse_year(info.get("publishedDate")),
    )
