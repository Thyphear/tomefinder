"""Grab + the ABR-arr-style auto-retry/blacklist loop on a bad release.

A webhook call reporting failure for one release is NOT the same as the book
being unavailable: it just means that particular candidate release died.
_next_candidate walks to the next untried Release for the same Book instead
of giving up, same behavior ABR-arr already has for audiobooks.
"""

import re
import threading
from datetime import datetime, timedelta

import httpx
from sqlalchemy.orm import Session

from app.finder import default_query, find
from app.matching import extends_title, normalize
from app.models import Book, Release, ReleaseStatus
from app.naming import canonical_name
from app.parsing import clean_release_title, is_audio_fragment
from app.prowlarr_client import ReleaseExpired, fetch_nzb, refresh_download_url
from app.quality import is_foreign, release_rank, unwrap_title
from app.sabnzbd_client import add_nzb


class NoReleaseAvailable(Exception):
    pass


# Failures the mover script reports that are our problem, not the release's.
LOCAL_FAILURES = ("Move to ", "complete_dir missing")

# failed release id -> the release grabbed in its place, for the status poll.
retries: dict = {}

# The webhook and the SABnzbd watcher can report the same download at once.
_finish_lock = threading.RLock()

# Stop switching to other copies after this many tries in RETRY_WINDOW.
MAX_TRIES = 6
RETRY_WINDOW = timedelta(hours=2)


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
    return next(
        (r for r in downloading if normalize(name) in (normalize(r.raw_title), normalize(unwrap_title(r.raw_title)))),
        None,
    )


def _candidates(session: Session, book_id: int) -> list:
    releases = session.query(Release).filter(Release.book_id == book_id, Release.status == ReleaseStatus.new)
    return sorted(releases, key=release_rank)


def _search_for_more(session: Session, book_id: int, client: httpx.Client) -> None:
    """Looks for copies posted since the card was made."""
    book = session.get(Book, book_id)
    try:
        find(session, default_query(book), book.media, client)
    except httpx.HTTPError:
        session.rollback()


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
    release.requested_at = datetime.utcnow()
    release.nzo_id = None
    release.stage = "Starting"
    release.progress = 0
    release.fail_reason = None
    session.commit()
    try:
        fresh_url = refresh_download_url(
            release.guid, release.indexer_id, release.raw_title, client, release.media
        )
        nzb_bytes = fetch_nzb(fresh_url, client)
        release.nzo_id = add_nzb(nzb_bytes, f"{_job_name(release)}.nzb", client, release.media)
        session.commit()
    except (httpx.HTTPError, RuntimeError) as e:
        release.status = ReleaseStatus.failed if isinstance(e, ReleaseExpired) else ReleaseStatus.new
        release.fail_reason = redact(str(e))
        session.commit()
        raise


def grab_book(session: Session, book_id: int, client: httpx.Client) -> Release:
    """Grabs the best copy of a book, moving down the list if one can't be
    fetched. Raises NoReleaseAvailable if every copy has failed.
    """
    running = (
        session.query(Release)
        .filter(Release.book_id == book_id, Release.status == ReleaseStatus.grabbing)
        .first()
    )
    if running:
        return running
    candidates = _candidates(session, book_id)
    if not candidates:
        _search_for_more(session, book_id, client)
        candidates = _candidates(session, book_id)
    if not candidates:
        raise NoReleaseAvailable(f"No ungrabbed release left for book {book_id}")

    for release in candidates[:3]:
        try:
            _do_grab(session, release, client)
            return release
        except (httpx.HTTPError, RuntimeError) as e:
            error = e
    raise error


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


def _try_another(session: Session, release: Release, client: httpx.Client) -> dict:
    if not release.book_id:
        return {"status": "ok", "release_id": release.id, "retry": "none_left"}
    tries = (
        session.query(Release)
        .filter(Release.book_id == release.book_id, Release.requested_at > datetime.utcnow() - RETRY_WINDOW)
        .count()
    )
    candidates = []
    if tries < MAX_TRIES:
        candidates = _candidates(session, release.book_id)
        if not candidates:
            _search_for_more(session, release.book_id, client)
            candidates = _candidates(session, release.book_id)
    for other in candidates[:3]:
        retries[release.id] = other.id
        try:
            _do_grab(session, other, client)
        except (httpx.HTTPError, RuntimeError):
            continue
        return {"status": "ok", "release_id": release.id, "retry": "grabbing", "retry_release_id": other.id}
    if candidates:
        return {"status": "ok", "release_id": release.id, "retry": "also_failed", "retry_release_id": retries[release.id]}
    return {"status": "ok", "release_id": release.id, "retry": "none_left"}


