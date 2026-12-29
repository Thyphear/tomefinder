import httpx
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import func

from app import crawl, finder, releases, scheduler, watcher
from app.categories import CURATED_CATEGORIES
from app.config import LIBRARY_URL, MEDIA_CATEGORIES, TOMEFINDER_API_KEY
from app.db import SessionLocal, engine, init_db
from app.grab import (
    NoReleaseAvailable,
    blacklist_dead_releases,
    canonical_name_for_release,
    detach_wrong_titles,
    flag_foreign_books,
    grab_book,
    handle_webhook,
    purge_audio_fragments,
    redact,
    repair_wrapped_titles,
    reset_forbidden_releases,
    reset_not_found_releases,
    retries,
)
from app.models import Book, Release, ReleaseStatus

app = FastAPI(title="Tomefinder")


@app.on_event("startup")
def on_startup() -> None:
    init_db()
    with SessionLocal() as session:
        reset_forbidden_releases(session)
        reset_not_found_releases(session)
        blacklist_dead_releases(session)
        purge_audio_fragments(session)
        repair_wrapped_titles(session)
        detach_wrong_titles(session)
        flag_foreign_books(session)
    scheduler.start()
    watcher.start()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/categories")
def categories() -> list[str]:
    return CURATED_CATEGORIES


@app.post("/admin/migrate")
def migrate() -> dict:
    """One-off, additive schema changes for columns added after the real
    catalog crawl - create_all() does not alter existing tables, so new columns
    go through here. Safe to
    call repeatedly (IF NOT EXISTS).
    """
    from sqlalchemy import text

    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE books ADD COLUMN IF NOT EXISTS published_year INTEGER"))
    return {"status": "migrated"}


@app.post("/admin/crawl/ingest")
def trigger_ingest(
    background_tasks: BackgroundTasks, max_pages: "int | None" = None, media: str = "ebook"
) -> dict:
    if media not in MEDIA_CATEGORIES:
        raise HTTPException(status_code=422, detail="media must be ebook or audiobook")
    background_tasks.add_task(crawl.ingest_releases, max_pages, None, media)
    return {"status": "started", "phase": "ingest", "max_pages": max_pages}


@app.post("/admin/crawl/match")
def trigger_match(background_tasks: BackgroundTasks, limit: int = 200) -> dict:
    background_tasks.add_task(crawl.match_unmatched_releases, limit)
    return {"status": "started", "phase": "match", "limit": limit}


@app.get("/admin/stats")
def stats() -> dict:
    session = SessionLocal()
    try:
        total_books = session.query(func.count(Book.id)).scalar()
        matched_books = (
            session.query(func.count(Book.id))
            .filter(Book.open_library_key.isnot(None))
            .scalar()
        )
        bare_books = total_books - matched_books
        return {"total_books": total_books, "matched": matched_books, "bare": bare_books}
    finally:
        session.close()


@app.get("/books")
def list_books(
    category: "str | None" = None,
    q: "str | None" = None,
    matched: bool = False,
    has_summary: bool = False,
    has_cover: bool = False,
    limit: int = 50,
    offset: int = 0,
    media: str = "ebook",
    everything: bool = False,
):
    session = SessionLocal()
    try:
        query = session.query(Book).filter(Book.media == media)
        if category:
            query = query.filter(Book.category == category)
        # Every word, in the title or the author, in any order.
        for word in (q or "").split():
            query = query.filter(Book.title.ilike(f"%{word}%") | Book.author.ilike(f"%{word}%"))
        hidden = 0
        if not everything:
            found = query.count()
            query = query.filter(
                Book.foreign_only.is_(False),
                Book.open_library_key.isnot(None)
                | Book.google_books_id.isnot(None)
                | Book.dedupe_key.like("audio:asin:%"),
            )
            hidden = found - query.count()
        if matched:
            query = query.filter(
                (Book.open_library_key.isnot(None))
                | (Book.google_books_id.isnot(None))
                | (Book.dedupe_key.like("audio:asin:%"))
            )
        if has_summary:
            query = query.filter(Book.summary.isnot(None), Book.summary != "")
        if has_cover:
            query = query.filter(Book.cover_url.isnot(None), Book.cover_url != "")
        total = query.count()
        books = query.order_by(Book.id.desc()).offset(offset).limit(limit).all()
        return {"total": total, "hidden": hidden, "books": [_card(b) for b in books]}
    finally:
        session.close()


def _card(b: Book) -> dict:
    return {
        "id": b.id,
        "title": b.title,
        "author": b.author,
        "cover_url": b.cover_url,
        "category": b.category,
        "confidence": b.confidence,
    }


