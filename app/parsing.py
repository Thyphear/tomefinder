"""Turn a messy indexer release name into something worth searching Open Library with.

Real samples pulled from Prowlarr (2026-12-19) for the same book:
    "Weir, Andy - Project Hail Mary"
    "Project Hail Mary - Andy Weir;"
    "Andy.Weir-Project.Hail.Mary.A.Novel.2021.Retail.EPUB.eBook-BitBook"

Format varies too much to reliably split "title" from "author" up front. Instead
this strips scene/format noise and hands the whole remaining string to Open
Library's full-text search, which ranks on relevance across title+author anyway.
Confidence is scored afterward against what Open Library actually returns.
"""

import re

# Container/format words that are never part of a real title. Deliberately short:
# words like "updated" or "expanded" can be genuine title words (e.g. "Boundaries
# Updated and Expanded"), so a broad stoplist would wrongly eat real titles.
_FORMAT_TAGS = {
    "epub", "mobi", "azw3", "azw", "pdf", "cbr", "cbz",
    "retail", "repack", "ebook", "e-book", "hybrid", "scan", "ocr",
}

_MAGAZINE_MARKERS = ("magazine", "newspaper")

# A trailing scene-group suffix like "-BitBook" or "-Zoomer": short, no spaces,
# following real words. Must run before bare hyphens are turned into spaces
# below, or this pattern would never match.
_GROUP_SUFFIX_RE = re.compile(r"-[A-Za-z0-9]{2,15}$")


def is_probably_periodical(raw_title: str) -> bool:
    """True for magazines/newspapers miscategorized under the ebook category.

    Confirmed real finding 2026-12-19: NZBgeek tags Finnish magazine scans
    (e.g. "Ymparisto.Ja.Terveys.No.07.2026.FiNNiSH.HYBRiD.MAGAZiNE") under
    Books/EBook (7020), not Books/Mags. The word "MAGAZINE" is a reliable
    scene-tag marker for this, so filter on it rather than trusting the category.
    """
    lowered = raw_title.lower()
    return any(marker in lowered for marker in _MAGAZINE_MARKERS)


def clean_release_title(raw_title: str) -> str:
    """Strip scene noise, leaving a string worth passing to Open Library's search."""
    text = raw_title.replace(".", " ").replace("_", " ").replace(";", " ")
    text = re.sub(r"[\[\](){}]", " ", text)
    text = _GROUP_SUFFIX_RE.sub("", text)
    # Many real release names glue author and title together with a bare hyphen
    # and no surrounding spaces (e.g. "Joanna Kavenna-Zed"). Open Library's
    # search treats that as one unmatchable token, so split on every remaining
    # hyphen - confirmed live 2026-12-19: this alone turned several zero-result
    # queries into exact matches.
    text = text.replace("-", " ")

    words = text.split()
    kept = [w for w in words if w.lower().strip(",.") not in _FORMAT_TAGS]
    cleaned = " ".join(kept)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -,")
    return cleaned
