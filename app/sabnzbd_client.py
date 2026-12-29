"""Pushes a fetched NZB straight into SABnzbd's queue.

Confirmed live 2026-12-20: Prowlarr's own "Download Clients" category
mapping (the one configured for the ebooks category on its SABnzbd client)
is not consulted by a plain GET on a release's downloadUrl - that only
matters for Sonarr/Radarr-style consumers that use Prowlarr as an indexer
proxy. For a standalone app like Tomefinder, the actual push has to be done
ourselves: fetch the NZB bytes (app.prowlarr_client.fetch_nzb), then post
them directly to SABnzbd's own addfile API with the category we want.
"""

import httpx

from app.config import SABNZBD_API_KEY, SABNZBD_AUDIO_CATEGORY, SABNZBD_CATEGORY, SABNZBD_URL


def add_nzb(nzb_bytes: bytes, filename: str, client: httpx.Client, media: str = "ebook") -> "str | None":
    """Returns SABnzbd's id for the queued job."""
    category = SABNZBD_AUDIO_CATEGORY if media == "audiobook" else SABNZBD_CATEGORY
    resp = client.post(
        f"{SABNZBD_URL}/api",
        params={"mode": "addfile", "cat": category, "apikey": SABNZBD_API_KEY, "output": "json"},
        files={"name": (filename, nzb_bytes, "application/x-nzb")},
        timeout=30.0,
    )
    resp.raise_for_status()
    data = resp.json()
    if not data.get("status"):
        raise RuntimeError(f"SABnzbd rejected the NZB: {data}")
    ids = data.get("nzo_ids") or []
    return ids[0] if ids else None


def lookup(nzo_ids: list, client: httpx.Client) -> "tuple[dict, dict]":
    """(queue, history) entries for these jobs, keyed by SABnzbd id."""
    found = []
    for mode in ("queue", "history"):
        resp = client.get(
            f"{SABNZBD_URL}/api",
            params={"mode": mode, "nzo_ids": ",".join(nzo_ids), "apikey": SABNZBD_API_KEY, "output": "json"},
            timeout=30.0,
        )
        resp.raise_for_status()
        found.append({slot["nzo_id"]: slot for slot in resp.json()[mode]["slots"]})
    return found[0], found[1]
