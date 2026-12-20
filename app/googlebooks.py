"""Thin client for the Google Books Volumes API: a fallback metadata source
for when Open Library comes up empty or low-confidence.

Confirmed live 2026-12-19: Open Library's catalog comes from libraries, so
self-published / indie genre fiction that never got a library record isn't
in it at all, regardless of query quality - a structural gap, not something
better parsing can fix. Google Books indexes much more of that long tail
(it ingests retailer/publisher listings, not just library catalogs).

Works keyless for moderate volume - no signup needed to start. An optional
GOOGLE_BOOKS_API_KEY raises the rate limit if a full-catalog crawl ever hits
it; conservatively throttled client-side either way since Google doesn't
publish a hard keyless quota to design against.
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

    resp = client.get(GOOGLE_BOOKS_BASE, params=params, timeout=15.0)
    resp.raise_for_status()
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
    )
