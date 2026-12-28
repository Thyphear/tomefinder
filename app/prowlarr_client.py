"""Pages through Prowlarr's unified search for the ebook category.

Confirmed live against Prowlarr 2026-12-19: NZBgeek and NZBFinder both expose
Books/EBook as category 7020. Offset-based pagination works (each call shifts
the underlying per-indexer Newznab offset), returning roughly 100 results per
configured indexer per call regardless of the requested "limit".
"""

from collections.abc import Iterator
from typing import Any

import httpx

from app.config import MEDIA_CATEGORIES, PROWLARR_API_KEY, PROWLARR_URL

PAGE_SIZE = 100

# NZBFinder returns 403 to httpx's default "python-httpx/x" name (confirmed
# 2026-12-28), so NZB fetches have to announce themselves as something else.
USER_AGENT = "Tomefinder/1.0"


def iter_releases(
    client: httpx.Client, max_pages: "int | None" = None, media: str = "ebook"
) -> Iterator[dict[str, Any]]:
    offset = 0
    page = 0
    while True:
        resp = client.get(
            f"{PROWLARR_URL}/api/v1/search",
            params={
                "query": "",
                "categories": MEDIA_CATEGORIES[media],
                "type": "search",
                "limit": PAGE_SIZE,
                "offset": offset,
            },
            headers={"X-Api-Key": PROWLARR_API_KEY},
            timeout=60.0,
        )
        resp.raise_for_status()
        results = resp.json()
        if not results:
            return

        for item in results:
            if item.get("guid"):
                yield item

        page += 1
        if max_pages is not None and page >= max_pages:
            return
        offset += PAGE_SIZE


def search_releases(
    query: str, client: httpx.Client, indexer_id: "int | None" = None, media: str = "ebook"
) -> list[dict[str, Any]]:
    """A live search, across every indexer unless one is named."""
    params: dict[str, Any] = {
        "query": query,
        "categories": MEDIA_CATEGORIES[media],
        "type": "search",
        "limit": PAGE_SIZE,
        "offset": 0,
    }
    if indexer_id is not None:
        params["indexerIds"] = indexer_id
    resp = client.get(
        f"{PROWLARR_URL}/api/v1/search",
        params=params,
        headers={"X-Api-Key": PROWLARR_API_KEY},
        timeout=90.0,
    )
    resp.raise_for_status()
    return resp.json()


class ReleaseExpired(RuntimeError):
    """The release is no longer on the indexer (removed, or our record of
    its guid is stale beyond what a title re-search can recover)."""


def refresh_download_url(
    guid: str, indexer_id: int, raw_title: str, client: httpx.Client, media: str = "ebook"
) -> str:
    """A release's stored downloadUrl is a short-lived token tied to the
    original search, not a stable link to the file - confirmed live
    2026-12-20: the same URL 403s once more than roughly an hour has passed,
    even on a release nobody has ever tried to fetch before, and this is NOT
    single-use (a never-touched, hours-old release still 403s). Re-searching
    by the stored raw_title, scoped to the release's own indexer, reliably
    turns up the same guid with a fresh token - confirmed this returns the
    identical guid moments after ingest. Sonarr/Radarr avoid this entirely by
    always grabbing immediately after searching; Tomefinder's browse-then-
    grab-later design means it has to re-search at grab time instead.
    """
    resp = client.get(
        f"{PROWLARR_URL}/api/v1/search",
        params={
            "query": raw_title,
            "categories": MEDIA_CATEGORIES[media],
            "type": "search",
            "limit": 20,
            "offset": 0,
            "indexerIds": indexer_id,
        },
        headers={"X-Api-Key": PROWLARR_API_KEY},
        timeout=30.0,
    )
    resp.raise_for_status()
    for item in resp.json():
        if item.get("guid") == guid:
            return item["downloadUrl"]
    raise ReleaseExpired(f"Release {guid!r} no longer found on indexer {indexer_id}")


def fetch_nzb(download_url: str, client: httpx.Client) -> bytes:
    """Fetches a release's own downloadUrl and returns the raw NZB bytes.

    Confirmed live 2026-12-20: hitting this URL does NOT make Prowlarr push
    the release to its own configured download client - that download
    client config only matters for Sonarr/Radarr-style consumers. This
    endpoint is a pure proxy that redirects (301) straight to the actual
    indexer's getnzb URL and streams back the NZB file itself. httpx doesn't
    follow redirects by default, so follow_redirects=True is required or the
    fetch never reaches the indexer. The caller is responsible for handing
    these bytes to the download client directly (see app.sabnzbd_client).
    """
    resp = client.get(
        download_url,
        headers={"User-Agent": USER_AGENT},
        timeout=60.0,
        follow_redirects=True,
    )
    resp.raise_for_status()
    return resp.content
