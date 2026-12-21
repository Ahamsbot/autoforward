"""Order: media type -> blacklist -> whitelist -> duplicate  (screen, stage A)
-> text/emoji -> link replace -> top 4 lines -> header/footer  (transform, stage B).
Smart runs both at once; Advance runs stage A, the link converter, then stage B."""
import hashlib
from dataclasses import dataclass, field, replace

from pipeline import rules as R
from pipeline import text as T

MEDIA_TYPES = ("photo", "video", "animation", "document", "text")
TEXT_LIMIT, CAPTION_LIMIT = 4096, 1024
ADV_FILTERS_AFTER_CONVERTER = True   # Advance: blacklist / whitelist run on the converter reply (converter -> engine)
DEFAULTS = {
    "header_on": False, "footer_on": False, "replace_on": False, "replace_all_on": False,
    "whitelist_on": False, "blacklist_on": False, "dup_on": True, "text_on": True, "emoji_on": True,
    "top3_on": False, "header": None, "footer": None, "replace_all_link": "", "dest_tag": False, "dest_notify": "off",
    "media": {k: True for k in MEDIA_TYPES},
}


@dataclass
class Post:
    id: int
    kind: str                 # one of MEDIA_TYPES, or anything else (dropped)
    text: str = ""
    ents: list = field(default_factory=list)   # Python-index offsets
    file_id: str = ""
    unique_id: str = ""
    urls: list = field(default_factory=list)   # hidden links (buttons)
    mime: str = ""
    size: int = 0
    duration: int = 0
    file_name: str = ""
    width: int = 0
    height: int = 0
    path: str = ""            # set when the media was processed locally
    thumb: str = ""


@dataclass
class Outcome:
    posts: list
    reason: str = ""          # why everything was dropped
    keys: list = field(default_factory=list)   # duplicate keys claimed by this call


def options(stored: dict) -> dict:
    opts = {**DEFAULTS, **(stored or {})}
    opts["media"] = {**DEFAULTS["media"], **opts.get("media", {})}
    return opts


def all_urls(post: Post) -> list:
    hidden = [e["url"] for e in post.ents if e.get("url")]
    return [u for _, _, u in R.find_urls(post.text)] + hidden + post.urls


def dup_key(post: Post):
    if post.unique_id:
        return "m:" + post.unique_id
    norm = " ".join(post.text.casefold().split())
    return "t:" + hashlib.sha256(norm.encode()).hexdigest() if norm else None


def replace_links(text, ents, opts, pairs):
    """pairs: [(old, new)]. 'Replace all' wins over individual rules."""
    every = opts["replace_all_link"] if opts["replace_all_on"] else ""

    def target(url):
        return every or next((new for old, new in pairs if R.link_matches(url, old)), None)

    ents = [{**e, "url": target(e["url"]) or e["url"]}
            if e.get("url") and not e["url"].startswith("tg://user") else e for e in ents]
    edits = [(a, b, target(u)) for a, b, u in R.find_urls(text) if target(u)]
    return T.apply_edits(text, ents, edits)


def decorate(text, ents, opts, limit):
    """Header + body + footer. Body is shortened if the Telegram limit is exceeded."""
    head = opts["header"] if opts["header_on"] else None
    foot = opts["footer"] if opts["footer_on"] else None
    extra = sum(T.u16(x["text"]) + 2 for x in (head, foot) if x)
    if T.u16(text) + extra > limit:
        cut = max(0, min(len(text), limit - extra - 1))
        while cut and T.u16(text[:cut]) > limit - extra - 1:
            cut -= 1
        text, ents = T.apply_edits(text, ents, [(cut, len(text), "…")])
    out, out_ents = "", []
    for part, part_ents in ((head and head["text"], head and head["ents"]), (text, ents),
                            (foot and foot["text"], foot and foot["ents"])):
        if part:
            out += "\n\n" if out else ""
            out_ents += [{**e, "offset": e["offset"] + len(out)} for e in part_ents]
            out += part
    return out, out_ents


def _gate(posts: list, opts: dict) -> list:
    """Copies of the posts whose media type is allowed."""
    return [replace(p) for p in posts if opts["media"].get(p.kind, False)]


def _filtered(posts: list, opts: dict, lists: dict) -> str:
    """Reason why blacklist / whitelist drop these posts, else empty."""
    text = "\n".join(p.text for p in posts)
    urls = [u for p in posts for u in all_urls(p)]
    if opts["blacklist_on"] and R.matches(text, urls, lists.get("bl_word", []), lists.get("bl_link", [])):
        return "blacklist"
    words, links = lists.get("wl_word", []), lists.get("wl_link", [])
    if opts["whitelist_on"] and (words or links) and not R.matches(text, urls, words, links):
        return "whitelist"
    return ""


async def screen(posts: list, stored: dict, lists: dict, claim, filters: bool = True) -> Outcome:
    """Stage A: media type -> blacklist -> whitelist -> duplicate. Posts are not edited.

    posts: one message, or all parts of an album. claim(key) -> False if already seen.
    lists: bl_word, bl_link, wl_word, wl_link: [str]; replace: [(old, new)]
    """
    opts = options(stored)
    posts = _gate(posts, opts)
    if not posts:
        return Outcome([], "media type")

    reason = _filtered(posts, opts, lists) if filters else ""
    if reason:
        return Outcome([], reason)

    keys = []
    if opts["dup_on"]:
        fresh = []
        for p in posts:
            key = dup_key(p)
            if key is None or await claim(key):
                fresh.append(p)
                keys += [key] if key else []
        posts = fresh
        if not posts:
            return Outcome([], "duplicate")
    return Outcome(posts, "", keys)


def _whitelist_line(lists: dict):
    """Lines that match the whitelist (word or link) always pass 'Top Lines', so the converter link survives."""
    words, links = lists.get("wl_word", []), lists.get("wl_link", [])
    if not (words or links):
        return None
    return lambda line, hidden: R.matches(line, [u for _, _, u in R.find_urls(line)] + hidden, words, links)


def transform(posts: list, stored: dict, lists: dict, filters: bool = False) -> Outcome:
    """Stage B: text/emoji -> link replace -> top 4 lines -> header/footer (engine stage)."""
    opts = options(stored)
    posts = _gate(posts, opts)
    if not posts:
        return Outcome([], "media type")
    reason = _filtered(posts, opts, lists) if filters else ""  # Advance: rules checked on the converted post
    if reason:
        return Outcome([], reason)
    for p in posts:
        if not opts["text_on"] and not opts["top3_on"]:
            p.text, p.ents = "", []
        if not opts["emoji_on"]:
            p.text, p.ents = T.strip_emoji(p.text, p.ents)
        if opts["replace_on"]:
            p.text, p.ents = replace_links(p.text, p.ents, opts, lists.get("replace", []))
        if opts["top3_on"]:
            p.text, p.ents = T.keep_top_lines(p.text, p.ents, protect=_whitelist_line(lists))

    # header/footer go on one caption per album
    main = next((p for p in posts if p.text), posts[0])
    main.text, main.ents = decorate(main.text, main.ents, opts,
                                    TEXT_LIMIT if main.kind == "text" else CAPTION_LIMIT)
    posts = [p for p in posts if p.kind != "text" or p.text]
    return Outcome(posts, "" if posts else "empty after processing")


async def process(posts: list, stored: dict, lists: dict, claim) -> Outcome:
    """Smart Forwarding: stage A and stage B in one go (no converter between them)."""
    first = await screen(posts, stored, lists, claim)
    if not first.posts:
        return first
    done = transform(first.posts, stored, lists)
    done.keys = first.keys
    return done
