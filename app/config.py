import os

PROWLARR_URL = os.environ.get("PROWLARR_URL", "http://10.0.1.155:9696")
PROWLARR_API_KEY = os.environ["PROWLARR_API_KEY"]
EBOOK_CATEGORY = 7020

DATABASE_URL = os.environ["DATABASE_URL"]

OPENLIBRARY_BASE = "https://openlibrary.org"
OPENLIBRARY_COVERS_BASE = "https://covers.openlibrary.org"
OPENLIBRARY_USER_AGENT = os.environ.get(
    "OPENLIBRARY_USER_AGENT", "Tomefinder/0.1 (personal homelab catalog; contact: homelab admin)"
)
OPENLIBRARY_RATE_LIMIT_SECONDS = float(os.environ.get("OPENLIBRARY_RATE_LIMIT_SECONDS", "1.0"))

MATCH_CONFIDENCE_THRESHOLD = float(os.environ.get("MATCH_CONFIDENCE_THRESHOLD", "0.6"))