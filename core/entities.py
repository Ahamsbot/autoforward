"""core/entities.py  -  CORE FILE (do not edit for feature work).

Rich-text engine. Every edit (delete / replace / insert) keeps Telegram
MessageEntity offsets + lengths (UTF-16 code units) correct, so Bold, Italic,
Underline, Strike, Spoiler, Blockquote, Code/Pre, Text links, Mentions and
Custom emojis survive all transformations.
"""
import bisect
import copy
import re
from typing import Callable, Iterable, List, Optional, Tuple, Union

from pyrogram import enums, types

Edit = Tuple[int, int, str]  # (start_char, end_char, replacement) in *str* indices


# ------------------------------------------------------------------ helpers
def utf16_len(s: str) -> int:
    return len(s.encode("utf-16-le")) // 2


def _prefix(text: str) -> List[int]:
    """prefix[i] = UTF-16 offset of char index i (len = n + 1)."""
    out = [0] * (len(text) + 1)
    n = 0
    for i, ch in enumerate(text):
        out[i] = n
        n += 2 if ord(ch) > 0xFFFF else 1
    out[len(text)] = n
    return out


def _inverse(text: str) -> List[int]:
    """inverse[utf16_offset] = char index (len = total + 2)."""
    total = utf16_len(text)
    inv = [len(text)] * (total + 2)
    n = 0
    for i, ch in enumerate(text):
        inv[n] = i
        if ord(ch) > 0xFFFF:
            inv[n + 1] = i + 1
            n += 2
        else:
            n += 1
    inv[n] = len(text)
    return inv


def _clean(ents) -> list:
    return [copy.copy(e) for e in (ents or []) if getattr(e.type, "name", "UNKNOWN") != "UNKNOWN"]


class RichText:
    __slots__ = ("text", "entities")

    def __init__(self, text: str = "", entities: Optional[list] = None):
        self.text = text or ""
        self.entities = list(entities or [])

    @classmethod
    def from_message(cls, m) -> "RichText":
        if getattr(m, "text", None):
            return cls(str(m.text), _clean(m.entities))
        if getattr(m, "caption", None):
            return cls(str(m.caption), _clean(m.caption_entities))
        return cls()

    @classmethod
    def from_messages(cls, msgs) -> "RichText":
        for m in msgs:
            rt = cls.from_message(m)
            if rt.text:
                return rt
        return cls()

    def copy(self) -> "RichText":
        return RichText(self.text, [copy.copy(e) for e in self.entities])


def _span(inv: List[int], ent) -> Tuple[int, int]:
    total = len(inv) - 2
    a = inv[min(max(ent.offset, 0), total)]
    b = inv[min(max(ent.offset + ent.length, 0), total)]
    return a, b


def _map(edits: List[Edit], p: int, kind: str) -> int:
    """Map an old char position through sorted, non-overlapping edits."""
    delta = 0
    for s, e, r in edits:
        if s == e:  # pure insertion
            applies = p > s or (p == s and kind == "start")
        else:
            applies = p >= e
        if applies:
            delta += len(r) - (e - s)
            continue
        if s != e and s < p < e:  # position swallowed by the edit
            ns = s + delta
            return ns + len(r) if kind == "start" else ns
        break
    return p + delta


# -------------------------------------------------------------- core engine
def apply_edits(rt: RichText, edits: Iterable[Edit]) -> RichText:
    """Apply (start, end, replacement) edits; entities are remapped, never lost."""
    cleaned: List[Edit] = []
    last = -1
    for s, e, r in sorted(edits, key=lambda x: (x[0], x[1])):
        if s < last:  # overlapping edit -> skip
            continue
        cleaned.append((s, e, r))
        last = e
    if not cleaned:
        return rt
    parts, pos = [], 0
    for s, e, r in cleaned:
        parts.append(rt.text[pos:s])
        parts.append(r)
        pos = e
    parts.append(rt.text[pos:])
    new_text = "".join(parts)

    inv_old = _inverse(rt.text)
    pre_new = _prefix(new_text)
    out = []
    for ent in rt.entities:
        s, e = _span(inv_old, ent)
        ns, ne = _map(cleaned, s, "start"), _map(cleaned, e, "end")
        ns, ne = min(ns, len(new_text)), min(ne, len(new_text))
        if ne <= ns:
            continue
        ne2 = copy.copy(ent)
        ne2.offset = pre_new[ns]
        ne2.length = pre_new[ne] - pre_new[ns]
        if ne2.length > 0:
            out.append(ne2)
    return RichText(new_text, out)


def _spans_of_types(rt: RichText, names) -> List[Tuple[int, int]]:
    inv = _inverse(rt.text)
    return [_span(inv, e) for e in rt.entities if e.type.name in names]