@app.post("/find")
def find_online(q: str, media: str = "ebook") -> dict:
    """Searches the indexers live, for books the catalog doesn't have yet."""
    if media not in MEDIA_CATEGORIES:
        raise HTTPException(status_code=422, detail="media must be ebook or audiobook")
    if len(q.strip()) < 3:
        raise HTTPException(status_code=422, detail="Type at least 3 letters")
    with SessionLocal() as session, httpx.Client() as client:
        try:
            books = finder.find(session, q.strip(), media, client)
        except httpx.HTTPError as e:
            raise HTTPException(status_code=502, detail=f"Search failed: {redact(str(e))}")
        return {"books": [_card(b) for b in books]}


def _plain_reason(reason: str) -> str:
    if "not-complete" in reason or "not on your server" in reason.lower():
        return "Every copy tried was incomplete."
    if reason.startswith(("Move to ", "complete_dir missing")):
        return "It downloaded but could not be put in the library."
    if "no longer" in reason:
        return "The copy is gone from the source."
    return redact(reason)[:200]


@app.get("/downloads")
def downloads() -> dict:
    """One line per requested book: where its latest try stands."""
    with SessionLocal() as session:
        asked = (
            session.query(Release)
            .filter(Release.requested_at.isnot(None), Release.book_id.isnot(None))
            .order_by(Release.requested_at.desc(), Release.id.desc())
            .limit(300)
            .all()
        )
        by_book: dict = {}
        for release in asked:
            by_book.setdefault(release.book_id, []).append(release)
        rows = []
        for book_id, tries in list(by_book.items())[:50]:
            book = session.get(Book, book_id)
            if not book:
                continue
            done = next((r for r in tries if r.status == ReleaseStatus.downloaded), None)
            running = next((r for r in tries if r.status == ReleaseStatus.grabbing), None)
            latest = running or done or tries[0]
            if running:
                state, message = "working", f"{running.stage or 'Starting'}"
                if running.stage == "Downloading":
                    message += f" {running.progress or 0}%"
                if len(tries) > 1:
                    message += " (trying another copy)"
            elif done:
                state, message = "ready", "Ready in the library"
            else:
                state = "failed"
                message = _plain_reason(latest.fail_reason or "") or "The download did not finish."
            rows.append(
                {
                    **_card(book),
                    "media": book.media,
                    "state": state,
                    "message": message,
                    "progress": latest.progress if state == "working" else None,
                    "requested_at": latest.requested_at.isoformat() + "Z",
                }
            )
        return {"library_url": LIBRARY_URL, "downloads": rows}


def _grab_status(session, book_id: int) -> str:
    statuses = {
        r.status
        for r in session.query(Release.status).filter(Release.book_id == book_id).all()
    }
    if ReleaseStatus.downloaded in statuses:
        return "downloaded"
    if ReleaseStatus.grabbing in statuses:
        return "grabbing"
    if ReleaseStatus.new in statuses:
        return "available"
    return "unavailable"


@app.get("/books/{book_id}")
def get_book(book_id: int) -> dict:
    session = SessionLocal()
    try:
        book = session.get(Book, book_id)
        if not book:
            raise HTTPException(status_code=404, detail="Not found")
        return {
            "id": book.id,
            "title": book.title,
            "author": book.author,
            "cover_url": book.cover_url,
            "summary": book.summary,
            "category": book.category,
            "confidence": book.confidence,
            "media": book.media,
            "grab_status": _grab_status(session, book.id),
            "library_url": LIBRARY_URL,
            "grabbing_release_id": session.query(func.max(Release.id))
            .filter(Release.book_id == book.id, Release.status == ReleaseStatus.grabbing)
            .scalar(),
            "search_query": releases.default_query(book),
        }
    finally:
        session.close()


@app.post("/books/{book_id}/grab")
def grab(book_id: int) -> dict:
    session = SessionLocal()
    try:
        book = session.get(Book, book_id)
        if not book:
            raise HTTPException(status_code=404, detail="Not found")
        with httpx.Client() as client:
            try:
                release = grab_book(session, book_id, client)
            except NoReleaseAvailable:
                raise HTTPException(status_code=409, detail="No ungrabbed release left for this book")
            except (httpx.HTTPError, RuntimeError) as e:
                raise HTTPException(status_code=502, detail=f"Grab failed: {redact(str(e))}")
        return {"status": "grabbing", "release_id": release.id}
    finally:
        session.close()


@app.get("/books/{book_id}/releases")
def search_book_releases(book_id: int, q: "str | None" = None) -> dict:
    session = SessionLocal()
    try:
        book = session.get(Book, book_id)
        if not book:
            raise HTTPException(status_code=404, detail="Not found")
        query = (q or "").strip() or releases.default_query(book)
        with httpx.Client() as client:
            try:
                rows = releases.list_releases(session, book, query, client)
            except httpx.HTTPError as e:
                raise HTTPException(status_code=502, detail=f"Search failed: {redact(str(e))}")
        return {"query": query, "releases": rows}
    finally:
        session.close()


