"""Follows every download in SABnzbd itself, so a request always ends in
"ready" or "failed" even when the post-processing script never reports back.
"""

import logging
import threading
import time
from datetime import datetime, timedelta

import httpx

from app.config import WATCH_INTERVAL_SECONDS
from app.db import SessionLocal
from app.grab import finish
from app.models import Release, ReleaseStatus
from app.sabnzbd_client import lookup

log = logging.getLogger("uvicorn.error")

# How long a download may be in neither SABnzbd list before we call it lost.
LOST_AFTER = timedelta(minutes=10)


def check_once(client: httpx.Client) -> None:
    with SessionLocal() as session:
        active = session.query(Release).filter(Release.status == ReleaseStatus.grabbing).all()
        if not active:
            return
        now = datetime.utcnow()
        for release in [r for r in active if not r.nzo_id]:
            # Either mid-fetch right now, or left over from before downloads
            # were tracked. The leftovers go back to untried.
            if not release.requested_at or now - release.requested_at > LOST_AFTER:
                release.status = ReleaseStatus.new
        session.commit()
        tracked = [r for r in active if r.nzo_id and r.status == ReleaseStatus.grabbing]
        if not tracked:
            return
        queue, history = lookup([r.nzo_id for r in tracked], client)
        for release in tracked:
            slot = queue.get(release.nzo_id)
            if slot:
                release.stage = "Waiting" if slot.get("status") in ("Queued", "Paused") else "Downloading"
                release.progress = int(float(slot.get("percentage") or 0))
                session.commit()
                continue
            slot = history.get(release.nzo_id)
            if not slot:
                if release.requested_at and now - release.requested_at > LOST_AFTER:
                    finish(session, release, "failed", "complete_dir missing: download vanished from SABnzbd", client)
                continue
            if slot.get("status") == "Completed":
                finish(session, release, "completed", None, client)
            elif slot.get("status") == "Failed":
                finish(session, release, "failed", slot.get("fail_message") or "Download failed", client)
            else:
                release.stage = "Unpacking"
                release.progress = 100
                session.commit()


def _loop() -> None:
    while True:
        time.sleep(WATCH_INTERVAL_SECONDS)
        try:
            with httpx.Client() as client:
                check_once(client)
        except Exception as e:  # SABnzbd being away must not end the watch
            log.warning("download watch failed: %s", type(e).__name__)


def start() -> None:
    if WATCH_INTERVAL_SECONDS > 0:
        threading.Thread(target=_loop, name="watch", daemon=True).start()
