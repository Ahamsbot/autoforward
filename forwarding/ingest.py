"""Receives source posts, keeps order per source, groups albums, catches up after restart."""
import asyncio
import logging
import time
from collections import deque

from pyrogram import enums
from pyrogram.errors import FloodWait

from converter.sessions import NoSession
from forwarding.adapter import to_post
from media.errors import MediaError
from pipeline import process, screen, transform
from pipeline.process import ADV_FILTERS_AFTER_CONVERTER as AFTER

log = logging.getLogger("ingest")
ALBUM_WAIT = 1.2
FLOOD_TRIES = 3
SRC_TTL = 30   # seconds: the list of source chats is reloaded at least this often
CATCHUP_BATCH, CATCHUP_MAX = 100, 500


class Ingest:
    def __init__(self, bot, repo, flow, sessions):
        self.bot, self.repo, self.flow, self.sessions = bot, repo, flow, sessions
        self.watcher = None
        self.queues, self.workers, self.told = {}, {}, {}
        self.closing = False
        self._src, self._src_gen, self._src_at = None, -1, 0.0  # {(owner, chat)} of every source, in memory

    def install(self) -> None:
        self.sessions.on_post = self._on_post
        self.watcher = asyncio.create_task(self._watch())

    async def _watch(self) -> None:
        """Keep the account of every source owner online (also after login or restart)."""
        while not self.closing:
            try:
                for uid in await self.repo.db.sources.distinct("owner_id"):
                    try:
                        await self.sessions.get(uid)
                    except NoSession:
                        pass
            except Exception:
                log.exception("account watch failed")
            await asyncio.sleep(30)

    async def _is_source(self, uid, chat_id) -> bool:
        """Memory lookup: the account sees every chat it is in, so no DB query per message."""
        now = time.monotonic()
        if self._src is None or self._src_gen != self.repo.src_gen or now - self._src_at > SRC_TTL:
            gen = self.repo.src_gen
            rows = await self.repo.db.sources.find({}, {"owner_id": 1, "chat_id": 1}).to_list()
            self._src = {(r["owner_id"], r["chat_id"]) for r in rows}
            self._src_gen, self._src_at = gen, now
        return (uid, chat_id) in self._src

    async def _on_post(self, uid, m):
        try:
            if await self._is_source(uid, m.chat.id):
                self.push(uid, m)
        except Exception:
            log.exception("could not accept post")

    def push(self, uid, m) -> None:
        if self.closing or getattr(m, "empty", False) or getattr(m, "service", None):
            return
        chat, group = (uid, m.chat.id), m.media_group_id
        queue = self.queues.setdefault(chat, deque())
        unit = next((u for u in queue if group and u["group"] == group), None)
        if unit:
            if all(x.id != m.id for x in unit["msgs"]):
                unit["msgs"].append(m)
            unit["at"] = time.monotonic()
        else:
            queue.append({"group": group, "msgs": [m], "at": time.monotonic()})
        if chat not in self.workers:
            self.workers[chat] = asyncio.create_task(self._work(chat))

    async def _work(self, chat: int):
        queue = self.queues[chat]
        try:
            while queue:
                unit = queue[0]
                wait = unit["at"] + ALBUM_WAIT - time.monotonic()
                if unit["group"] and wait > 0 and not self.closing:
                    await asyncio.sleep(wait)
                    continue
                queue.popleft()
                await self._handle(chat, sorted(unit["msgs"], key=lambda m: m.id))
        finally:
            self.workers.pop(chat, None)

    async def _handle(self, key: tuple, msgs: list):
        uid, chat = key
        if self.repo.paused:  # restore in progress: not marked as seen, so catch-up fetches them afterwards
            return
        try:
            # organisations sharing a source run side by side: a slow or failing one does not hold the others
            await asyncio.gather(*(self._one_source(src, msgs) for src in await self.repo.sources_by_chat(chat)
                                   if src["owner_id"] == uid))
            await self.repo.db.sources.update_many({"chat_id": chat, "owner_id": uid},
                                                   {"$max": {"last_msg_id": msgs[-1].id}})
        except Exception:
            log.exception("processing failed for %s", chat)

    async def _one_source(self, src: dict, msgs: list):
        try:
            for attempt in range(FLOOD_TRIES):
                try:
                    return await self._to_engine(src, msgs)
                except FloodWait as e:
                    if attempt == FLOOD_TRIES - 1 or self.closing:
                        raise
                    await asyncio.sleep(e.value + 2)
        except Exception as e:
            log.exception("source %s -> engine failed", src["chat_id"])
            await self.repo.audit(src["owner_id"], "forward_error", str(e)[:200])
            await self._tell(src["owner_id"], msgs[0].id, e)

    async def _tell(self, owner: int, msg_id: int, error: Exception):
        """A lost post is never silent, but at most one message per owner every 5 minutes."""
        if time.monotonic() - self.told.get(owner, -1e9) < 300:
            return
        self.told[owner] = time.monotonic()
        reason = str(error)[:200] if isinstance(error, MediaError) else type(error).__name__
        try:
            await self.bot.send_message(owner, f"⚠️ Post {msg_id} skipped: {reason}",
                                        parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.warning("cannot notify owner")

    async def _to_engine(self, src: dict, msgs: list):
        org = await self.repo.org(src["org_id"])
        if not org or not org["enabled"] or not src.get("enabled", True):
            return
        direct = org.get("kind") == "smart"  # Smart: source -> destination, no engine channel, no converter
        engine = None if direct else await self.repo.engine_of(org["_id"], src.get("engine_chat_id"))  # engine THIS source feeds
        ids = [m.id for m in msgs]
        if (not direct and not engine) or await self.repo.already_queued(org["_id"], src["chat_id"], ids):
            return
        claimed = []

        async def claim(key):
            ok = await self.repo.claim_hash(org["_id"], key)
            if ok:
                claimed.append(key)
            return ok

        try:
            posts, opts, lists = [to_post(m) for m in msgs], org.get("options"), await self.repo.lists(org["_id"])
            if direct:  # Smart: screen now (media type, blacklist, whitelist, duplicate), queue the SOURCE post
                result = await screen(posts, opts, lists, claim)
                if result.posts and not transform(result.posts, opts, lists).posts:
                    result.posts, result.reason = [], "empty after processing"
                if not result.posts:
                    log.info("skipped %s/%s: %s", src["chat_id"], ids, result.reason)
                    await self.repo.release_hashes(org["_id"], claimed)
                    return
                if not await self.repo.enqueue_direct(org, src["chat_id"], ids, [p.id for p in result.posts],
                                                      [p.kind for p in result.posts], claimed):
                    await self.repo.release_hashes(org["_id"], claimed)
                    return
                return True
            if (opts or {}).get("conv_key"):  # Advance: screen now, convert later, finish at the engine
                result = await screen(posts, opts, lists, claim, filters=not AFTER)  # media type, duplicate (+ lists if not AFTER)
                if not result.posts:
                    log.info("skipped %s/%s: %s", src["chat_id"], ids, result.reason)
                    await self.repo.release_hashes(org["_id"], claimed)
                    return
                if not await self.repo.add_job(org, src["chat_id"], ids, [p.id for p in result.posts],
                                               "new", claimed):
                    await self.repo.release_hashes(org["_id"], claimed)
                    return
                return True
            result = await process(posts, opts, lists, claim)  # Smart: no converter
            if not result.posts:
                log.info("skipped %s/%s: %s", src["chat_id"], ids, result.reason)
                await self.repo.release_hashes(org["_id"], claimed)
                return
            await self.flow.to_engine(org, engine, src["chat_id"], ids, result.posts, {m.id: m for m in msgs})
            return True
        except BaseException:  # also on shutdown cancellation
            await self.repo.release_hashes(org["_id"], claimed)  # allow a retry
            raise

    async def catch_up(self) -> None:
        """Fetch posts published while the bot was offline (enabled pipelines only)."""
        points = {}
        for src in await self.repo.db.sources.find({"last_msg_id": {"$gt": 0}}).to_list():
            org = await self.repo.org(src["org_id"])
            if org and org["enabled"]:
                key = (src["owner_id"], src["chat_id"])
                points[key] = min(points.get(key, src["last_msg_id"]), src["last_msg_id"])
        for (uid, chat), last in points.items():
            try:
                client = await self.sessions.get(uid)
                for start in range(last + 1, last + 1 + CATCHUP_MAX, CATCHUP_BATCH):
                    batch = await client.get_messages(chat, list(range(start, start + CATCHUP_BATCH)))
                    found = [m for m in batch if not getattr(m, "empty", False)]
                    for m in found:
                        self.push(uid, m)
                    if not found:
                        break
            except Exception as e:
                log.warning("catch-up failed for %s: %s", chat, e)

    async def stop(self) -> None:
        self.closing = True  # flush what is already queued, accept nothing new
        if self.watcher:
            self.watcher.cancel()
        if self.workers:
            _, late = await asyncio.wait(list(self.workers.values()), timeout=20)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)
