"""Grab + the ABR-arr-style auto-retry/blacklist loop on a bad release.

A webhook call reporting failure for one release is NOT the same as the book
being unavailable: it just means that particular candidate release died.
_next_candidate walks to the next untried Release for the same Book instead
of giving up, same behavior ABR-arr already has for audiobooks.
"""

import re

import httpx
from sqlalchemy.orm import Session

from app.matching import normalize
from app.models import Book, Release, ReleaseStatus
from app.naming import canonical_name
from app.parsing import is_audio_fragment
from app.prowlarr_client import ReleaseExpired, fetch_nzb, refresh_download_url
from app.sabnzbd_client import add_nzb


class NoReleaseAvailable(Exception):
    pass


# Failures the mover script reports that are our problem, not the release's.
LOCAL_FAILURES = ("Move to ", "complete_dir missing")

# failed release id -> the release grabbed in its place, for the status poll.
retries: dict = {}


def reset_not_found_releases(session: Session) -> int:
    """Releases marked gone only because the old single exact-name search
    could not find them.
    """
    count = (
        session.query(Release)
        .filter(Release.status == ReleaseStatus.failed, Release.fail_reason.like("%no longer found on indexer%"))
        .update({Release.status: ReleaseStatus.new, Release.fail_reason: None}, synchronize_session=False)
    )
    session.commit()
    return count


def purge_audio_fragments(session: Session) -> int:
    """Drops stored audiobook fragments that were never tried, and any card
    left with nothing behind it.
    """
    query = session.query(Release).filter(Release.media == "audiobook", Release.status == ReleaseStatus.new)
    junk = [r for r in query if is_audio_fragment(r.raw_title, r.size_bytes)]
    book_ids = {r.book_id for r in junk if r.book_id}
    for release in junk:
        session.delete(release)
    session.flush()
    for book_id in book_ids:
        if not session.query(Release.id).filter(Release.book_id == book_id).first():
            session.query(Book).filter(Book.id == book_id).delete(synchronize_session=False)
    session.commit()
    return len(junk)


def blacklist_dead_releases(session: Session) -> int:
    """Releases SABnzbd already reported as not downloadable, from before those
    were blacklisted.
    """
    count = (
        session.query(Release)
        .filter(Release.status == ReleaseStatus.failed, Release.fail_reason.like("%sabnzbd.org/not-complete%"))
        .update({Release.status: ReleaseStatus.blacklisted}, synchronize_session=False)
    )
    session.commit()
    return count


def redact(text: str) -> str:
    """HTTP errors quote the full request URL, API keys included."""
    return re.sub(r"(?i)\b(apikey|api_key|link|r)=[^&\s'\"]+", r"\1=REDACTED", text)


def reset_forbidden_releases(session: Session) -> int:
    """Releases that failed only because the indexer refused our old client name
    go back to untried. Clearing fail_reason also drops the key stored in it.
    """
    count = (
        session.query(Release)
        .filter(Release.status == ReleaseStatus.failed, Release.fail_reason.like("%403 Forbidden%"))
        .update({Release.status: ReleaseStatus.new, Release.fail_reason: None}, synchronize_session=False)
    )
    session.commit()
    return count


def _strip_nzb_extension(title: str) -> str:
    """SAB_FILENAME (what the mover script sends) is the uploaded NZB's own
    filename, .nzb extension included - confirmed live 2026-12-20 that
    raw_title never has one, so every lookup against it needs this first.
    """
    return title[: -len(".nzb")] if title.lower().endswith(".nzb") else title


def find_release_by_reported_title(session: Session, title: str, media: str = "ebook") -> "Release | None":
    name = _strip_nzb_extension(title)
    exact = (
        session.query(Release)
        .filter(Release.raw_title == name, Release.media == media)
        # Two indexers can carry the same title; the one downloading wins.
        .order_by((Release.status == ReleaseStatus.grabbing).desc(), Release.id.desc())
        .first()
    )
    if exact:
        return exact
    # SABnzbd can rewrite punctuation and spaces in a job name.
    downloading = session.query(Release).filter(
        Release.status == ReleaseStatus.grabbing, Release.media == media
    )
    return next((r for r in downloading if normalize(r.raw_title) == normalize(name)), None)


