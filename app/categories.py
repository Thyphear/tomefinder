"""Maps Open Library's noisy subject tags onto Daniel's curated genre list.

Open Library subjects are free-text and often unusable directly (thousands of
near-duplicate tags, e.g. "Protected DAISY", "Accessible book"). Daniel chose a
curated fixed list over raw subjects (2026-12-19 interview) for a consistent
browse experience.
"""

CURATED_CATEGORIES = [
    "Fiction",
    "Sci-Fi / Fantasy",
    "Mystery / Thriller",
    "Romance",
    "Christian / Religion",
    "Business",
    "Biography / Memoir",
    "Non-Fiction",
]

_SUBJECT_KEYWORDS: dict[str, list[str]] = {
    "Sci-Fi / Fantasy": ["science fiction", "fantasy", "dystopia", "space opera"],
    "Mystery / Thriller": ["mystery", "thriller", "detective", "crime"],
    "Romance": ["romance", "love stories"],
    "Christian / Religion": [
        "christian", "christianity", "religion", "bible", "spirituality", "faith",
    ],
    "Business": ["business", "management", "economics", "entrepreneurship", "finance"],
    "Biography / Memoir": ["biography", "autobiography", "memoir"],
    "Non-Fiction": [
        "nonfiction", "non-fiction", "self-help", "history", "science", "psychology",
    ],
    "Fiction": ["fiction", "novel"],
}


def map_subjects_to_category(subjects: list[str]) -> "str | None":
    lowered = [s.lower() for s in subjects]
    for category, keywords in _SUBJECT_KEYWORDS.items():
        for keyword in keywords:
            if any(keyword in subject for subject in lowered):
                return category
    return None