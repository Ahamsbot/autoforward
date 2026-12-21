"""Edit text without breaking Telegram formatting.

Entities are dicts {type, offset, length, url?, src?}; offsets here are Python
indexes. Telegram uses UTF-16 units, so convert at the edges.
"""
import re


def u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def from_u16(text: str, ents: list) -> list:
    table, pos = {}, 0
    for i, ch in enumerate(text):
        table[pos] = i
        pos += 2 if ord(ch) > 0xFFFF else 1
    table[pos] = len(text)
    out = []
    for e in ents:
        a, b = table.get(e["offset"]), table.get(e["offset"] + e["length"])
        if a is not None and b is not None:
            out.append({**e, "offset": a, "length": b - a})
    return out


def to_u16(text: str, ents: list) -> list:
    return [{**e, "offset": u16(text[:e["offset"]]),
             "length": u16(text[e["offset"]:e["offset"] + e["length"]])} for e in ents]


def apply_edits(text: str, ents: list, edits: list):
    """edits: [(start, end, replacement)], non-overlapping. Returns (text, entities)."""
    edits = sorted(edits)

    def move(p: int, is_end: bool) -> int:
        delta = 0
        for s, e, new in edits:
            if p >= e and not (p == s == e):
                delta += len(new) - (e - s)
            elif p > s:
                return s + delta + (len(new) if is_end else 0)
            else:
                break
        return p + delta

    moved = []
    for ent in ents:
        a = move(ent["offset"], False)
        b = move(ent["offset"] + ent["length"], True)
        if b > a:
            moved.append({**ent, "offset": a, "length": b - a})
    for s, e, new in reversed(edits):
        text = text[:s] + new + text[e:]
    return text, moved


def strip_edges(text: str, ents: list):
    lead = len(text) - len(text.lstrip())
    tail = len(text.rstrip())
    edits = []
    if lead:
        edits.append((0, lead, ""))
    if lead < tail < len(text):
        edits.append((tail, len(text), ""))
    return apply_edits(text, ents, edits)


_BASE = "[\U0001F000-\U0001FAFF\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF]"
_MOD = "[\uFE0F\U0001F3FB-\U0001F3FF\U000E0020-\U000E007F]"
EMOJI = re.compile(f"(?:[0-9#*]\uFE0F?\u20E3|{_BASE}{_MOD}*(?:\u200D{_BASE}{_MOD}*)*)")


def strip_emoji(text: str, ents: list):
    edits = [(m.start(), m.end(), "") for m in EMOJI.finditer(text)]
    text, ents = apply_edits(text, [e for e in ents if e["type"] != "CUSTOM_EMOJI"], edits)
    spaces = [(m.start(), m.end(), "") for m in re.finditer(r"(?m)(?<= ) +|^ +| +$", text)]
    return strip_edges(*apply_edits(text, ents, spaces))


TOP_LINES = 4   # how many ordinary (non-whitelist) lines "Top Lines" keeps


def keep_top_lines(text: str, ents: list, count: int = TOP_LINES, protect=None):
    """Keep the first `count` non-empty lines. A line for which protect(line_text, line_urls) is True
    (a whitelist word / link, e.g. the converter link) is ALWAYS kept and does not use up the count.
    Entities that carry a hidden URL are checked against the line they sit on."""
    lines, pos = [], 0
    for raw in text.split("\n"):
        lines.append((pos, pos + len(raw), raw))
        pos += len(raw) + 1
    seen, drop = 0, []
    for start, end, raw in lines:
        if not raw.strip():
            continue
        if protect:
            hidden = [e["url"] for e in ents if e.get("url") and e["offset"] < end and e["offset"] + e["length"] > start]
            if protect(raw, hidden):
                continue
        seen += 1
        if seen > count:
            drop.append((start, end, ""))
    if not drop:
        return text, ents
    text, ents = apply_edits(text, ents, drop)
    squeeze = [(m.start(), m.end(), "\n\n") for m in re.finditer(r"\n[ \t]*\n(?:[ \t]*\n)+", text)]
    if squeeze:
        text, ents = apply_edits(text, ents, squeeze)
    return strip_edges(text, ents)
