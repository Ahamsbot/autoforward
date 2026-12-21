"""Unicode 'fonts' for headings. Never apply them to IDs or anything users copy."""
import re
import string

_BOLD = str.maketrans(
    string.ascii_uppercase + string.ascii_lowercase + string.digits,
    "".join(chr(0x1D5D4 + i) for i in range(26)) + "".join(chr(0x1D5EE + i) for i in range(26))
    + "".join(chr(0x1D7EC + i) for i in range(10)))
_SMALL = str.maketrans(string.ascii_lowercase, "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀsᴛᴜᴠᴡxʏᴢ")


def bold(text: str) -> str:
    return text.translate(_BOLD)


def small(text: str) -> str:
    return text.lower().translate(_SMALL)


# ---- small-caps for ALL bot text (one place, applied in utils/ui.py) ----
_SC = dict(zip("abcdefghijklmnopqrstuvwxyz", "ᴀʙᴄᴅᴇꜰɢʜɪᴊᴋʟᴍɴᴏᴘǫʀꜱᴛᴜᴠᴡxʏᴢ"))
# never touched: html tags, <code>/<pre>/links, urls, entities, @usernames, /commands, {placeholders}
_KEEP = re.compile(
    r"(<code>.*?</code>|<pre>.*?</pre>|<a\s[^>]*>.*?</a>|<[^>]+>|https?://\S+|t\.me/\S+|&#?\w+;"
    r"|@\w+|(?<![\w/])/[A-Za-z_]\w*|\{[^{}]*\})", re.S)


def sc(text) -> str:
    """Small caps style. Safe to run twice (already styled letters are left as they are)."""
    out = []
    for part in _KEEP.split(str(text)):
        if not part:
            continue
        out.append(part if _KEEP.fullmatch(part) else "".join(_SC.get(ch.lower(), ch) for ch in part))
    return "".join(out)
