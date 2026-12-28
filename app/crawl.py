"""The two-phase crawl: ingest raw releases fast, match against Open Library
and Google Books slowly (both rate-limited to their own etiquette, so this
can take hours on a full catalog - see Tomefinder.md in the vault for why
that is expected).
"""

import logging
import threading
from datetime import datetime, timezone

import httpx

from app.categories import map_subjects_to_category
from app.config import MATCH_CONFIDENCE_THRESHOLD
from app.db import SessionLocal
from app.googlebooks import search as gb_search
from app.models import Book, Release, ReleaseStatus
from app.openlibrary import search as ol_search
from app.parsing import build_search_query, clean_release_title, is_probably_periodical
from app.prowlarr_client import iter_ebook_releases


def _parse_publish_date(value: "str | None"):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


log = logging.getLogger("uvicorn.error")

# One crawl phase at a time, whether the scheduler or an admin call started it.
_crawl_lock = threading.Lock()


def ingest_releases(
    max_pages: "int | None" = None, stop_after_known: "int | None" = None
) -> dict:
    """Phase 1: pull raw releases from Prowlarr, store new ones, skip periodicals.

    stop_after_known ends the crawl early after that many already-stored
    releases in a row, i.e. once it has caught up with the last run.
    """
    with _crawl_lock:
        return _ingest(max_pages, stop_after_known)


def _ingest(max_pages: "int | None", stop_after_known: "int | None") -> dict:
    added = 0
    seen = 0
    skipped_periodical = 0
    known_in_a_row = 0
    # Pages shift while new releases arrive, so the same guid can come round
    # twice, and autoflush is off: the query below would not see the first one.
    this_run: set = set()
    session = SessionLocal()
    try:
        with httpx.Client() as client:
            for item in iter_ebook_releases(client, max_pages=max_pages):
                seen += 1
                raw_title = item.get("title", "")
                if is_probably_periodical(raw_title):
                    skipped_periodical += 1
                    continue

                guid = item["guid"]
                if guid in this_run:
                    continue
                this_run.add(guid)

                existing = session.query(Release).filter_by(guid=guid).one_or_none()
                if existing:
                    existing.last_seen = datetime.now(timezone.utc)
                    known_in_a_row += 1
                    if stop_after_known and known_in_a_row >= stop_after_known:
                        break
                    continue
                known_in_a_row = 0

                release = Release(
                    guid=guid,
                    indexer_id=item.get("indexerId", 0),
                    indexer_name=item.get("indexer", "unknown"),
                    raw_title=raw_title,
                    cleaned_query=clean_release_title(raw_title),
                    download_url=item.get("downloadUrl", ""),
                    size_bytes=item.get("size"),
                    publish_date=_parse_publish_date(item.get("publishDate")),
                    status=ReleaseStatus.new,
                )
                session.add(release)
                added += 1
                if added % 200 == 0:
                    session.commit()
        session.commit()
    finally:
        session.close()
    return {"seen": seen, "added": added, "skipped_periodical": skipped_periodical}


def _book_from_openlibrary(result) -> Book:
    return Book(
        open_library_key=result.key,
        title=result.title,
        author=result.author,
        cover_url=result.cover_url,
        summary=result.summary,
        category=map_subjects_to_category(result.subjects),
        confidence=result.confidence,
        published_year=result.published_year,
    )


def _book_from_googlebooks(result) -> Book:
    return Book(
        google_books_id=result.volume_id,
        title=result.title,
        author=result.author,
        cover_url=result.cover_url,
        summary=result.summary,
        category=map_subjects_to_category(result.categories),
        confidence=result.confidence,
        published_year=result.published_year,
    )


def match_unmatched_releases(limit: int = 200) -> dict:
    """Phase 2: for releases with no Book yet, query Open Library (then Google
    Books as a fallback) and attach one.

    A confident match reuses or creates a Book keyed on the source's own id.
    Anything below MATCH_CONFIDENCE_THRESHOLD from both sources still gets a
    Book - shown bare, per Daniel's 2026-12-19 call not to hide real finds
    just for a bad match.

    Tries Open Library first; Google Books only runs when Open Library comes
    back empty or under threshold. Open Library's catalog comes from
    libraries and simply never has self-published/indie genre fiction no
    matter how good the query is - Google Books indexes much more of that
    long tail (confirmed live 2026-12-19).

    Searches on build_search_query(raw_title) rather than the stored
    cleaned_query: both sources' search reliably fails on a long, noisy
    string even when they have the exact book, so the search-specific query
    strips series/volume noise that clean_release_title deliberately keeps
    for display and dedup.
    """
    with _crawl_lock:
        return _match(limit)


def _match(limit: int) -> dict:
    matched = 0
    bare = 0
    session = SessionLocal()
    try:
        releases = (
            session.query(Release).filter(Release.book_id.is_(None)).limit(limit).all()
        )
        with httpx.Client() as client:
            for release in releases:
                search_query = build_search_query(release.raw_title)

                result = ol_search(search_query, client)
                source = "openlibrary"

                if not result or result.confidence < MATCH_CONFIDENCE_THRESHOLD:
                    gb_result = gb_search(search_query, client)
                    if gb_result and (not result or gb_result.confidence > result.confidence):
                        result = gb_result
                        source = "googlebooks"

                if result and result.confidence >= MATCH_CONFIDENCE_THRESHOLD:
                    if source == "openlibrary":
                        book = (
                            session.query(Book)
                            .filter_by(open_library_key=result.key)
                            .one_or_none()
                        )
                        if not book:
                            book = _book_from_openlibrary(result)
                            session.add(book)
                            session.flush()
                    else:
                        book = (
                            session.query(Book)
                            .filter_by(google_books_id=result.volume_id)
                            .one_or_none()
                        )
                        if not book:
                            book = _book_from_googlebooks(result)
                            session.add(book)
                            session.flush()
                    matched += 1
                else:
                    dedupe_key = release.cleaned_query.strip().lower()
                    book = session.query(Book).filter_by(dedupe_key=dedupe_key).one_or_none()
                    if not book:
                        book = Book(
                            dedupe_key=dedupe_key,
                            title=release.cleaned_query or release.raw_title,
                            author=None,
                            cover_url=None,
                            summary=None,
                            category=None,
                            confidence=0.0,
                        )
                        session.add(book)
                        session.flush()
                    bare += 1

                release.book_id = book.id
                session.commit()
    finally:
        session.close()
    return {"matched": matched, "bare": bare}
