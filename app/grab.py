"""Grab + the ABR-arr-style auto-retry/blacklist loop on a bad release.

A webhook call reporting failure for one release is NOT the same as the book
being unavailable: it just means that particular candidate release died.
_next_candidate walks to the next untried Release for the same Book instead
of giving up, same behavior ABR-arr already has for audiobooks.
"""

import httpx
from sqlalchemy.orm import Session

from app.models import Release, ReleaseStatus
from app.naming import canonical_name
from app.prowlarr_client import fetch_nzb, refresh_download_url
from app.sabnzbd_client import add_nzb


class NoReleaseAvailable(Exception):
    pass


def _strip_nzb_extension(title: str) -> str:
    """SAB_FILENAME (what the mover script sends) is the uploaded NZB's own
    filename, .nzb extension included - confirmed live 2026-12-20 that
    raw_title never has one, so every lookup against it needs this first.
    """
    return title[: -len(".nzb")] if title.lower().endswith(".nzb") else title


def find_release_by_reported_title(session: Session, title: str) -> "Release | None":
    return (
        session.query(Release)
        .filter(Release.raw_title == _strip_nzb_extension(title))
        .one_or_none()
    )


def _next_candidate(session: Session, book_id: int) -> "Release | None":
    return (
        session.query(Release)
        .filter(Release.book_id == book_id, Release.status == ReleaseStatus.new)
        .order_by(Release.id)
        .first()
    )


def _do_grab(session: Session, release: Release, client: httpx.Client) -> None:
    """Fetches the release's NZB and pushes it to SABnzbd. On failure, marks
    the release failed (not blacklisted - a one-off fetch/push error isn't
    the same as the release itself being bad) so a future retry still sees
    it as something that was tried and didn't work.

    Always re-searches for a fresh download URL first rather than trusting
    the one stored at ingest time - confirmed live 2026-12-20 that it goes
    stale within roughly an hour (see refresh_download_url's docstring).
    """
    release.status = ReleaseStatus.grabbing
    session.commit()
    try:
        fresh_url = refresh_download_url(release.guid, release.indexer_id, release.raw_title, client)
        nzb_bytes = fetch_nzb(fresh_url, client)
        add_nzb(nzb_bytes, f"{release.raw_title}.nzb", client)
    except (httpx.HTTPError, RuntimeError) as e:
        release.status = ReleaseStatus.failed
        release.fail_reason = str(e)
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


def handle_webhook(session: Session, title: str, status: str, reason: "str | None") -> dict:
    """Matches the SABnzbd script's reported title back to a Release (same
    raw_title convention ABR-arr already uses: the NZB filename SABnzbd
    reports is, in practice, the release title Prowlarr gave us).
    """
    release = find_release_by_reported_title(session, title)
    if not release:
        return {"status": "ignored", "reason": "no matching release found", "title": title}

    if status == "completed":
        release.status = ReleaseStatus.downloaded
        session.commit()
        return {"status": "ok", "release_id": release.id}

    release.status = ReleaseStatus.failed
    release.fail_reason = reason
    session.commit()

    retry_release = _next_candidate(session, release.book_id)
    if not retry_release:
        return {"status": "ok", "release_id": release.id, "retry": "none_left"}

    try:
        with httpx.Client() as client:
            _do_grab(session, retry_release, client)
    except (httpx.HTTPError, RuntimeError):
        return {"status": "ok", "release_id": release.id, "retry": "also_failed", "retry_release_id": retry_release.id}

    return {"status": "ok", "release_id": release.id, "retry": "grabbing", "retry_release_id": retry_release.id}