def regex_edits(rt: RichText, pattern, repl: Union[str, Callable], skip=None) -> List[Edit]:
    out: List[Edit] = []
    for m in pattern.finditer(rt.text):
        if m.end() == m.start():
            continue
        if skip and any(m.start() < b and m.end() > a for a, b in skip):
            continue
        r = repl(m) if callable(repl) else repl
        if r is None:
            continue
        out.append((m.start(), m.end(), r))
    return out


def sub(rt: RichText, pattern, repl: Union[str, Callable], skip_types=None) -> RichText:
    skip = _spans_of_types(rt, skip_types) if skip_types else None
    return apply_edits(rt, regex_edits(rt, pattern, repl, skip))


def _merge(spans: List[Tuple[int, int]]) -> List[Tuple[int, int]]:
    out: List[Tuple[int, int]] = []
    for s, e in sorted(spans):
        if out and s <= out[-1][1]:
            out[-1] = (out[-1][0], max(e, out[-1][1]))
        else:
            out.append((s, e))
    return out


# ----------------------------------------------------------------- regexes
_URL_RE = re.compile(
    r"(?:https?://|ftp://|www\.|tg://|(?:t|telegram)\.me/|telegram\.dog/)"
    r"[^\s<>\"']*[^\s<>\"'.,;:!?)\]}]",
    re.I,
)
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}")
_TLDS = (
    "com|net|org|in|io|me|co|info|xyz|app|dev|ly|to|gg|link|site|online|store|shop|live|tv|club|"
    "top|vip|cc|us|uk|biz|one|page|click|ink|bio|fun|world|cloud|space|pro|asia|ru|de|fr|eu"
)
_DOMAIN_RE = re.compile(
    r"\b(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+(?:" + _TLDS + r")\b"
    r"(?:/[^\s<>\"']*[^\s<>\"'.,;:!?)\]}])?",
    re.I,
)
_USERNAME_RE = re.compile(r"(?<![\w@./])@[A-Za-z][A-Za-z0-9_]{3,31}(?![\w@])")
_TG_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t|telegram)\.(?:me|dog)/(?:s/)?(\+|joinchat/)?([A-Za-z0-9_\-]+)"
    r"(?:/\d+)*(?:\?[^\s]*)?",
    re.I,
)
_MONO_RE = re.compile(r"(?<![\w/=?&#.\-@:`])[A-Za-z0-9]{16,}(?![\w/=?&#\-@`])")


# --------------------------------------------------------------- operations
def tidy(rt: RichText) -> RichText:
    """Clean leftovers after deletions (double spaces, blank lines, edges)."""
    prot = ("CODE", "PRE")
    rt = sub(rt, re.compile(r"[ \t]{2,}"), " ", prot)
    rt = sub(rt, re.compile(r"[ \t]+(?=\n)"), "", prot)
    rt = sub(rt, re.compile(r"\n{3,}"), "\n\n", prot)
    rt = sub(rt, re.compile(r"\A\s+"), "")
    rt = sub(rt, re.compile(r"\s+\Z"), "")
    return rt


def remove_links(rt: RichText) -> RichText:
    """Delete URLs / t.me links / emails; keep @mentions and all formatting."""
    inv = _inverse(rt.text)
    spans = [_span(inv, e) for e in rt.entities if e.type.name in ("URL", "EMAIL")]
    for rx in (_EMAIL_RE, _URL_RE, _DOMAIN_RE):
        spans += [(m.start(), m.end()) for m in rx.finditer(rt.text)]
    rt = apply_edits(rt, [(s, e, "") for s, e in _merge(spans)])
    rt.entities = [e for e in rt.entities if e.type.name != "TEXT_LINK"]  # unlink anchors
    return rt


def remove_usernames(rt: RichText) -> RichText:
    return sub(rt, _USERNAME_RE, "")


def _core_link(link: str) -> str:
    link = re.sub(r"^(?:https?://)?(?:www\.)?", "", link.strip(), flags=re.I)
    return link.rstrip("/").lower()


def replace_links(rt: RichText, pairs: List[Tuple[str, str]]) -> RichText:
    """Replace exact links old -> new (text + hidden hyperlink URLs)."""
    for old, new in pairs:
        core = re.sub(r"^(?:https?://)?(?:www\.)?", "", old.strip(), flags=re.I).rstrip("/")
        if not core:
            continue
        pat = re.compile(r"(?:https?://)?(?:www\.)?" + re.escape(core) + r"/?(?![\w/\-])", re.I)
        rt = sub(rt, pat, new)
        full = new if re.match(r"^[a-z][a-z0-9+.\-]*://", new, re.I) else "https://" + new
        key = _core_link(old)
        for ent in rt.entities:
            if ent.type.name == "TEXT_LINK" and ent.url and _core_link(ent.url) == key:
                ent.url = full
    return rt


