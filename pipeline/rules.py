"""Link and keyword matching."""
import re

URL = re.compile(
    r"(?i)(?<![@\w.])(?:https?://[^\s<>]+|www\.[^\s<>]+|(?:t\.me|telegram\.me|telegram\.dog)/[^\s<>]+"
    r"|(?:[a-z0-9-]+\.)+(?:com|in|net|org|io|me|co|ly|link|xyz|app|info|site|online|shop|live|cc)"
    r"(?![\w.-])(?:/[^\s<>]*)?)")
_TRAIL = ".,;:!?)]}'\"»”’*_"


def find_urls(text: str) -> list:
    """[(start, end, url)] for visible links, without trailing punctuation."""
    out = []
    for m in URL.finditer(text):
        url = m.group().rstrip(_TRAIL)
        out.append((m.start(), m.start() + len(url), url))
    return out


def norm(url: str) -> str:
    return re.sub(r"^(?:https?://)?(?:www\.)?", "", url.strip().lower()).rstrip("/")


def link_matches(url: str, rule: str) -> bool:
    """'example.com' covers subdomains and paths; 't.me/abc' covers that path only."""
    url, rule = norm(url), norm(rule)
    host = re.split(r"[/?#]", url)[0]
    if not re.search(r"[/?#]", rule):
        return host == rule or host.endswith("." + rule)
    return url == rule or url.startswith((rule + "/", rule + "?", rule + "#"))


def matches(text: str, urls: list, words: list, links: list) -> bool:
    folded = text.casefold()
    return any(w.casefold() in folded for w in words) or any(link_matches(u, r) for u in urls for r in links)
