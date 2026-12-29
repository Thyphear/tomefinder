"""Shared confidence scoring between metadata sources (Open Library, Google
Books, any future source): how confident we are that (title, author) is the
book a cleaned release query means.

Pulled out of app/openlibrary.py so both sources score matches the same way -
confidence numbers need to mean the same thing regardless of which source
found the book, since crawl.py compares them directly to pick the better one.
"""

import difflib
import re

from app.quality import unwrap_title


def normalize(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", " ", text.lower()).strip()


def score_candidate(query: str, title: str, author: "str | None") -> float:
    """Confidence that (title, author) is the book the query means.

    A source's own field order ("title author") doesn't always match ours
    ("author title"), and comparing only one order silently rejected real,
    exact matches over word order alone (confirmed live 2026-12-19:
    "dennis lehane shutter island" vs "Shutter Island"/"Dennis Lehane" scored
    0.5 on a single order). Scores both orders and keeps the higher one, and
    short-circuits to a perfect score when the query is a literal match
    (ignoring case/punctuation) in either order, so an exact hit is never
    left to chance on string-similarity rounding.
    """
    title_author = f"{title} {author or ''}"
    author_title = f"{author or ''} {title}"

    norm_query = normalize(query)
    if norm_query in (normalize(title_author), normalize(author_title)):
        return 1.0

    query_lower = query.lower()
    return max(
        difflib.SequenceMatcher(None, query_lower, title_author.lower()).ratio(),
        difflib.SequenceMatcher(None, query_lower, author_title.lower()).ratio(),
    )


# Words that can follow a title in a release name without making it another book.
_AFTER_TITLE = {
    "a", "an", "the", "novel", "epub", "mobi", "azw3", "azw", "pdf", "m4b", "m4a", "mp3", "flac", "retail",
    "repack", "ebook", "audiobook", "audio", "book", "unabridged", "abridged", "kbps", "read", "narrated",
    "by", "vol", "volume", "series", "edition", "english", "eng", "us", "uk",
}


def _bare(text: str) -> str:
    return re.sub(r"^(the|a|an) ", "", normalize(text))


def extends_title(release_name: str, title: str, author: "str | None") -> bool:
    """True when the release names a longer title than the one matched: "The
    Wild Robot Protects" is not "The Wild Robot".
    """
    wanted = _bare(re.sub(r"[\[(].*?[\])]", " ", title).split(":")[0])
    if not wanted:
        return False
    segments = [_bare(s) for s in re.split(r"[-:,\[\](){}]", unwrap_title(release_name))]
    if wanted in segments:
        return False
    skip = _AFTER_TITLE | set(normalize(author or "").split())
    return any(
        segment.startswith(wanted + " ")
        and any(w not in skip and not any(c.isdigit() for c in w) for w in segment[len(wanted):].split())
        for segment in segments
    )