def _next_candidate(session: Session, book_id: int) -> "Release | None":
    return (
        session.query(Release)
        .filter(Release.book_id == book_id, Release.status == ReleaseStatus.new)
        # Releases that have never errored go first, so one that keeps failing
        # to fetch can't block the others.
        .order_by(Release.fail_reason.isnot(None), Release.id)
        .first()
    )


def _do_grab(session: Session, release: Release, client: httpx.Client) -> None:
    """Fetches the release's NZB and pushes it to SABnzbd. A fetch/push error
    says nothing about the release itself, so it goes back to "new" (with the
    reason recorded) and can be retried. Only a release that is gone from the
    indexer is marked failed.

    Always re-searches for a fresh download URL first rather than trusting
    the one stored at ingest time - confirmed live 2026-12-20 that it goes
    stale within roughly an hour (see refresh_download_url's docstring).
    """
    release.status = ReleaseStatus.grabbing
    session.commit()
    try:
        fresh_url = refresh_download_url(
            release.guid, release.indexer_id, release.raw_title, client, release.media
        )
        nzb_bytes = fetch_nzb(fresh_url, client)
        add_nzb(nzb_bytes, f"{release.raw_title}.nzb", client, release.media)
    except (httpx.HTTPError, RuntimeError) as e:
        release.status = ReleaseStatus.failed if isinstance(e, ReleaseExpired) else ReleaseStatus.new
        release.fail_reason = redact(str(e))
        session.commit()
        raise


def grab_book(session: Session, book_id: int, client: httpx.Client) -> Release:
    """Grabs the first untried release for a book. Raises NoReleaseAvailable
    if every release for this book has already failed or been blacklisted.
    """
    release = _next_candidate(session, book_id)
    if not release:
        raise NoReleaseAvailable(f"No ungrabbed release left for book {book_id}")

    _do_grab(session, release, client)
    return release


def canonical_name_for_release(session: Session, title: str) -> "str | None":
    """Looks up the Release the mover script's reported title refers to and
    returns the clean "Author - Title Year" name its Book should be filed
    under, or None if there's no match or the matched Book has no useful
    metadata to build one from (a bare, unmatched release).
    """
    release = find_release_by_reported_title(session, title)
    if not release or not release.book:
        return None
    book = release.book
    if not book.author and not book.published_year:
        return None
    return canonical_name(book.author, book.title, book.published_year)


def handle_webhook(
    session: Session, title: str, status: str, reason: "str | None", media: str = "ebook"
) -> dict:
    """Matches the SABnzbd script's reported title back to a Release (same
    raw_title convention ABR-arr already uses: the NZB filename SABnzbd
    reports is, in practice, the release title Prowlarr gave us).
    """
    release = find_release_by_reported_title(session, title, media)
    if not release:
        return {"status": "ignored", "reason": "no matching release found", "title": title}

    if status == "completed":
        release.status = ReleaseStatus.downloaded
        session.commit()
        return {"status": "ok", "release_id": release.id}

    local = (reason or "").startswith(LOCAL_FAILURES)
    release.status = ReleaseStatus.failed if local else ReleaseStatus.blacklisted
    release.fail_reason = reason
    session.commit()

    retry_release = _next_candidate(session, release.book_id) if release.book_id else None
    if not retry_release:
        return {"status": "ok", "release_id": release.id, "retry": "none_left"}

    try:
        with httpx.Client() as client:
            retries[release.id] = retry_release.id
            _do_grab(session, retry_release, client)
    except (httpx.HTTPError, RuntimeError):
        return {"status": "ok", "release_id": release.id, "retry": "also_failed", "retry_release_id": retry_release.id}

    return {"status": "ok", "release_id": release.id, "retry": "grabbing", "retry_release_id": retry_release.id}
