"""Pyrogram Message <-> pipeline.Post, and sending copies (never forwards)."""
import asyncio
import random

from pyrogram import enums
from pyrogram.errors import FloodWait
from pyrogram.types import InputMediaDocument, InputMediaPhoto, InputMediaVideo, MessageEntity

from pipeline import Post
from pipeline.text import from_u16, to_u16

_INPUT = {"photo": InputMediaPhoto, "video": InputMediaVideo, "animation": InputMediaVideo, "document": InputMediaDocument}


def entities_to_dicts(text: str, entities) -> list:
    raw = [{"type": e.type.name, "offset": e.offset, "length": e.length,
            "url": getattr(e, "url", None), "src": e} for e in entities or []]
    return from_u16(text, raw)


def to_post(m) -> Post:
    text = str(m.text or m.caption or "")
    ents = entities_to_dicts(text, m.entities or m.caption_entities)
    kind, media = "other", None
    for name in ("photo", "animation", "video", "document"):  # GIFs before document
        if getattr(m, name, None):
            kind, media = name, getattr(m, name)
            break
    if m.text:
        kind = "text"
    markup = getattr(m, "reply_markup", None)
    urls = [b.url for row in getattr(markup, "inline_keyboard", None) or [] for b in row if b.url]
    return Post(m.id, kind, text, ents, getattr(media, "file_id", ""),
                getattr(media, "file_unique_id", ""), urls,
                mime=getattr(media, "mime_type", None) or "", size=getattr(media, "file_size", None) or 0,
                duration=getattr(media, "duration", None) or 0, file_name=getattr(media, "file_name", None) or "")


def build_entities(text: str, ents: list) -> list:
    out = []
    for e in to_u16(text, ents):
        src = e.get("src")
        kwargs = {"type": enums.MessageEntityType[e["type"]], "offset": e["offset"], "length": e["length"]}
        for name in ("url", "language", "user", "custom_emoji_id"):
            value = e.get(name) or getattr(src, name, None)
            if value:
                kwargs[name] = value
        out.append(MessageEntity(**kwargs))
    return out


MAX_INLINE_WAIT = 90  # longer waits go to the caller, which reschedules instead of blocking


async def top_id(client, chat_id: int) -> int:
    """Id of the newest post of a chat (0 when it cannot be read). Old-post runs use it to know where 'latest' is."""
    try:
        async for m in client.get_chat_history(chat_id, limit=1):
            return m.id
    except FloodWait:
        raise
    except Exception:
        pass
    return 0


async def _flood_safe(call):
    for _ in range(3):
        try:
            return await call()
        except FloodWait as e:
            if e.value > MAX_INLINE_WAIT:
                raise
            await asyncio.sleep(e.value + random.randint(2, 8))
    return await call()


async def send_copies(client, chat_id: int, posts: list, silent: bool = False) -> list:
    """Returns the new message ids. silent=True: no notification sound/push for these posts."""
    off = enums.ParseMode.DISABLED  # entities carry the formatting
    quiet = {"disable_notification": True} if silent else {}

    def caption(p):
        return {"caption": p.text, "caption_entities": build_entities(p.text, p.ents), "parse_mode": off}

    def extra(p):  # only for locally processed video
        if not p.path or p.kind not in ("video", "animation"):
            return {}
        return {"thumb": p.thumb, "width": p.width, "height": p.height, "duration": p.duration}

    if len(posts) > 1:
        media = [_INPUT[p.kind](p.path or p.file_id, **caption(p), **extra(p)) for p in posts]
        sent = await _flood_safe(lambda: client.send_media_group(chat_id, media, **quiet))
        return [m.id for m in sent]
    p = posts[0]
    if p.kind == "text":
        sent = await _flood_safe(lambda: client.send_message(
            chat_id, p.text, entities=build_entities(p.text, p.ents), parse_mode=off, **quiet))
    elif p.path:
        send = getattr(client, f"send_{p.kind}")
        sent = await _flood_safe(lambda: send(chat_id, p.path, **caption(p), **extra(p), **quiet))
    else:
        sent = await _flood_safe(lambda: client.send_cached_media(chat_id, p.file_id, **caption(p), **quiet))
    return [sent.id]
