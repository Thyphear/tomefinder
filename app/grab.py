"""Grab + the ABR-arr-style auto-retry/blacklist loop on a bad release.

A webhook call reporting failure for one release is NOT the same as the book
being unavailable: it just means that particular candidate release died.
_grab_next walks to the next untried Release for the same Book instead of
giving up, same behavior ABR-arr already has for audiobooks.
"""

import httpx
from sqlalchemy.orm import Session

from app.models import Release, ReleaseStatus
from app.prowlarr_client import grab as prowlarr_grab


class NoReleaseAvailable(Exception):
    pass


def _next_candidate(session: Session, book_id: int) -> "Release | None":
    return (
        session.query(Release)
        .filter(Release.book_id == book_id, Release.status == ReleaseStatus.new)
        .order_by(Release.id)
        .first()
    )


def grab_book(session: Session, book_id: int, client: httpx.Client) -> Release:
    """Grabs the first untried release for a book. Raises NoReleaseAvailable
    if every release for this book has already failed or been blacklisted.
    """
    release = _next_candidate(session, book_id)
    if not release:
        raise NoReleaseAvailable(f"No ungrabbed release left for book {book_id}")

    release.status = ReleaseStatus.grabbing
    session.commit()

    try:
        prowlarr_grab(release.download_url, client)
    except httpx.HTTPError as e:
        release.status = ReleaseStatus.failed
        release.fail_reason = f"Prowlarr grab request failed: {e}"
        session.commit()
        raise

    return release


def handle_webhook(session: Session, title: str, status: str, reason: "str | None") -> dict:
    """Matches the SABnzbd script's reported title back to a Release (same
    raw_title convention ABR-arr already uses: the NZB filename SABnzbd
    reports is, in practice, the release title Prowlarr gave us).
    """
    release = session.query(Release).filter(Release.raw_title == title).one_or_none()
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

    retry_release.status = ReleaseStatus.grabbing
    session.commit()
    try:
        with httpx.Client() as client:
            prowlarr_grab(retry_release.download_url, client)
    except httpx.HTTPError as e:
        retry_release.status = ReleaseStatus.failed
        retry_release.fail_reason = f"Prowlarr grab request failed: {e}"
        session.commit()
        return {"status": "ok", "release_id": release.id, "retry": "also_failed", "retry_release_id": retry_release.id}

    return {"status": "ok", "release_id": release.id, "retry": "grabbing", "retry_release_id": retry_release.id}