class PickRequest(BaseModel):
    guid: str
    indexer_id: int
    title: str
    force: bool = False


@app.post("/books/{book_id}/releases/grab")
def grab_picked(book_id: int, pick: PickRequest) -> dict:
    session = SessionLocal()
    try:
        book = session.get(Book, book_id)
        if not book:
            raise HTTPException(status_code=404, detail="Not found")
        with httpx.Client() as client:
            try:
                release = releases.pick_release(
                    session, book, pick.guid, pick.indexer_id, pick.title, pick.force, client
                )
            except releases.NeedsConfirm as e:
                raise HTTPException(status_code=409, detail=str(e))
            except (httpx.HTTPError, RuntimeError) as e:
                raise HTTPException(status_code=502, detail=f"Grab failed: {redact(str(e))}")
        return {"status": "grabbing", "release_id": release.id}
    finally:
        session.close()


@app.get("/releases/{release_id}")
def release_status(release_id: int) -> dict:
    session = SessionLocal()
    try:
        release = session.get(Release, release_id)
        if not release:
            raise HTTPException(status_code=404, detail="Not found")
        return {
            "status": release.status,
            "fail_reason": redact(release.fail_reason or ""),
            "title": release.raw_title,
            "retry_release_id": retries.get(release.id),
        }
    finally:
        session.close()


def _check_api_key(authorization: "str | None") -> None:
    if authorization != f"Bearer {TOMEFINDER_API_KEY}":
        raise HTTPException(status_code=401, detail="Invalid or missing API key")


@app.post("/api/webhooks/sabnzbd")
def sabnzbd_webhook(payload: dict, authorization: "str | None" = Header(None)) -> dict:
    _check_api_key(authorization)

    title = payload.get("title", "")
    status = payload.get("status", "")
    reason = payload.get("reason")

    session = SessionLocal()
    try:
        return handle_webhook(session, title, status, reason, payload.get("media") or "ebook")
    finally:
        session.close()


@app.get("/api/releases/canonical-name")
def canonical_name_lookup(title: str, authorization: "str | None" = Header(None)) -> dict:
    """The mover script calls this before moving a completed download, to
    rename it to "Author - Title Year" instead of leaving the scene-release
    filename in place. found=False means no match or no usable metadata -
    the script keeps its own fallback naming in that case.
    """
    _check_api_key(authorization)
    session = SessionLocal()
    try:
        name = canonical_name_for_release(session, title)
        return {"found": name is not None, "canonical_name": name}
    finally:
        session.close()


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return INDEX_HTML