def finish(
    session: Session, release: Release, status: str, reason: "str | None", client: httpx.Client
) -> dict:
    """Records how a download ended and, if it was the copy's fault, tries another."""
    with _finish_lock:
        session.refresh(release)
        if status == "completed":
            release.status = ReleaseStatus.downloaded
            release.fail_reason = None
            session.commit()
            return {"status": "ok", "release_id": release.id}
        if release.status != ReleaseStatus.grabbing:
            return {"status": "ok", "release_id": release.id, "retry": "already_handled"}
        local = (reason or "").startswith(LOCAL_FAILURES)
        release.status = ReleaseStatus.failed if local else ReleaseStatus.blacklisted
        release.fail_reason = reason
        session.commit()
        return _try_another(session, release, client)


def handle_webhook(
    session: Session, title: str, status: str, reason: "str | None", media: str = "ebook"
) -> dict:
    """Matches the SABnzbd script's reported title back to a Release (the NZB
    filename SABnzbd reports is the release title we gave it).
    """
    release = find_release_by_reported_title(session, title, media)
    if not release:
        return {"status": "ignored", "reason": "no matching release found", "title": title}
    with httpx.Client() as client:
        return finish(session, release, status, reason, client)


def repair_wrapped_titles(session: Session) -> int:
    """Cards named after a post wrapper ("(02/14)", "549,76 MB") are dropped so
    their releases get matched again under the real name.
    """
    wrapped = [r for r in session.query(Release) if unwrap_title(r.raw_title) != r.raw_title]
    old = {r.book_id for r in wrapped if r.book_id}
    books = session.query(Book).filter(Book.id.in_(old)).all() if old else []
    junk = {b.id for b in books if re.match(r"^[\d.,]+ [KMG]B$|^[\[(]\d+/\d+", b.title)}
    if not junk:
        return 0
    for release in session.query(Release).filter(Release.book_id.in_(junk)):
        release.book_id = None
        release.cleaned_query = clean_release_title(release.raw_title)
    session.flush()
    session.query(Book).filter(Book.id.in_(junk)).delete(synchronize_session=False)
    session.commit()
    return len(junk)


def detach_wrong_titles(session: Session) -> int:
    """Takes sequels and the like off cards for a shorter title, to be matched again."""
    verified = session.query(Release, Book).join(Book, Release.book_id == Book.id).filter(
        Book.confidence > 0, Release.status != ReleaseStatus.grabbing
    )
    wrong = [release for release, book in verified if extends_title(release.raw_title, book.title, book.author)]
    for release in wrong:
        release.book_id = None
    session.commit()
    return len(wrong)


def _job_name(release: Release) -> str:
    """What SABnzbd calls the job. Audiobooks often carry no tags, so the
    library folder is named from this: give the mover "Author - Title".
    """
    book = release.book
    if release.media == "audiobook" and book and book.confidence and book.author:
        author = book.author.split(",")[0]
        title = re.sub(r"\s+-\s+", " ", book.title.split(":")[0])
        edition = " (GraphicAudio)" if re.search(r"graphic ?audio|dramati[sz]ed", release.raw_title, re.I) else ""
        return re.sub(r'[\\/*?"<>|]', "", f"{author} - {title}{edition}")
    return unwrap_title(release.raw_title)


def flag_foreign_books(session: Session) -> int:
    """Marks cards whose every release says it is not English."""
    foreign: dict = {}
    for book_id, title in session.query(Release.book_id, Release.raw_title).filter(Release.book_id.isnot(None)):
        foreign[book_id] = foreign.get(book_id, True) and is_foreign(title)
    ids = [book_id for book_id, value in foreign.items() if value]
    for start in range(0, len(ids), 500):
        session.query(Book).filter(Book.id.in_(ids[start:start + 500])).update(
            {Book.foreign_only: True}, synchronize_session=False
        )
    session.commit()
    return len(ids)
