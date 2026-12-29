"""Turn a messy indexer release name into something worth searching Open Library with.

Real samples pulled from Prowlarr (2026-12-19) for the same book:
    "Weir, Andy - Project Hail Mary"
    "Project Hail Mary - Andy Weir;"
    "Andy.Weir-Project.Hail.Mary.A.Novel.2021.Retail.EPUB.eBook-BitBook"

Format varies too much to reliably split "title" from "author" with total
confidence, but one structural pattern dominates real release names: a
hyphen-separated "Author - [Series NN -] Title" layout. clean_release_title()
keeps the full noise-stripped string (used for display and dedupe, so distinct
volumes in a series never collapse into one bare entry). build_search_query()
goes further for Open Library specifically: it keeps only the author and the
final title segment, dropping the series name/number in between and any
trailing edition tag, because Open Library's search reliably returns nothing
for a long, noisy query even when it has the exact book under a shorter form
of the same string (confirmed live 2026-12-19 - see openlibrary.py).
"""

import re

from app.quality import unwrap_title

# Container/format words that are never part of a real title. Deliberately short:
# words like "updated" or "expanded" can be genuine title words (e.g. "Boundaries
# Updated and Expanded"), so a broad stoplist would wrongly eat real titles.
_FORMAT_TAGS = {
    "epub", "mobi", "azw3", "azw", "pdf", "cbr", "cbz",
    "retail", "repack", "ebook", "e-book", "hybrid", "scan", "ocr",
}

# Scene-style language tags, same bucket as format tags - noise, never title words.
_LANGUAGE_TAGS = {
    "finnish", "french", "german", "spanish", "italian", "dutch",
    "portuguese", "swedish", "norwegian", "danish", "polish", "russian",
}

_MAGAZINE_MARKERS = ("magazine", "newspaper")

# A trailing scene-group suffix like "-BitBook" or "-Zoomer": short, no spaces,
# following real words.
_GROUP_SUFFIX_RE = re.compile(r"-[A-Za-z0-9]{2,15}$")

# Trailing edition/version noise on a title segment: "v5 0", "v5", or a lone
# region code. Confirmed live 2026-12-19: stripping these turned several
# zero-result Open Library queries into exact matches.
_EDITION_TAIL_RE = re.compile(r"\s+v\d+(\s+\d+)?$", re.IGNORECASE)
_REGION_TAIL_RE = re.compile(r"\s+(UK|US|AU|CA|NZ|IE)$", re.IGNORECASE)


def is_probably_periodical(raw_title: str) -> bool:
    """True for magazines/newspapers miscategorized under the ebook category.

    Confirmed real finding 2026-12-19: NZBgeek tags Finnish magazine scans
    (e.g. "Ymparisto.Ja.Terveys.No.07.2026.FiNNiSH.HYBRiD.MAGAZiNE") under
    Books/EBook (7020), not Books/Mags. The word "MAGAZINE" is a reliable
    scene-tag marker for this, so filter on it rather than trusting the category.
    """
    lowered = raw_title.lower()
    return any(marker in lowered for marker in _MAGAZINE_MARKERS)


def _light_clean(raw_title: str) -> str:
    """Shared first pass: strip punctuation noise and the scene-group suffix,
    but keep any " - " structure intact for build_search_query to read."""
    text = unwrap_title(raw_title).replace(".", " ").replace("_", " ").replace(";", " ")
    text = re.sub(r"[\[\](){}]", " ", text)
    text = _GROUP_SUFFIX_RE.sub("", text)
    return re.sub(r"\s+", " ", text).strip(" -,")


def _drop_noise_words(text: str) -> str:
    words = text.split()
    kept = [
        w for w in words
        if w.lower().strip(",.") not in _FORMAT_TAGS
        and w.lower().strip(",.") not in _LANGUAGE_TAGS
    ]
    return re.sub(r"\s+", " ", " ".join(kept)).strip()


def clean_release_title(raw_title: str) -> str:
    """Full noise-stripped title: used for display and as the bare-entry
    dedupe key, so it keeps series/volume numbers - collapsing those would
    hide genuinely different books behind one bare row.
    """
    text = _light_clean(raw_title)
    # Many real release names glue author and title together with a bare
    # hyphen and no surrounding spaces (e.g. "Joanna Kavenna-Zed"). Open
    # Library's search treats that as one unmatchable token, so split on
    # every remaining hyphen - confirmed live 2026-12-19.
    text = text.replace("-", " ")
    text = re.sub(r"\s+", " ", text).strip(" -,")
    return _drop_noise_words(text)


def build_search_query(raw_title: str) -> str:
    """Best-guess query for Open Library: author + title only.

    Splits on " - " (the dominant real-world separator: "Author - Title" or
    "Author - Series NN - Title") and keeps just the first segment (author)
    and the last (title), dropping any series name/number in between and
    trailing edition noise on the title. Falls back to the full cleaned
    string when no such structure is found.
    """
    text = _light_clean(raw_title)
    segments = [s.strip(" ,") for s in re.split(r"\s+-\s+", text) if s.strip(" ,")]

    if len(segments) >= 2:
        author = segments[0]
        title = segments[-1]
        title = _EDITION_TAIL_RE.sub("", title)
        title = _REGION_TAIL_RE.sub("", title)
        candidate = f"{author} {title}"
    else:
        candidate = text.replace("-", " ")

    candidate = re.sub(r"\s+", " ", candidate).strip(" -,")
    return _drop_noise_words(candidate)


_PART_COUNTER_RE = re.compile(r"[\[(]\s*0*\d+\s*/\s*0*(\d+)\s*[\])]")
_LOOSE_TRACK_RE = re.compile(r"\s\d+-\d{2}\.(mp3|m4a)$", re.IGNORECASE)


def is_audio_fragment(title: str, size: "int | None") -> bool:
    """One scrap of a multipart audiobook post, listed as if it were the book."""
    if not size:
        return False
    if size < 10_000_000:
        return True
    if size >= 100_000_000:
        return False
    part = _PART_COUNTER_RE.search(title)
    return bool(part and int(part.group(1)) > 1) or bool(_LOOSE_TRACK_RE.search(title))
