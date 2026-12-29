"""Matches audiobook release names against Audible's public catalog."""

import html
import re
from dataclasses import dataclass

import httpx

from app.matching import extends_title, normalize, score_candidate
from app.parsing import build_search_query
from app.quality import unwrap_title

AUDIBLE_URL = "https://api.audible.com/1.0/catalog/products"

# Encoding and posting noise that audiobook release names carry.
_NOISE_RE = re.compile(
    r"\b(\d+\s*k(bps|b)?|\d+\s*khz|m4b|mp3|m4a|aac|unabridged|abridged|audio ?book|retail|"
    r"per req( nmr)?|as req|repost|narrated by .*|read by .*)\b",
    re.IGNORECASE,
)


@dataclass
class AudibleResult:
    asin: str
    title: str
    author: "str | None"
    cover_url: "str | None"
    summary: "str | None"
    subjects: list
    published_year: "int | None"
    confidence: float


def _strip_noise(raw_title: str) -> str:
    text = re.sub(r"(\.nzb)?(-[0-9a-f]{6})?$", "", unwrap_title(raw_title))
    # "-53Life.m4b" style poster tag and extension.
    text = re.sub(r"(-\w+)?\.(m4b|mp3|m4a)$", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\[?graphic ?audio[^\]]*\]?|\bpart \d+\b", " ", text, flags=re.IGNORECASE)
    text = _NOISE_RE.sub(" ", text.replace("_", " "))
    text = re.sub(r"[\[(]\s*[\])]", " ", text)
    return re.sub(r"\s+", " ", text).strip(" .-")


def audio_query(raw_title: str) -> str:
    return build_search_query(_strip_noise(raw_title))


def split_name(raw_title: str) -> "tuple[str | None, str]":
    """(author, title) from "Author - [Series NN -] Title", for unmatched ones."""
    text = _strip_noise(raw_title)
    parts = [p.strip() for p in re.split(r"\s+-\s+", text) if p.strip()]
    if len(parts) >= 2:
        return parts[0], parts[-1]
    return None, text


def _score(raw_title: str, query: str, title: str, author: "str | None") -> float:
    score = score_candidate(query, title, author)
    # Long, noisy names score low on similarity even when the whole title and
    # the author's surname are plainly in them.
    haystack = f" {normalize(raw_title)} "
    surname = normalize(author or "").split()
    if surname and f" {surname[-1]} " in haystack:
        whole = normalize(title)
        if len(whole) > 3 and f" {whole} " in haystack:
            score = max(score, 0.9)
        # Audible pads titles with "Series: Title: Tagline". Only the part the
        # release name ends on counts, so a series name can't match any volume.
        for part in title.split(":"):
            part = normalize(part)
            if len(part) > 3 and f" {normalize(query)}".endswith(f" {part}"):
                score = max(score, 0.9)
    return score


def search(raw_title: str, client: httpx.Client) -> "AudibleResult | None":
    query = audio_query(raw_title)
    if not query:
        return None
    try:
        resp = client.get(
            AUDIBLE_URL,
            params={
                "keywords": query,
                "num_results": 5,
                "response_groups": "contributors,product_desc,product_attrs,media,category_ladders",
            },
            timeout=20.0,
        )
        resp.raise_for_status()
        products = resp.json().get("products", [])
    except (httpx.HTTPError, ValueError):
        return None

    best = None
    for p in products:
        title = p.get("title")
        if not title:
            continue
        author = ", ".join(a["name"] for a in p.get("authors", [])[:2] if a.get("name")) or None
        if extends_title(raw_title, title, author):
            continue
        score = _score(raw_title, query, title, author)
        if best is None or score > best.confidence:
            summary = re.sub(r"<[^>]+>", " ", p.get("merchandising_summary") or "")
            released = (p.get("release_date") or "")[:4]
            best = AudibleResult(
                asin=p["asin"],
                title=title,
                author=author,
                cover_url=(p.get("product_images") or {}).get("500"),
                summary=re.sub(r"\s+", " ", html.unescape(summary)).strip() or None,
                subjects=[step["name"] for ladder in p.get("category_ladders", []) for step in ladder.get("ladder", [])],
                published_year=int(released) if released.isdigit() else None,
                confidence=score,
            )
    return best
