"""Pages through Prowlarr's unified search for the ebook category.

Confirmed live against Prowlarr 2026-12-19: NZBgeek and NZBFinder both expose
Books/EBook as category 7020. Offset-based pagination works (each call shifts
the underlying per-indexer Newznab offset), returning roughly 100 results per
configured indexer per call regardless of the requested "limit".
"""

from collections.abc import Iterator
from typing import Any

import httpx

from app.config import EBOOK_CATEGORY, PROWLARR_API_KEY, PROWLARR_URL

PAGE_SIZE = 100


def iter_ebook_releases(
    client: httpx.Client, max_pages: "int | None" = None
) -> Iterator[dict[str, Any]]:
    offset = 0
    page = 0
    while True:
        resp = client.get(
            f"{PROWLARR_URL}/api/v1/search",
            params={
                "query": "",
                "categories": EBOOK_CATEGORY,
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