"""The two-phase crawl: ingest raw releases fast, match against Open Library
slowly (rate-limited to the indexer's own etiquette, so this can take hours
on a full catalog - see Tomefinder.md in the vault for why that is expected).
"""

from datetime import datetime, timezone

import httpx

from app.categories import map_subjects_to_category
from app.config import MATCH_CONFIDENCE_THRESHOLD
from app.db import SessionLocal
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


def ingest_releases(max_pages: "int | None" = None) -> dict:
    """Phase 1: pull raw releases from Prowlarr, store new ones, skip periodicals."""
    added = 0
    seen = 0
    skipped_periodical = 0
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
                existing = session.query(Release).filter_by(guid=guid).one_or_none()
                if existing:
                    existing.last_seen = datetime.now(timezone.utc)
                    continue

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


def match_unmatched_releases(limit: int = 200) -> dict:
    """Phase 2: for releases with no Book yet, query Open Library and attach one.

    A confident match reuses or creates a Book keyed on the Open Library work.
    Anything below MATCH_CONFIDENCE_THRESHOLD still gets a Book - shown bare,
    per Daniel's 2026-12-19 call not to hide real finds just for a bad match.

    Searches on build_search_query(raw_title) rather than the stored
    cleaned_query: Open Library's search reliably fails on a long, noisy
    string even when it has the exact book, so the search-specific query
    strips series/volume noise that clean_release_title deliberately keeps
    for display and dedup (confirmed live 2026-12-19).
    """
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

                if result and result.confidence >= MATCH_CONFIDENCE_THRESHOLD:
                    book = (
                        session.query(Book)
                        .filter_by(open_library_key=result.key)
                        .one_or_none()
                    )
                    if not book:
                        book = Book(
                            open_library_key=result.key,
                            title=result.title,
                            author=result.author,
                            cover_url=result.cover_url,
                            summary=result.summary,
                            category=map_subjects_to_category(result.subjects),
                            confidence=result.confidence,
                        )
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
