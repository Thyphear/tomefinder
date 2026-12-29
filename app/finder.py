"""Live search: the catalog only holds recent posts, so a book someone is
looking for is often not in it yet. This asks the indexers and adds what comes back.
"""

import re

import httpx
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import crawl
from app.models import Book, Release
from app.parsing import build_search_query
from app.prowlarr_client import search_releases

# Each new title costs a catalog lookup, so cap what one search can trigger.
MAX_NEW = 60


def default_query(book: Book) -> str:
    author = (book.author or "").split(",")[0]
    # Indexers drop apostrophes from names, so searching with one finds nothing.
    return re.sub(r"['\u2019]", "", f"{author} {book.title or ''}").strip()


def find(session: Session, query: str, media: str, client: httpx.Client) -> list:
    """Books for what the indexers list under this query right now."""
    items = [i for i in search_releases(query, client, media=media) if i.get("guid")]
    book_ids: list = []
    seen: dict = {}
    added = 0
    for item in items:
        release = session.query(Release).filter_by(guid=item["guid"]).one_or_none()
        if release is None:
            release = crawl.new_release(item, media)
            if release is None or added >= MAX_NEW:
                continue
            added += 1
        if release.book_id is None:
            key = build_search_query(release.raw_title).lower()
            try:
                session.add(release)
                if key in seen:
                    crawl.attach(session.get(Book, seen[key]), release)
                else:
                    crawl.match_release(session, release, client)
                session.commit()
            except IntegrityError:  # the background crawl got there first
                session.rollback()
                continue
            seen[key] = release.book_id
        if release.book_id not in book_ids:
            book_ids.append(release.book_id)
    books = session.query(Book).filter(Book.id.in_(book_ids)).all()
    # Verified English books first.
    return sorted(books, key=lambda b: (b.foreign_only, not b.confidence, book_ids.index(b.id)))
