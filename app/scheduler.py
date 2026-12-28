"""Keeps the catalog current: pulls new releases and matches them on a timer."""

import logging
import threading
import time

from app import crawl
from app.config import (
    REFRESH_INTERVAL_HOURS,
    REFRESH_MATCH_LIMIT,
    REFRESH_MAX_PAGES,
    REFRESH_START_DELAY_SECONDS,
    REFRESH_STOP_AFTER_KNOWN,
)

log = logging.getLogger("uvicorn.error")


def refresh_once() -> None:
    """One ingest and one match. Each is tried even if the other fails."""
    try:
        result = crawl.ingest_releases(REFRESH_MAX_PAGES, REFRESH_STOP_AFTER_KNOWN)
        log.info("scheduled ingest: %s", result)
    except Exception:
        log.exception("scheduled ingest failed")
    try:
        result = crawl.match_unmatched_releases(REFRESH_MATCH_LIMIT)
        log.info("scheduled match: %s", result)
    except Exception:
        log.exception("scheduled match failed")


def _loop() -> None:
    time.sleep(REFRESH_START_DELAY_SECONDS)
    while True:
        refresh_once()
        time.sleep(REFRESH_INTERVAL_HOURS * 3600)


def start() -> None:
    if REFRESH_INTERVAL_HOURS <= 0:
        log.info("scheduled refresh is off")
        return
    threading.Thread(target=_loop, name="refresh", daemon=True).start()
    log.info("scheduled refresh every %s hours", REFRESH_INTERVAL_HOURS)
