from fastapi import BackgroundTasks, FastAPI
from sqlalchemy import func

from app import crawl
from app.db import SessionLocal, init_db
from app.models import Book

app = FastAPI(title="Tomefinder")


@app.on_event("startup")
def on_startup() -> None:
    init_db()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/admin/crawl/ingest")
def trigger_ingest(background_tasks: BackgroundTasks, max_pages: "int | None" = None) -> dict:
    background_tasks.add_task(crawl.ingest_releases, max_pages)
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
def list_books(category: "str | None" = None, q: "str | None" = None, limit: int = 50):
    session = SessionLocal()
    try:
        query = session.query(Book)
        if category:
            query = query.filter(Book.category == category)
        if q:
            query = query.filter(Book.title.ilike(f"%{q}%"))
        books = query.order_by(Book.id.desc()).limit(limit).all()
        return [
            {
                "id": b.id,
                "title": b.title,
                "author": b.author,
                "cover_url": b.cover_url,
                "category": b.category,
                "confidence": b.confidence,
            }
            for b in books
        ]
    finally:
        session.close()