INDEX_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>Tomefinder</title>
<style>
  :root {
    --bg: #15171c;
    --panel: #1d2028;
    --card: #23262f;
    --text: #e8e8ec;
    --muted: #9497a3;
    --accent: #7c9eff;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
  }
  header {
    padding: 24px 32px 16px;
    position: sticky;
    top: 0;
    background: var(--bg);
    z-index: 5;
    border-bottom: 1px solid #2a2d36;
  }
  header h1 {
    margin: 0 0 4px;
    font-size: 28px;
    letter-spacing: 0.5px;
  }
  header p {
    margin: 0 0 16px;
    color: var(--muted);
    font-size: 14px;
  }
  .media-toggle { display: flex; gap: 8px; margin-bottom: 12px; }
  .media-toggle button {
    background: var(--panel); border: 1px solid #333744; color: var(--muted);
    padding: 8px 16px; border-radius: 8px; font-size: 14px; cursor: pointer;
  }
  .media-toggle button.active { background: var(--accent); border-color: var(--accent); color: #0d0e12; font-weight: 600; }
  .cover.square { aspect-ratio: 1; }
  .controls {
    display: flex;
    gap: 12px;
    flex-wrap: wrap;
  }
  .controls input, .controls select {
    background: var(--panel);
    border: 1px solid #333744;
    color: var(--text);
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 14px;
  }
  .controls input { flex: 1; min-width: 200px; }
  .controls label {
    display: flex;
    align-items: center;
    gap: 6px;
    background: var(--panel);
    border: 1px solid #333744;
    padding: 10px 14px;
    border-radius: 8px;
    font-size: 14px;
    color: var(--muted);
    cursor: pointer;
    user-select: none;
  }
  .controls label input[type="checkbox"] { width: auto; padding: 0; flex: none; min-width: 0; }
  .count {
    padding: 0 32px;
    margin: 14px 0 0;
    color: var(--muted);
    font-size: 13px;
  }
  .grid {
    display: grid;
    grid-template-columns: repeat(auto-fill, minmax(150px, 1fr));
    gap: 20px;
    padding: 20px 32px 48px;
  }
  .card {
    cursor: pointer;
    transition: transform 0.12s ease;
  }
  .card:hover { transform: translateY(-4px); }
  .cover {
    width: 100%;
    aspect-ratio: 2 / 3;
    border-radius: 8px;
    background: var(--card);
    overflow: hidden;
    display: flex;
    align-items: center;
    justify-content: center;
    box-shadow: 0 4px 14px rgba(0,0,0,0.35);
  }
  .cover img { width: 100%; height: 100%; object-fit: cover; }
  .cover.placeholder {
    color: var(--muted);
    font-size: 13px;
    text-align: center;
    padding: 10px;
    line-height: 1.4;
  }
  .card .title {
    margin-top: 8px;
    font-size: 13px;
    font-weight: 600;
    line-height: 1.3;
    display: -webkit-box;
    -webkit-line-clamp: 2;
    -webkit-box-orient: vertical;
    overflow: hidden;
  }
  .card .author {
    font-size: 12px;
    color: var(--muted);
    margin-top: 2px;
  }
  .badge {
    display: inline-block;
    font-size: 10px;
    padding: 2px 6px;
    border-radius: 4px;
    margin-top: 4px;
  }
  .badge.matched { background: #1f3a2a; color: #6fd68f; }
  .find { display: block; margin: 0 auto 8px; background: var(--accent); color: #0d0e12; border: none; padding: 12px 20px; border-radius: 8px; font-size: 14px; font-weight: 600; cursor: pointer; }
  .find:disabled { opacity: 0.6; cursor: default; }
  .find[hidden] { display: none; }
  .downloads { display: none; padding: 16px 32px 48px; max-width: 720px; }
  body.downloads-view .downloads { display: block; }
  body.downloads-view .grid, body.downloads-view .pagination, body.downloads-view .controls,
  body.downloads-view .count, body.downloads-view .find { display: none; }
  .dl { display: flex; gap: 14px; padding: 14px 0; border-bottom: 1px solid #2a2d36; cursor: pointer; }
  .dl .cover { width: 56px; flex-shrink: 0; align-self: flex-start; }
  .dl .info { flex: 1; min-width: 0; }
  .dl .msg { font-size: 14px; margin-top: 6px; }
  .dl.ready .msg { color: #6fd68f; }
  .dl.failed .msg { color: #e07a7a; }
  .dl.working .msg { color: var(--accent); }
  .bar { height: 6px; background: var(--card); border-radius: 3px; margin-top: 6px; overflow: hidden; }
  .bar div { height: 100%; background: var(--accent); }
  .grab-area a { color: #6fd68f; font-size: 13px; }
  .badge.bare { background: #3a2a1f; color: #d6a66f; }
  .overlay {
    display: none;
    position: fixed;
    inset: 0;
    background: rgba(0,0,0,0.6);
    align-items: center;
    justify-content: center;
    z-index: 10;
    padding: 20px;
  }
  .overlay.open { display: flex; }
  .modal {
    background: var(--panel);
    border-radius: 12px;
    max-width: 760px;
    width: 100%;
    max-height: 85vh;
    overflow-y: auto;
    padding: 28px;
    position: relative;
  }
  .modal .close {
    position: absolute;
    top: 16px;
    right: 20px;
    cursor: pointer;
    color: var(--muted);
    font-size: 20px;
  }
  .modal-body { display: flex; gap: 20px; }
  .modal .cover { width: 140px; flex-shrink: 0; }
  .modal h2 { margin: 0 0 4px; font-size: 20px; }
  .modal .author { font-size: 14px; color: var(--muted); margin-bottom: 10px; }
  .modal .summary { font-size: 14px; line-height: 1.6; color: #cfd1d9; margin-top: 12px; white-space: pre-wrap; }
  .grab-area { margin-top: 14px; display: flex; align-items: center; gap: 10px; }
  .grab-area button {
    background: var(--accent);
    color: #0d0e12;
    border: none;
    padding: 8px 16px;
    border-radius: 6px;
    font-size: 13px;
    font-weight: 600;
    cursor: pointer;
  }
  .grab-area button:disabled { opacity: 0.5; cursor: default; }
  .grab-area .status-text { font-size: 13px; color: var(--muted); }
  .releases { display: none; margin-top: 18px; border-top: 1px solid #333744; padding-top: 14px; }
  .releases.open { display: block; }
  .release-search { display: flex; gap: 8px; }
  .release-search input {
    flex: 1; background: var(--bg); border: 1px solid #333744; color: var(--text);
    padding: 8px 10px; border-radius: 6px; font-size: 13px;
  }
  .releases button {
    background: var(--accent); color: #0d0e12; border: none; padding: 6px 12px;
    border-radius: 6px; font-size: 12px; font-weight: 600; cursor: pointer;
  }
  .releases button:disabled { opacity: 0.5; cursor: default; }
  .release-note { font-size: 13px; color: var(--muted); margin: 10px 0 0; }
  .release { display: flex; gap: 10px; align-items: center; padding: 10px 0; border-bottom: 1px solid #2a2d36; }
  .release-info { flex: 1; min-width: 0; font-size: 13px; overflow-wrap: anywhere; }
  .release-meta { font-size: 12px; color: var(--muted); margin-top: 3px; }
  .state { font-weight: 600; }
  .state.blacklisted, .state.failed { color: #e07a7a; }
  .state.downloaded { color: #6fd68f; }
  .state.grabbing { color: var(--accent); }
  @media (max-width: 600px) {
    header { padding: 12px 14px; position: static; }
    header p { display: none; }
    .grid { grid-template-columns: repeat(auto-fill, minmax(105px, 1fr)); gap: 12px; padding: 14px; }
    .count, .downloads { padding-left: 14px; padding-right: 14px; }
    .modal { padding: 18px; }
    .modal .cover { width: 90px; }
  }
  .empty { padding: 60px 32px; text-align: center; color: var(--muted); }
  .pagination {
    display: flex;
    align-items: center;
    justify-content: center;
    gap: 16px;
    padding: 28px 32px 40px;
  }
  .pagination button {
    background: var(--panel);
    border: 1px solid #333744;
    color: var(--text);
    padding: 10px 18px;
    border-radius: 8px;
    font-size: 14px;
    cursor: pointer;
  }
  .pagination button:disabled { opacity: 0.4; cursor: default; }
  .pagination span { color: var(--muted); font-size: 13px; }
</style>
</head>
<body>
  <header>
    <h1>Tomefinder</h1>
    <p>Find a book, press Get it, and watch it under My downloads.</p>
    <div class="media-toggle" id="mediaToggle">
      <button data-media="ebook">Ebooks</button>
      <button data-media="audiobook">Audiobooks</button>
      <button data-media="downloads">My downloads</button>
    </div>
    <div class="controls">
      <input id="search" type="text" placeholder="Search by title or author...">
      <select id="category"><option value="">All categories</option></select>
      <label><input id="everything" type="checkbox"> Show unverified and non-English</label>
    </div>
  </header>
  <div class="count" id="count"></div>
  <div class="grid" id="grid"></div>
  <button class="find" id="findBtn" hidden></button>
  <div class="downloads" id="downloads"></div>
  <div class="pagination">
    <button id="prevPage">&larr; Prev</button>
    <span id="pageInfo"></span>
    <button id="nextPage">Next &rarr;</button>
  </div>

  <div class="overlay" id="overlay">
    <div class="modal">
      <span class="close" id="closeModal">&times;</span>
      <div class="modal-body">
        <div class="cover" id="modalCover"></div>
        <div>
          <h2 id="modalTitle"></h2>
          <div class="author" id="modalAuthor"></div>
          <span class="badge" id="modalBadge"></span>
          <div class="grab-area" id="grabArea">
            <button id="grabBtn">Get it</button>
            <button id="searchBtn">Other copies</button>
          </div>
          <div class="grab-area"><span class="status-text" id="grabStatusText"></span></div>
          <div class="grab-area"><a id="libraryLink" target="_blank" rel="noopener" hidden>Open the library</a></div>
        </div>
      </div>
      <div class="releases" id="releases">
        <form class="release-search" id="releaseForm">
          <input id="releaseQuery" type="text">
          <button type="submit">Search</button>
        </form>
        <div class="release-note" id="releaseNote"></div>
        <div id="releaseList"></div>
      </div>
      <div class="summary" id="modalSummary"></div>
    </div>
  </div>

<script>
const grid = document.getElementById('grid');
const countEl = document.getElementById('count');
const searchInput = document.getElementById('search');
const categorySelect = document.getElementById('category');
const everything = document.getElementById('everything');
const findBtn = document.getElementById('findBtn');
const downloadsEl = document.getElementById('downloads');
const libraryLink = document.getElementById('libraryLink');
const overlay = document.getElementById('overlay');
const prevPageBtn = document.getElementById('prevPage');
const nextPageBtn = document.getElementById('nextPage');
const pageInfoEl = document.getElementById('pageInfo');

const PAGE_SIZE = 100;
let currentOffset = 0;
let media = localStorage.getItem('media') === 'audiobook' ? 'audiobook' : 'ebook';

function coverHtml(book) {
  if (book.cover_url) {
    return `<img src="${esc(book.cover_url)}" alt="">`;
  }
  const label = (book.title || '?').slice(0, 40);
  return `<div class="placeholder">${esc(label)}</div>`;
}

function cardHtml(book) {
  const badge = book.confidence > 0 ? '' : '<span class="badge bare">unverified</span>';
  return `
    <div class="card" data-id="${book.id}">
      <div class="cover${book.cover_url ? '' : ' placeholder'}${media === 'audiobook' ? ' square' : ''}">${coverHtml(book)}</div>
      <div class="title">${esc(book.title || 'Untitled')}</div>
      <div class="author">${esc(book.author || '')}</div>
      ${badge}
    </div>`;
}

function showBooks(books, emptyText) {
  grid.innerHTML = books.length ? books.map(cardHtml).join('') : `<div class="empty">${esc(emptyText)}</div>`;
  grid.querySelectorAll('.card').forEach(el => {
    el.addEventListener('click', () => openModal(el.dataset.id));
  });
}

async function loadBooks() {
  const params = new URLSearchParams();
  if (searchInput.value.trim()) params.set('q', searchInput.value.trim());
  if (categorySelect.value) params.set('category', categorySelect.value);
  if (everything.checked) params.set('everything', 'true');
  params.set('media', media);
  params.set('limit', String(PAGE_SIZE));
  params.set('offset', String(currentOffset));
  const asked = media;
  const res = await fetch('/books?' + params.toString());
  const { total, books, hidden } = await res.json();
  if (asked !== media) return;

  const rangeStart = total === 0 ? 0 : currentOffset + 1;
  const rangeEnd = Math.min(currentOffset + PAGE_SIZE, total);
  countEl.textContent = total === 0 ? '0 books' : `Showing ${rangeStart}-${rangeEnd} of ${total} books`;
  if (hidden && searchInput.value.trim()) countEl.textContent += ` (${hidden} unverified or non-English hidden)`;

  showBooks(books, 'Not in the list yet.');
  const q = searchInput.value.trim();
  findBtn.hidden = q.length < 3;
  findBtn.disabled = false;
  findBtn.textContent = `Not here? Search everywhere for "${q}"`;

  prevPageBtn.disabled = currentOffset === 0;
  nextPageBtn.disabled = rangeEnd >= total;
  pageInfoEl.textContent = total === 0 ? '' : `Page ${Math.floor(currentOffset / PAGE_SIZE) + 1} of ${Math.max(Math.ceil(total / PAGE_SIZE), 1)}`;
}

async function findOnline() {
  const q = searchInput.value.trim();
  const asked = media;
  findBtn.disabled = true;
  findBtn.textContent = 'Searching everywhere, this can take a minute...';
  const res = await fetch('/find?media=' + asked + '&q=' + encodeURIComponent(q), { method: 'POST' }).catch(() => null);
  const data = res ? await res.json().catch(() => ({})) : {};
  if (asked !== media || q !== searchInput.value.trim()) return;
  if (!res || !res.ok) {
    findBtn.disabled = false;
    findBtn.textContent = (data.detail || 'Search failed') + '. Try again';
    return;
  }
  countEl.textContent = `${data.books.length} found for "${q}"`;
  showBooks(data.books, 'Nobody has posted that one. Try a shorter title, or check back later.');
  pageInfoEl.textContent = '';
  prevPageBtn.disabled = nextPageBtn.disabled = true;
  findBtn.hidden = true;
}

let downloadsTimer;
async function loadDownloads() {
  clearTimeout(downloadsTimer);
  if (media !== 'downloads') return;
  const res = await fetch('/downloads').catch(() => null);
  if (res && res.ok) {
    const { downloads, library_url } = await res.json();
    if (media !== 'downloads') return;
    downloadsEl.innerHTML = (downloads.length ? downloads.map(d => `
      <div class="dl ${esc(d.state)}" data-id="${d.id}">
        <div class="cover${d.media === 'audiobook' ? ' square' : ''}">${coverHtml(d)}</div>
        <div class="info">
          <div>${esc(d.title)}</div>
          <div class="release-meta">${esc(d.author || '')} &middot; ${d.media === 'audiobook' ? 'Audiobook' : 'Ebook'} &middot; ${esc(new Date(d.requested_at).toLocaleString())}</div>
          <div class="msg">${esc(d.message)}</div>
          ${d.state === 'working' ? `<div class="bar"><div style="width:${Number(d.progress) || 0}%"></div></div>` : ''}
        </div>
      </div>`).join('') : '<div class="empty">Nothing requested yet.</div>')
      + `<p><a href="${esc(library_url)}" target="_blank" rel="noopener" style="color:var(--accent)">Open the library</a></p>`;
  }
  downloadsTimer = setTimeout(loadDownloads, 4000);
}

function resetToFirstPage() {
  currentOffset = 0;
  loadBooks();
}

async function loadCategories() {
  const res = await fetch('/categories');
  const cats = await res.json();
  cats.forEach(c => {
    const opt = document.createElement('option');
    opt.value = c;
    opt.textContent = c;
    categorySelect.appendChild(opt);
  });
}

let currentBookId = null;
const grabBtn = document.getElementById('grabBtn');
const grabStatusText = document.getElementById('grabStatusText');

function renderGrabState(grabStatus) {
  grabBtn.disabled = false;
  grabBtn.textContent = 'Get it';
  grabStatusText.textContent = '';
  libraryLink.hidden = grabStatus !== 'downloaded';
  if (grabStatus === 'downloaded') {
    grabBtn.disabled = true;
    grabStatusText.textContent = 'Ready in the library';
  } else if (grabStatus === 'grabbing') {
    grabBtn.disabled = true;
    grabStatusText.textContent = 'Downloading...';
  } else if (grabStatus === 'unavailable') {
    grabStatusText.textContent = 'Earlier copies failed. Get it will look for a new one.';
  }
}

async function openModal(id) {
  const res = await fetch('/books/' + id);
  if (!res.ok) return;
  const book = await res.json();
  currentBookId = book.id;
  document.getElementById('modalCover').innerHTML = coverHtml(book);
  document.getElementById('modalCover').className = 'cover' + (book.cover_url ? '' : ' placeholder') + (book.media === 'audiobook' ? ' square' : '');
  document.getElementById('modalTitle').textContent = book.title || 'Untitled';
  document.getElementById('modalAuthor').textContent = book.author || 'Author unknown';
  const matched = book.confidence && book.confidence > 0;
  const badge = document.getElementById('modalBadge');
  badge.textContent = matched ? 'matched' : 'unverified match';
  badge.className = 'badge ' + (matched ? 'matched' : 'bare');
  document.getElementById('modalSummary').textContent = book.summary || 'No summary available yet.';
  libraryLink.href = book.library_url;
  renderGrabState(book.grab_status);
  clearTimeout(pollTimer);
  releasesPanel.classList.remove('open');
  releaseList.innerHTML = '';
  releaseNote.textContent = '';
  releaseQuery.value = book.search_query;
  overlay.classList.add('open');
  if (book.grabbing_release_id) watchRelease(book.grabbing_release_id, book.id);
}

grabBtn.addEventListener('click', async () => {
  if (!currentBookId) return;
  const bookId = currentBookId;
  grabBtn.disabled = true;
  grabStatusText.textContent = 'Grabbing...';
  try {
    const res = await fetch('/books/' + bookId + '/grab', { method: 'POST' });
    const data = await res.json().catch(() => ({}));
    if (bookId !== currentBookId) return;
    if (res.ok) {
      watchRelease(data.release_id, bookId);
    } else {
      grabBtn.disabled = false;
      if (res.status === 409) data.detail = 'No working copy right now. Try again in a few days.';
      grabStatusText.textContent = data.detail || 'Grab failed';
    }
  } catch (e) {
    grabBtn.disabled = false;
    grabStatusText.textContent = 'Grab failed';
  }
});

const releasesPanel = document.getElementById('releases');
const releaseQuery = document.getElementById('releaseQuery');
const releaseNote = document.getElementById('releaseNote');
const releaseList = document.getElementById('releaseList');
let pollTimer;
let releaseRows = [];

// Release titles come from strangers on the indexers.
function esc(value) {
  return String(value ?? '').replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
}

function sizeText(bytes) {
  if (!bytes) return '?';
  return bytes >= 1048576 ? (bytes / 1048576).toFixed(1) + ' MB' : Math.ceil(bytes / 1024) + ' KB';
}

function releaseHtml(r, i) {
  const meta = [r.indexer, r.published, sizeText(r.size), r.format].filter(Boolean).map(esc).join(' &middot; ');
  const state = r.status === 'new' && !r.fail_reason ? '' :
    `<div class="release-meta"><span class="state ${esc(r.status)}">${r.status === 'new' ? 'last try errored' : esc(r.status)}</span> ${esc(r.fail_reason)}</div>`;
  return `
    <div class="release">
      <div class="release-info">${esc(r.title)}<div class="release-meta">${meta}</div>${state}</div>
      <button data-index="${i}">Grab</button>
    </div>`;
}

async function searchReleases() {
  const bookId = currentBookId;
  releasesPanel.classList.add('open');
  releaseNote.textContent = 'Searching the indexers...';
  releaseList.innerHTML = '';
  try {
    const res = await fetch('/books/' + bookId + '/releases?q=' + encodeURIComponent(releaseQuery.value));
    const data = await res.json().catch(() => ({}));
    if (bookId !== currentBookId) return;
    if (!res.ok) { releaseNote.textContent = data.detail || 'Search failed'; return; }
    releaseRows = data.releases;
    releaseNote.textContent = releaseRows.length ? releaseRows.length + ' releases, newest first' : 'No releases found. Try a shorter search.';
    releaseList.innerHTML = releaseRows.map(releaseHtml).join('');
  } catch (e) {
    releaseNote.textContent = 'Search failed';
  }
}

async function pickRelease(index, button) {
  const bookId = currentBookId;
  const r = releaseRows[index];
  const tried = ['blacklisted', 'downloaded', 'grabbing'].includes(r.status);
  if (tried && !confirm(`This release is already ${r.status}. Grab it anyway?`)) return;
  button.disabled = true;
  grabStatusText.textContent = 'Grabbing...';
  try {
    const res = await fetch('/books/' + bookId + '/releases/grab', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ guid: r.guid, indexer_id: r.indexer_id, title: r.title, force: tried })
    });
    const data = await res.json().catch(() => ({}));
    if (bookId !== currentBookId) return;
    if (res.ok) {
      grabBtn.disabled = true;
      watchRelease(data.release_id, bookId);
    } else {
      button.disabled = false;
      grabStatusText.textContent = data.detail || 'Grab failed';
    }
  } catch (e) {
    button.disabled = false;
    grabStatusText.textContent = 'Grab failed';
  }
}

// Follows a grab until SABnzbd reports back through the webhook.
function watchRelease(releaseId, bookId, note = '') {
  clearTimeout(pollTimer);
  grabStatusText.textContent = note + 'Downloading... you can close this and check My downloads.';
  const poll = async () => {
    if (bookId !== currentBookId || !overlay.classList.contains('open')) return;
    const res = await fetch('/releases/' + releaseId).catch(() => null);
    const r = res && res.ok ? await res.json() : null;
    if (bookId !== currentBookId) return;
    if (!r || r.status === 'grabbing') { pollTimer = setTimeout(poll, 3000); return; }
    if (r.status === 'downloaded') {
      grabStatusText.textContent = note + 'Ready in the library';
      libraryLink.hidden = false;
    } else if (r.retry_release_id) {
      watchRelease(r.retry_release_id, bookId, 'That one failed. Trying another: ');
      return;
    } else {
      grabStatusText.textContent = 'That did not work. See My downloads, or try Other copies.';
    }
    if (releasesPanel.classList.contains('open')) searchReleases();
  };
  pollTimer = setTimeout(poll, 3000);
}

document.getElementById('searchBtn').addEventListener('click', searchReleases);
document.getElementById('releaseForm').addEventListener('submit', (e) => { e.preventDefault(); searchReleases(); });
releaseList.addEventListener('click', (e) => {
  const button = e.target.closest('button[data-index]');
  if (button) pickRelease(Number(button.dataset.index), button);
});

document.getElementById('closeModal').addEventListener('click', () => overlay.classList.remove('open'));
overlay.addEventListener('click', (e) => { if (e.target === overlay) overlay.classList.remove('open'); });

let debounce;
searchInput.addEventListener('input', () => {
  clearTimeout(debounce);
  debounce = setTimeout(resetToFirstPage, 300);
});
categorySelect.addEventListener('change', resetToFirstPage);
everything.addEventListener('change', resetToFirstPage);
findBtn.addEventListener('click', findOnline);
downloadsEl.addEventListener('click', (e) => {
  const row = e.target.closest('.dl');
  if (row) openModal(row.dataset.id);
});
prevPageBtn.addEventListener('click', () => {
  currentOffset = Math.max(currentOffset - PAGE_SIZE, 0);
  loadBooks();
});
nextPageBtn.addEventListener('click', () => {
  currentOffset += PAGE_SIZE;
  loadBooks();
});

const mediaToggle = document.getElementById('mediaToggle');
function showMedia() {
  mediaToggle.querySelectorAll('button').forEach(b => b.classList.toggle('active', b.dataset.media === media));
  document.body.classList.toggle('downloads-view', media === 'downloads');
  loadDownloads();
}
mediaToggle.addEventListener('click', (e) => {
  const button = e.target.closest('button[data-media]');
  if (!button) return;
  media = button.dataset.media;
  if (media !== 'downloads') localStorage.setItem('media', media);
  showMedia();
  if (media !== 'downloads') { grid.innerHTML = ''; resetToFirstPage(); }
});

showMedia();
loadCategories();
loadBooks();
</script>
</body>
</html>
"""
