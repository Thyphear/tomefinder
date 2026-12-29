"""The two-phase crawl: ingest raw releases fast, match against Open Library
and Google Books slowly (both rate-limited to their own etiquette, so this
can take hours on a full catalog - see Tomefinder.md in the vault for why
that is expected).
"""

import logging
import threading
import time
from datetime import datetime, timezone

import httpx
from sqlalchemy.exc import IntegrityError

from app.audible import search as audible_search
from app.audible import split_name
from app.categories import map_subjects_to_category
from app.config import AUDIBLE_RATE_LIMIT_SECONDS, MATCH_CONFIDENCE_THRESHOLD
from app.db import SessionLocal
from app.googlebooks import search as gb_search
from app.matching import extends_title
from app.models import Book, Release, ReleaseStatus
from app.openlibrary import search as ol_search
from app.parsing import build_search_query, clean_release_title, is_audio_fragment, is_probably_periodical
from app.prowlarr_client import iter_releases
from app.quality import is_foreign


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
    max_pages: "int | None" = None, stop_after_known: "int | None" = None, media: str = "ebook"
) -> dict:
    """Phase 1: pull raw releases from Prowlarr, store new ones, skip periodicals.

    stop_after_known ends the crawl early after that many already-stored
    releases in a row, i.e. once it has caught up with the last run.
    """
    with _crawl_lock:
        return _ingest(max_pages, stop_after_known, media)


def _ingest(max_pages: "int | None", stop_after_known: "int | None", media: str) -> dict:
    added = 0
    seen = 0
    skipped_periodical = 0
    skipped_fragment = 0
    known_in_a_row = 0
    # Pages shift while new releases arrive, so the same guid can come round
    # twice, and autoflush is off: the query below would not see the first one.
    this_run: set = set()
    session = SessionLocal()
    try:
        with httpx.Client() as client:
            for item in iter_releases(client, max_pages=max_pages, media=media):
                seen += 1
                raw_title = item.get("title", "")
                if is_probably_periodical(raw_title):
                    skipped_periodical += 1
                    continue

                if media == "audiobook" and is_audio_fragment(raw_title, item.get("size")):
                    skipped_fragment += 1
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

                release = new_release(item, media)
                session.add(release)
                added += 1
                if added % 200 == 0:
                    session.commit()
        session.commit()
    finally:
        session.close()
    return {"seen": seen, "added": added, "skipped_periodical": skipped_periodical, "skipped_fragment": skipped_fragment}


def new_release(item: dict, media: str) -> "Release | None":
    """An unsaved Release for an indexer item, or None if it isn't a whole book."""
    raw_title = item.get("title", "")
    if is_probably_periodical(raw_title):
        return None
    if media == "audiobook" and is_audio_fragment(raw_title, item.get("size")):
        return None
    return Release(
        media=media,
        guid=item["guid"],
        indexer_id=item.get("indexerId", 0),
        indexer_name=item.get("indexer", "unknown"),
        raw_title=raw_title,
        cleaned_query=clean_release_title(raw_title),
        download_url=item.get("downloadUrl", ""),
        size_bytes=item.get("size"),
        publish_date=_parse_publish_date(item.get("publishDate")),
        status=ReleaseStatus.new,
    )


def attach(book: Book, release: Release) -> None:
    """Puts a release on a card. One English release is enough to show it."""
    foreign = is_foreign(release.raw_title)
    if not foreign:
        book.foreign_only = False
    elif not book.releases:
        book.foreign_only = True
    release.book_id = book.id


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


def _match_audiobook(session, release: Release, client: httpx.Client) -> bool:
    """Attaches a Book from Audible, or a bare one. True if Audible matched."""
    result = audible_search(release.raw_title, client)
    time.sleep(AUDIBLE_RATE_LIMIT_SECONDS)
    matched = bool(result and result.confidence >= MATCH_CONFIDENCE_THRESHOLD)
    # Audiobooks get their own keys, so they never merge with the ebook.
    key = f"audio:asin:{result.asin}" if matched else f"audio:{release.cleaned_query.strip().lower()}"
    book = session.query(Book).filter_by(dedupe_key=key).one_or_none()
    if not book:
        book = Book(media="audiobook", dedupe_key=key, title=release.cleaned_query or release.raw_title, confidence=0.0)
        if not matched:
            author, title = split_name(release.raw_title)
            book.author = author
            book.title = title or book.title
        else:
            book.title = result.title
            book.author = result.author
            book.cover_url = result.cover_url
            book.summary = result.summary
            book.category = map_subjects_to_category(result.subjects)
            book.confidence = result.confidence
            book.published_year = result.published_year
        session.add(book)
        session.flush()
    attach(book, release)
    return matched


def match_release(session, release: Release, client: httpx.Client) -> bool:
    """Gives a release its card. True if a metadata source recognised it."""
    if release.media == "audiobook":
        return _match_audiobook(session, release, client)

    search_query = build_search_query(release.raw_title)

    result = ol_search(search_query, client)
    source = "openlibrary"

    if not result or result.confidence < MATCH_CONFIDENCE_THRESHOLD:
        gb_result = gb_search(search_query, client)
        if gb_result and (not result or gb_result.confidence > result.confidence):
            result = gb_result
            source = "googlebooks"

    if (
        result
        and result.confidence >= MATCH_CONFIDENCE_THRESHOLD
        and not extends_title(release.raw_title, result.title, result.author)
    ):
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
        found = True
    else:
        dedupe_key = release.cleaned_query.strip().lower()
        book = session.query(Book).filter_by(dedupe_key=dedupe_key).one_or_none()
        if not book:
            book = Book(
                dedupe_key=dedupe_key,
                media=release.media,
                title=release.cleaned_query or release.raw_title,
                author=None,
                cover_url=None,
                summary=None,
                category=None,
                confidence=0.0,
            )
            session.add(book)
            session.flush()
        found = False

    attach(book, release)
    return found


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
                try:
                    if match_release(session, release, client):
                        matched += 1
                    else:
                        bare += 1
                    session.commit()
                except IntegrityError:  # a live search added the same card
                    session.rollback()
    finally:
        session.close()
    return {"matched": matched, "bare": bare}
