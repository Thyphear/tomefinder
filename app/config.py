import os

PROWLARR_URL = os.environ.get("PROWLARR_URL", "http://10.0.1.155:9696")
PROWLARR_API_KEY = os.environ["PROWLARR_API_KEY"]
EBOOK_CATEGORY = 7020
AUDIOBOOK_CATEGORY = 3030
# What a book or release is, and which indexer category it comes from.
MEDIA_CATEGORIES = {"ebook": EBOOK_CATEGORY, "audiobook": AUDIOBOOK_CATEGORY}

# Grabbing a release means fetching its NZB from Prowlarr's proxy and pushing
# it to SABnzbd ourselves (confirmed live 2026-12-20: Prowlarr's own download
# client config is not in this path for a standalone consumer like this app).
SABNZBD_URL = os.environ.get("SABNZBD_URL", "http://10.0.1.155:30055")
SABNZBD_API_KEY = os.environ["SABNZBD_API_KEY"]
SABNZBD_CATEGORY = os.environ.get("SABNZBD_CATEGORY", "ebooks")
# The category that runs the audiobook mover script.
SABNZBD_AUDIO_CATEGORY = os.environ.get("SABNZBD_AUDIO_CATEGORY", "audio")

DATABASE_URL = os.environ["DATABASE_URL"]

OPENLIBRARY_BASE = "https://openlibrary.org"
OPENLIBRARY_COVERS_BASE = "https://covers.openlibrary.org"
OPENLIBRARY_USER_AGENT = os.environ.get(
    "OPENLIBRARY_USER_AGENT", "Tomefinder/0.1 (personal homelab catalog; contact: homelab admin)"
)
OPENLIBRARY_RATE_LIMIT_SECONDS = float(os.environ.get("OPENLIBRARY_RATE_LIMIT_SECONDS", "1.0"))

# Optional: unset by default. Without it, Google's keyless tier returns a
# hard zero-query daily quota (confirmed live 2026-12-19), so this client
# just contributes nothing until a free Google Cloud API key is set here.
GOOGLE_BOOKS_API_KEY = os.environ.get("GOOGLE_BOOKS_API_KEY")
GOOGLE_BOOKS_RATE_LIMIT_SECONDS = float(os.environ.get("GOOGLE_BOOKS_RATE_LIMIT_SECONDS", "0.5"))

AUDIBLE_RATE_LIMIT_SECONDS = float(os.environ.get("AUDIBLE_RATE_LIMIT_SECONDS", "0.3"))

MATCH_CONFIDENCE_THRESHOLD = float(os.environ.get("MATCH_CONFIDENCE_THRESHOLD", "0.6"))

# Shared secret the SABnzbd post-processing script authenticates with when it
# calls back into /api/webhooks/sabnzbd to report a grab's outcome.
TOMEFINDER_API_KEY = os.environ["TOMEFINDER_API_KEY"]

# Scheduled catalog refresh. Set REFRESH_INTERVAL_HOURS=0 to turn it off. The
# page cap protects the indexers' daily API limits.
REFRESH_INTERVAL_HOURS = float(os.environ.get("REFRESH_INTERVAL_HOURS", "24"))
REFRESH_START_DELAY_SECONDS = float(os.environ.get("REFRESH_START_DELAY_SECONDS", "300"))
REFRESH_MAX_PAGES = int(os.environ.get("REFRESH_MAX_PAGES", "30"))
REFRESH_STOP_AFTER_KNOWN = int(os.environ.get("REFRESH_STOP_AFTER_KNOWN", "500"))
REFRESH_MATCH_LIMIT = int(os.environ.get("REFRESH_MATCH_LIMIT", "5000"))

# How often downloads are checked against SABnzbd. 0 turns it off.
WATCH_INTERVAL_SECONDS = float(os.environ.get("WATCH_INTERVAL_SECONDS", "10"))
# Where finished books are read and listened to (Audiobookshelf).
LIBRARY_URL = os.environ.get("LIBRARY_URL", "http://10.0.1.155:30067")
