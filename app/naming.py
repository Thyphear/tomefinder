"""Builds the clean "Author Name - Title Year" folder/file name a grabbed
book gets renamed to before Audiobookshelf ever sees it, instead of whatever
scene-release junk (fname.lname.-.title.year.lang.type) the indexer gave it.

Sanitizes against Windows/SMB-illegal characters, not just POSIX, since
Daniel's main PC touches this folder over the network (confirmed 2026-12-20).
"""

import re

_ILLEGAL_CHARS = re.compile(r'[\\/:*?"<>|]')


def _sanitize(value: str) -> str:
    cleaned = _ILLEGAL_CHARS.sub("", value)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.rstrip(". ") or "Untitled"


def canonical_name(author: "str | None", title: str, year: "int | None") -> str:
    """"Andy Weir - Project Hail Mary 2021" - author/dash omitted when the
    book has no author on file (a bare, unmatched release).
    """
    safe_title = _sanitize(title)
    name = f"{_sanitize(author)} - {safe_title}" if author else safe_title
    if year:
        name = f"{name} {year}"
    return name
