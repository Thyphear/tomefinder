from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import declarative_base, sessionmaker

from app.config import DATABASE_URL

engine = create_engine(DATABASE_URL, pool_pre_ping=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
Base = declarative_base()


def init_db() -> None:
    from app import models  # noqa: F401  (registers models on Base before create_all)

    Base.metadata.create_all(bind=engine)
    # create_all() does not add columns to tables that already exist.
    added = {
        "books": {"media": "VARCHAR NOT NULL DEFAULT 'ebook'", "foreign_only": "BOOLEAN NOT NULL DEFAULT FALSE"},
        "releases": {
            "media": "VARCHAR NOT NULL DEFAULT 'ebook'",
            "requested_at": "TIMESTAMP",
            "nzo_id": "VARCHAR",
            "stage": "VARCHAR",
            "progress": "INTEGER",
        },
    }
    for table, columns in added.items():
        present = {c["name"] for c in inspect(engine).get_columns(table)}
        for name, kind in columns.items():
            if name not in present:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {kind}"))
