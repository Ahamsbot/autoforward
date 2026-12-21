"""Matches every post sent to a converter bot with ITS reply.

Rules that make wrong pairing impossible in practice:
 1. One Lane per (user account, converter chat). A lane has exactly one request in flight, so several
    organisations that share one converter bot take turns and never see each other's replies.
 2. A reply counts only if its message id is higher than everything we sent for this request.
    Replies that Telegram marks as an answer to something else are ignored.
 3. After a timeout the lane stays quiet for COOLDOWN seconds, so a late answer to the failed request
    is not taken for the next one. The failed post itself is retried (an answer to it is harmless).
 4. Replies are collected until the bot has been quiet for `settle` seconds; an album reply is one unit;
    for media posts, "please wait" style text-only messages are ignored; edits replace the older text.
"""
import asyncio
import logging
import re
import time

from pyrogram.errors import FloodWait

from forwarding.adapter import _flood_safe, send_copies

log = logging.getLogger("gateway")
COOLDOWN = 15
FORWARD_GAP = 7   # seconds between two posts sent to the converter bot (video, photo, album: all the same)
INTERIM = re.compile(r"(?i)\b(wait|processing|converting|working|loading|generating|please)\b|⏳|🔄")


class ConverterError(Exception):
    pass


class NoReply(ConverterError):
    pass


def has_media(m) -> bool:
    return bool(m.photo or m.video or m.animation or m.document)


def interim(m) -> bool:
    text = (m.text or "").strip()
    return not has_media(m) and len(text) <= 80 and bool(INTERIM.search(text))


class Waiter:
    def __init__(self, expect_media: bool):
        self.expect_media, self.count = expect_media, 1
        self.msgs, self.sent, self.floor = {}, set(), None
        self.event, self.last = asyncio.Event(), time.monotonic()

    def offer(self, m) -> None:  # a new message or an edit: the newest version wins
        self.msgs[m.id] = m
        self.last = time.monotonic()
        self.event.set()

    def arm(self, sent_ids: list) -> None:
        self.sent, self.floor, self.count = set(sent_ids), max(sent_ids), len(sent_ids)
        self.last = time.monotonic()  # the wait starts AFTER the (slow) video upload, not before it

    def accepted(self) -> list:
        if self.floor is None:
            return []
        out = []
        for m in sorted(self.msgs.values(), key=lambda x: x.id):
            if m.id <= self.floor:
                continue
            to = getattr(m, "reply_to_message_id", None)
            if to and to not in self.sent and to not in {x.id for x in out}:
                continue  # an answer to some other message
            out.append(m)
        return out

    def pick(self, msgs: list, force: bool = False) -> list:
        groups = {}
        for m in msgs:
            if m.media_group_id:
                groups.setdefault(m.media_group_id, []).append(m)
        if groups:
            return sorted(groups[max(groups, key=lambda g: max(x.id for x in groups[g]))], key=lambda x: x.id)
        media = [m for m in msgs if has_media(m)]
        texts = [m for m in msgs if m.text and not has_media(m) and not interim(m)]
        first, second = (media, texts) if self.expect_media else (texts, media)
        if self.expect_media and not media and not force:
            return []  # video/GIF: a text-only message is never the answer, keep waiting for the media
        if self.expect_media:  # an album may be answered with separate messages: keep one per item sent
            return first[-self.count:] if first else second[-1:]
        return (first or second)[-1:]

    async def collect(self, timeout: float, settle: float) -> list:
        end = time.monotonic() + timeout
        while True:
            left = end - time.monotonic()
            final = self.pick(self.accepted(), force=left <= 0)
            if final and left <= 0 and self.expect_media and not any(has_media(m) for m in final):
                raise NoReply("Converter sent only text: " + (final[-1].text or "")[:80])
            quiet = time.monotonic() - self.last
            if final and (quiet >= settle or left <= 0):
                return final
            if left <= 0:
                raise NoReply(f"No reply within {int(timeout)} seconds")
            self.event.clear()
            wait = min(left, max(0.2, settle - quiet)) if final else left
            try:
                await asyncio.wait_for(self.event.wait(), wait)
            except asyncio.TimeoutError:
                pass


class Lane:
    def __init__(self, client, chat_id: int):
        self.client, self.chat_id = client, chat_id
        self.lock, self.waiter, self.quiet_until, self.last_sent = asyncio.Lock(), None, 0.0, 0.0

    def offer(self, m) -> None:
        if self.waiter:
            self.waiter.offer(m)

    async def request(self, send, expect_media: bool, timeout: float, settle: float) -> list:
        """send(chat_id) -> ids of the messages sent. Returns the converter's reply messages."""
        async with self.lock:
            pause = max(self.quiet_until, self.last_sent + FORWARD_GAP) - time.monotonic()
            if pause > 0:
                await asyncio.sleep(pause)
            self.waiter = waiter = Waiter(expect_media)
            try:
                self.last_sent = time.monotonic()
                waiter.arm(await send(self.chat_id))
                return await waiter.collect(timeout, settle)
            except BaseException:
                self.quiet_until = time.monotonic() + COOLDOWN
                raise
            finally:
                self.waiter = None


class Gateway:
    def __init__(self):
        self.sessions = None
        self.lanes, self.ids = {}, {}
        self.boot = time.monotonic()

    def bind(self, sessions) -> None:
        self.sessions = sessions

    async def dispatch(self, uid: int, m) -> None:
        lane = self.lanes.get((uid, m.chat.id))
        if lane and not getattr(m, "outgoing", False):
            lane.offer(m)

    async def resolve(self, uid: int, username: str):
        """(client, chat id of the converter bot) or an error."""
        client = await self.sessions.get(uid)
        key = (uid, username)
        if key not in self.ids:
            user = await client.get_users(username)
            if not user.is_bot:
                raise ConverterError(f"@{username} is not a bot")
            self.ids[key] = user.id
        return client, self.ids[key]

    async def lane(self, uid: int, username: str) -> Lane:
        client, chat_id = await self.resolve(uid, username)
        lane = self.lanes.get((uid, chat_id))
        if not lane or lane.client is not client:  # account was restarted
            lane = self.lanes[(uid, chat_id)] = Lane(client, chat_id)
            if time.monotonic() - self.boot < COOLDOWN:  # answers to pre-restart requests may still arrive
                lane.quiet_until = self.boot + COOLDOWN
        return lane

    async def forget(self, uid: int) -> None:
        for key in [k for k in self.lanes if k[0] == uid]:
            self.lanes.pop(key)
        for key in [k for k in self.ids if k[0] == uid]:
            self.ids.pop(key)

    async def ask(self, lane: Lane, posts: list, expect_media: bool, timeout: float, settle: float,
                  origin=None) -> list:
        """origin=(source chat id, [message ids]): the ORIGINAL post is forwarded to the converter bot, so it carries
        the "Forwarded from <source channel>" tag and a video / GIF travels whole (file + caption).
        If Telegram refuses the forward (protected channel) a plain copy is sent instead."""
        async def send(chat):
            if origin:
                try:
                    sent = await _flood_safe(lambda: lane.client.forward_messages(chat, origin[0], origin[1]))
                    return [m.id for m in (sent if isinstance(sent, list) else [sent])]
                except FloodWait:
                    raise
                except Exception as e:
                    log.warning("forward to converter failed (%s), sending a copy", type(e).__name__)
            return await send_copies(lane.client, chat, posts)

        return await lane.request(send, expect_media, timeout, settle)