def parse_target(target: str) -> Tuple[str, Optional[str]]:
    """'@chan' | 't.me/chan' | 'https://t.me/+invite' -> (https link, username|None)."""
    t = target.strip()
    m = re.search(r"(?:t|telegram)\.(?:me|dog)/(\+?[A-Za-z0-9_\-]+)", t, re.I)
    ident = m.group(1) if m else t.lstrip("@")
    uname = None if ident.startswith("+") else ident
    return "https://t.me/" + ident, uname


def convert_channel(rt: RichText, target: str) -> RichText:
    """Convert other channels' t.me links and @usernames into the user's channel."""
    link, uname = parse_target(target)

    def link_repl(m):
        if uname and m.group(2).lower() == uname.lower():
            return None  # already ours
        return link

    def mention_repl(m):
        name = m.group(0)[1:]
        if not uname or name.lower() == uname.lower() or name.lower().endswith("bot"):
            return None
        return "@" + uname

    rt = sub(rt, _TG_LINK_RE, link_repl)
    rt = sub(rt, re.compile(_USERNAME_RE.pattern), mention_repl)
    for ent in rt.entities:
        if ent.type.name == "TEXT_LINK" and ent.url and _TG_LINK_RE.search(ent.url):
            mm = _TG_LINK_RE.search(ent.url)
            if not (uname and mm.group(2).lower() == uname.lower()):
                ent.url = link
    return rt


def add_entity(rt: RichText, start: int, end: int, name: str) -> RichText:
    pre = _prefix(rt.text)
    ent = types.MessageEntity(
        type=enums.MessageEntityType[name], offset=pre[start], length=pre[end] - pre[start]
    )
    rt.entities = sorted(rt.entities + [ent], key=lambda e: e.offset)
    return rt


def mono_tokens(rt: RichText) -> RichText:
    """Wrap long alphanumeric tokens / hashes / codes in monospace."""
    inv = _inverse(rt.text)
    taken = [_span(inv, e) for e in rt.entities]
    for m in _MONO_RE.finditer(rt.text):
        tok = m.group(0)
        if not (any(c.isdigit() for c in tok) or tok.isupper()):
            continue
        if any(m.start() < b and m.end() > a for a, b in taken):
            continue
        rt = add_entity(rt, m.start(), m.end(), "CODE")
    return rt


def has_mono(rt: RichText) -> bool:
    if any(e.type.name in ("CODE", "PRE") for e in rt.entities):
        return True
    return any(
        any(c.isdigit() for c in m.group(0)) or m.group(0).isupper()
        for m in _MONO_RE.finditer(rt.text)
    )


def prepend(rt: RichText, text: str, ents: list, sep: str = "\n\n") -> RichText:
    out = apply_edits(rt, [(0, 0, text + (sep if rt.text else ""))])
    out.entities = sorted(list(ents) + out.entities, key=lambda e: e.offset)
    return out


def append(rt: RichText, text: str, ents: list, sep: str = "\n\n") -> RichText:
    base = utf16_len(rt.text) + (utf16_len(sep) if rt.text else 0)
    out = apply_edits(rt, [(len(rt.text), len(rt.text), (sep if rt.text else "") + text)])
    shifted = []
    for e in ents:
        e2 = copy.copy(e)
        e2.offset += base
        shifted.append(e2)
    out.entities = sorted(out.entities + shifted, key=lambda e: e.offset)
    return out


def truncate(rt: RichText, limit_utf16: int) -> RichText:
    if utf16_len(rt.text) <= limit_utf16:
        return rt
    pre = _prefix(rt.text)
    idx = bisect.bisect_right(pre, limit_utf16) - 1
    return apply_edits(rt, [(idx, len(rt.text), "")])


def cut_prefix(rt: RichText, n_chars: int) -> RichText:
    """Remove the first n chars (e.g. '/header ') and strip whitespace."""
    rt = apply_edits(rt, [(0, n_chars, "")])
    rt = sub(rt, re.compile(r"\A\s+"), "")
    return sub(rt, re.compile(r"\s+\Z"), "")


# ------------------------------------------------------------ (de)serialize
def serialize(ents) -> list:
    out = []
    for e in ents or []:
        d = {"t": e.type.name, "o": e.offset, "l": e.length}
        if getattr(e, "url", None):
            d["u"] = e.url
        if getattr(e, "language", None):
            d["g"] = e.language
        if getattr(e, "custom_emoji_id", None):
            d["c"] = e.custom_emoji_id
        if getattr(e, "user", None):
            d["i"] = e.user.id
        out.append(d)
    return out


def deserialize(lst) -> list:
    out = []
    for d in lst or []:
        try:
            t = enums.MessageEntityType[d["t"]]
        except KeyError:
            continue
        kw = {}
        if "u" in d:
            kw["url"] = d["u"]
        if "g" in d:
            kw["language"] = d["g"]
        if "c" in d:
            kw["custom_emoji_id"] = d["c"]
        if "i" in d:
            kw["user"] = types.User(id=d["i"])
        out.append(types.MessageEntity(type=t, offset=d["o"], length=d["l"], **kw))
    return out
