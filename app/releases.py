"""Manual search: list what the indexers have for a title right now, show what
has already been tried, and grab the one the user picks (as Sonarr/Radarr do).
"""

import re
from datetime import datetime, timezone

import httpx
from sqlalchemy.orm import Session

from app.crawl import _parse_publish_date
from app.grab import _do_grab
from app.models import Book, Release, ReleaseStatus
from app.parsing import clean_release_title, is_audio_fragment
from app.prowlarr_client import ReleaseExpired, find_release, search_releases

FORMATS = ("epub", "azw3", "mobi", "pdf", "azw", "cbz", "cbr", "djvu")


class NeedsConfirm(Exception):
    """Already tried; grabbing it again takes an explicit override."""


def default_query(book: Book) -> str:
    author = (book.author or "").split(",")[0]
    # Indexers drop apostrophes from names, so searching with one finds nothing.
    return re.sub(r"['\u2019]", "", f"{author} {book.title or ''}").strip()


def _format(title: str) -> "str | None":
    found = re.findall(r"\b(" + "|".join(FORMATS) + r")\b", title.lower())
    return found[-1] if found else None


def _row(guid, indexer_id, indexer, title, size, published, release: "Release | None") -> dict:
    return {
        "guid": guid,
        "indexer_id": indexer_id,
        "indexer": indexer,
        "title": title,
        "size": size,
        "published": published.date().isoformat() if published else None,
        "format": _format(title),
        "status": release.status.value if release else "new",
        "fail_reason": release.fail_reason if release else None,
    }


def list_releases(session: Session, book: Book, query: str, client: httpx.Client) -> list:
    items = [i for i in search_releases(query, client, media=book.media) if i.get("guid")]
    stored = {
        r.guid: r
        for r in session.query(Release).filter(Release.guid.in_([i["guid"] for i in items])).all()
    }
    rows = {}
    for i in items:
        if (book.media == "audiobook" and i["guid"] not in stored
                and is_audio_fragment(i.get("title", ""), i.get("size"))):
            continue
        rows[i["guid"]] = _row(
            i["guid"], i.get("indexerId", 0), i.get("indexer", "unknown"), i.get("title", ""),
            i.get("size"), _parse_publish_date(i.get("publishDate")), stored.get(i["guid"]),
        )
    # History stays visible even when the search no longer turns it up.
    for r in session.query(Release).filter(Release.book_id == book.id).all():
        if r.guid not in rows:
            rows[r.guid] = _row(
                r.guid, r.indexer_id, r.indexer_name, r.raw_title, r.size_bytes, r.publish_date, r
            )
    return sorted(rows.values(), key=lambda row: row["published"] or "", reverse=True)


def pick_release(
    session: Session, book: Book, guid: str, indexer_id: int, title: str, force: bool, client: httpx.Client
) -> Release:
    release = session.query(Release).filter_by(guid=guid).one_or_none()
    if release is None:
        # Only the guid is taken from the browser; everything stored comes from
        # the indexer, so nobody can hand us a URL to fetch.
        item = find_release(guid, indexer_id, title, client, book.media)
        if item is None:
            raise ReleaseExpired("That release is no longer on the indexer")
        release = Release(
            media=book.media,
            guid=guid,
            indexer_id=item.get("indexerId", indexer_id),
            indexer_name=item.get("indexer", "unknown"),
            raw_title=item.get("title", title),
            cleaned_query=clean_release_title(item.get("title", title)),
            download_url=item.get("downloadUrl", ""),
            size_bytes=item.get("size"),
            publish_date=_parse_publish_date(item.get("publishDate")),
            status=ReleaseStatus.new,
            book_id=book.id,
        )
        session.add(release)
    elif release.status in (ReleaseStatus.blacklisted, ReleaseStatus.downloaded, ReleaseStatus.grabbing):
        if not force:
            raise NeedsConfirm(f"This release is already {release.status.value}")
    release.status = ReleaseStatus.new
    release.fail_reason = None
    release.last_seen = datetime.now(timezone.utc)
    session.commit()
    _do_grab(session, release, client)
    return release
