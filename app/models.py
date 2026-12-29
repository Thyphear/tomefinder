import enum
from datetime import datetime

from sqlalchemy import (
    BigInteger,
    Column,
    Boolean,
    DateTime,
    Enum,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import relationship

from app.db import Base


class ReleaseStatus(str, enum.Enum):
    new = "new"
    grabbing = "grabbing"
    downloaded = "downloaded"
    failed = "failed"
    blacklisted = "blacklisted"


class Book(Base):
    """One catalog card. May have several candidate Releases behind it."""

    __tablename__ = "books"

    id = Column(Integer, primary_key=True)
    media = Column(String, default="ebook", server_default="ebook", nullable=False)
    open_library_key = Column(String, unique=True, nullable=True, index=True)
    google_books_id = Column(String, unique=True, nullable=True, index=True)
    dedupe_key = Column(String, unique=True, nullable=True, index=True)
    title = Column(String, nullable=False)
    author = Column(String, nullable=True)
    cover_url = Column(String, nullable=True)
    summary = Column(Text, nullable=True)
    category = Column(String, nullable=True)
    confidence = Column(Float, nullable=True)
    published_year = Column(Integer, nullable=True)
    # True when every release behind the card says it is not English.
    foreign_only = Column(Boolean, default=False, server_default="0", nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    releases = relationship("Release", back_populates="book")


class Release(Base):
    """One downloadable candidate for a Book, as seen on an indexer via Prowlarr."""

    __tablename__ = "releases"

    id = Column(Integer, primary_key=True)
    media = Column(String, default="ebook", server_default="ebook", nullable=False)
    guid = Column(String, unique=True, nullable=False, index=True)
    indexer_id = Column(Integer, nullable=False)
    indexer_name = Column(String, nullable=False)
    raw_title = Column(String, nullable=False)
    cleaned_query = Column(String, nullable=False)
    download_url = Column(Text, nullable=False)
    size_bytes = Column(BigInteger, nullable=True)
    publish_date = Column(DateTime, nullable=True)
    status = Column(Enum(ReleaseStatus), default=ReleaseStatus.new, nullable=False)
    fail_reason = Column(String, nullable=True)
    # Set when someone asks for it; how the download is followed in SABnzbd.
    requested_at = Column(DateTime, nullable=True)
    nzo_id = Column(String, nullable=True)
    stage = Column(String, nullable=True)
    progress = Column(Integer, nullable=True)
    book_id = Column(Integer, ForeignKey("books.id"), nullable=True, index=True)
    first_seen = Column(DateTime, default=datetime.utcnow)
    last_seen = Column(DateTime, default=datetime.utcnow)

    book = relationship("Book", back_populates="releases")
