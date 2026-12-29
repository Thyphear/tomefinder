"""What makes a release worth showing and worth grabbing first."""

import re

_WRAPPER_HEAD = re.compile(r'^\s*[\[(]\d+\s*/\s*\d+[\])]\s*(-\s*)?(Description\s*-\s*)?', re.IGNORECASE)
_WRAPPER_SIZE = re.compile(r'\s*-\s*\d+([.,]\d+)?\s*[KMG]B\s*$', re.IGNORECASE)
_POST_FILE = re.compile(r'(\.part\d*)?(\.vol\d+\+\d+)?\.(par2|nfo|sfv|nzb|rar)$', re.IGNORECASE)


def unwrap_title(raw: str) -> str:
    """'(02/14) - Description - "Author - Title.par2" - 549,76 MB' -> 'Author - Title'."""
    head = _WRAPPER_HEAD.match(raw)
    if not head:
        return raw
    text = _WRAPPER_SIZE.sub("", raw[head.end():]).strip().strip('"').strip()
    return _POST_FILE.sub("", text).strip() or raw


_FOREIGN_WORDS = re.compile(
    r"ungek(ü|ue)rzt|gek(ü|ue)rzt|h(ö|oe)rbuch|h(ö|oe)rspiel|luisterboek|hoorspel|\bdeutsch\b|"
    r"audiolivro|audiolibro|[äöüß]|-DE-|\(NL ?\)|- Description -",
    re.IGNORECASE,
)
_LANGUAGES = re.compile(
    r"(?<![A-Za-z])(german|french|spanish|italian|dutch|portuguese|swedish|norwegian|danish|polish|"
    r"russian|finnish|hungarian|czech|ger|fre|spa|ita|por)(?![A-Za-z])",
    re.IGNORECASE,
)


def is_foreign(title: str) -> bool:
    """True when the release name says it is not English."""
    if _FOREIGN_WORDS.search(title):
        return True
    # Scene language tags are shouted (GERMAN, FiNNiSH, POR); a real title word is not.
    return any(sum(c.isupper() for c in m.group(1)) >= 2 for m in _LANGUAGES.finditer(title))


_EBOOK_RANK = {"epub": 0, "mobi": 2, "azw3": 2, "azw": 2, "pdf": 3, "cbz": 4, "cbr": 4, "djvu": 4}
_AUDIO_RANK = {"m4b": 0, "mp3": 1, "m4a": 1, "flac": 2}


def release_rank(release) -> tuple:
    """Sort key, best first: untroubled, English, family-friendly format,
    believable size, newest (newest posts are the least likely to be dead).
    """
    ranks = _AUDIO_RANK if release.media == "audiobook" else _EBOOK_RANK
    found = [w for w in re.findall(r"[a-z0-9]+", release.raw_title.lower()) if w in ranks]
    odd_size = release.media == "ebook" and (release.size_bytes or 0) > 100_000_000
    published = release.publish_date.timestamp() if release.publish_date else 0
    return (
        release.fail_reason is not None,
        is_foreign(release.raw_title),
        ranks[found[-1]] if found else 1,
        odd_size,
        -published,
    )
