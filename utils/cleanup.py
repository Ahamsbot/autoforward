"""Auto cleanup of the chat.

Only bot messages with inline buttons (panels) are remembered. A panel is erased when
  * a NEW panel is opened by a command / menu tap / typed input: older panels go, the new one stays, or
  * it is left unused for AUTO_CLEANUP_MINUTES (default 30) and the user is not in the middle of
    typing an answer for the bot.
Never erased: anything the user sends (/start, menu taps, inputs), the welcome / menu-keyboard
messages, plain texts, alerts, results and admin approval requests.
Telegram only lets a bot delete messages younger than 48 hours, so older ones are skipped.
.env:  AUTO_CLEANUP=0 turns it off,  AUTO_CLEANUP_MINUTES=30 sets the idle time.
"""
import asyncio
import logging
import os
import time
from datetime import timedelta

from utils.timefmt import now_utc

log = logging.getLogger("cleanup")
RECENT = 20  # seconds: a panel written this recently is not written again (the idle timer is minutes long)
instance = None  # the running Cleaner (set by main.run); None = cleanup is off


class Cleaner:
    def __init__(self, bot, db):
        self.bot, self.db = bot, db
        self.enabled = os.getenv("AUTO_CLEANUP", "1").strip().lower() not in ("0", "off", "false", "no")
        try:
            minutes = int(os.getenv("AUTO_CLEANUP_MINUTES") or 30)
        except ValueError:
            minutes = 30
        self.idle = timedelta(minutes=max(1, minutes))
        self._task = None
        self._recent = {}  # "chat:msg" -> monotonic time of the last write

    def _fresh(self, key: str) -> bool:
        """True if this panel was written a moment ago (skip the DB write); otherwise remember it now."""
        now = time.monotonic()
        if now - self._recent.get(key, -RECENT) < RECENT:
            return True
        if len(self._recent) > 5000:
            self._recent = {k: t for k, t in self._recent.items() if now - t < RECENT}
        self._recent[key] = now
        return False

    async def start(self) -> None:
        if self.enabled:
            # rows saved by older versions also point at welcome / user messages: forget them
            await self.db.ui_msgs.delete_many({"v": {"$ne": 2}})
            self._task = asyncio.create_task(self._loop())
            log.info("Auto cleanup ON (idle %s min)", int(self.idle.total_seconds() // 60))

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass

    async def track(self, message) -> None:
        """Remember a panel (or refresh its timer)."""
        if not self.enabled or message is None:
            return
        try:
            chat, mid = message.chat.id, message.id
            if self._fresh(f"{chat}:{mid}"):
                return
            await self.db.ui_msgs.update_one({"_id": f"{chat}:{mid}"},
                                             {"$set": {"chat_id": chat, "msg_id": mid, "at": now_utc(), "v": 2}}, upsert=True)
        except Exception:
            log.debug("track failed", exc_info=True)

    async def touch(self, message) -> None:
        """The panel is still in use: restart its timer (only if it is already remembered)."""
        if not self.enabled or message is None:
            return
        try:
            if self._fresh(f"{message.chat.id}:{message.id}"):
                return
            await self.db.ui_msgs.update_one({"_id": f"{message.chat.id}:{message.id}"}, {"$set": {"at": now_utc()}})
        except Exception:
            log.debug("touch failed", exc_info=True)

    async def purge(self, chat_id: int, keep_id: int = 0) -> None:
        """A new panel was opened: erase the older ones (never the new one, never the user's messages)."""
        if not self.enabled:
            return
        try:
            rows = await self.db.ui_msgs.find({"chat_id": chat_id}).to_list()
            await self._erase(chat_id, [r["msg_id"] for r in rows if not keep_id or r["msg_id"] < keep_id])
        except Exception:
            log.debug("purge failed", exc_info=True)

    async def _erase(self, chat_id: int, ids: list) -> None:
        for i in range(0, len(ids), 100):
            chunk = ids[i:i + 100]
            try:
                await self.bot.delete_messages(chat_id, chunk)
            except Exception:
                log.debug("delete failed in %s", chat_id, exc_info=True)  # already gone / older than 48h
            await self.db.ui_msgs.delete_many({"chat_id": chat_id, "msg_id": {"$in": chunk}})

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(60)
                now = now_utc()
                rows = await self.db.ui_msgs.find({"at": {"$lt": now - self.idle}}).limit(500).to_list()
                by_chat = {}
                for r in rows:
                    by_chat.setdefault(r["chat_id"], []).append(r["msg_id"])
                for chat, ids in by_chat.items():
                    state = await self.db.states.find_one({"_id": chat})  # user is busy answering the bot
                    if state and state.get("expires_at") and state["expires_at"] > now:
                        continue
                    await self._erase(chat, ids)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("cleanup loop failed")


_tasks = set()


def spawn(coro) -> None:
    """Run bookkeeping in the background so the reply is not delayed."""
    task = asyncio.create_task(coro)
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def track(message) -> None:
    if instance:
        spawn(instance.track(message))


async def touch(message) -> None:
    if instance:
        spawn(instance.touch(message))


async def purge(chat_id: int, keep_id: int = 0) -> None:
    if instance:
        await instance.purge(chat_id, keep_id)
