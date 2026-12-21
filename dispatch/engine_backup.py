"""Module 4E: every engine channel has its OWN Engine Backup channel. A post is copied from the engine to its
backup channel only AFTER 600 seconds (EB_DELAY), as a plain copy: never a forward, so no forward tag.
Old-post engine backups (runs) still wait until no other forwarding job is active."""
import asyncio
import logging
import random
import time

from pyrogram import enums
from pyrogram.errors import FloodWait

from db.engine_backup_repo import EB_DELAY   # 600 s: a post must sit this long in the engine first
from forwarding.adapter import send_copies, to_post
from pipeline.process import dup_key
from utils.timefmt import now_utc

log = logging.getLogger("engine_backup")
TICK = 5
BACKOFF = (60, 300, 900, 3600)
LOOKAHEAD = 10
EMPTY_LIMIT = 10
EB_NEEDS_IDLE = False               # True = live copies also wait until no other forwarding job is running


class EngineBackupService:
    def __init__(self, bot, repo, limiter, sessions):
        self.sessions = sessions
        self.bot, self.repo, self.limiter = bot, repo, limiter
        self.parts = {}
        self.busy = False
        self.told = {}
        self._stop = asyncio.Event()
        self._task = None

    def attach(self, **parts) -> None:
        self.parts = parts

    async def start(self) -> None:
        await self.repo.reset_sending_backups()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=20)
            except asyncio.TimeoutError:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)

    def is_idle(self) -> bool:
        """True only when no other forwarding job is active anywhere."""
        if self.repo.paused or self._stop.is_set():
            return False
        p = self.parts
        if not p:
            return False
        if any((p["dispatcher"].active, p["converter"].lanes, p["ingest"].workers,
                p["backfill"].busy, p["scheduler"].busy)):
            return False
        bk = p.get("backup_svc")
        if bk and bk.lock.locked():
            return False
        return True

    async def _db_batches_active(self) -> bool:
        orgs = await self.repo.db.organisations.find(
            {"$or": [{"enabled": True}, {"dest_on": True}]}, {"_id": 1}).to_list()
        if not orgs:
            return False
        ids = [o["_id"] for o in orgs]
        return bool(await self.repo.db.batches.count_documents(
            {"org_id": {"$in": ids}, "status": {"$in": ["running", "pending"]}, "retry_at": {"$lte": now_utc()}}))

    async def _can_run(self) -> bool:
        return self.is_idle() and not await self._db_batches_active()

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self.repo.paused and (not EB_NEEDS_IDLE or await self._can_run()):
                    self.busy = True
                    try:
                        did = await self._step_queue()
                        if not did and await self._can_run():  # old-post runs: only when nothing else is forwarding
                            await self._step_backfills()
                    finally:
                        self.busy = False
            except Exception:
                self.busy = False
                log.exception("engine backup tick failed")
            try:
                await asyncio.wait_for(self._stop.wait(), TICK)
            except asyncio.TimeoutError:
                pass

    async def _tell(self, owner: int, org_name: str, text: str) -> None:
        if time.monotonic() - self.told.get(owner, -1e9) < 300:
            return
        self.told[owner] = time.monotonic()
        try:
            await self.bot.send_message(owner, f"⚠️ {org_name} Engine Backup: {text}",
                                        parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.warning("cannot notify owner")

    async def _step_queue(self) -> bool:
        item = await self.repo.claim_backup_item()
        if not item:
            return False
        p = item["payload"]
        org = await self.repo.org(item["org_id"])
        engine = await self.repo.engine_by_chat(item["org_id"], p["engine_chat_id"]) if org else None
        eb_chat = (engine or {}).get("eb_chat_id")
        if not org or not (org["enabled"] or org.get("dest_on")) or not engine or not engine.get("eb_on") or not eb_chat \
                or eb_chat != p.get("backup_chat_id"):
            await self.repo.retry_backup_item(item["_id"], item["attempts"], 30)
            return False
        try:
            await self.limiter.wait()
            if EB_NEEDS_IDLE and not await self._can_run():  # another job started while waiting
                await self.repo.retry_backup_item(item["_id"], item["attempts"], 5)
                return False
            client = await self.sessions.get(org["owner_id"])
            msgs = await client.get_messages(p["engine_chat_id"], list(p["engine_msg_ids"]))
            present = [m for m in msgs if not getattr(m, "empty", False)]
            posts = [to_post(m) for m in present]
            if not posts:
                await self.repo.release_eb_hashes(org["_id"], eb_chat, p.get("keys", []))
                await self.repo.finish_backup_item(item["_id"], "skipped", "deleted from engine")
                return True
            dates = [m.date.timestamp() for m in present if m.date]
            young = EB_DELAY - (time.time() - max(dates)) if dates else 0
            if young > 0:  # not 600 seconds in the engine yet: come back exactly when it is
                await self.repo.retry_backup_item(item["_id"], item["attempts"], young + 1)
                return False
            await send_copies(client, eb_chat, posts)  # a copy, never a forward: no "forwarded from" tag
            await self.repo.finish_backup_item(item["_id"], "done")
            return True
        except FloodWait as e:
            await self.repo.retry_backup_item(item["_id"], item["attempts"], e.value + random.randint(5, 15), "flood wait")
        except Exception as e:
            log.exception("engine backup send failed")
            attempts = item["attempts"] + 1
            if attempts <= len(BACKOFF):
                await self.repo.retry_backup_item(
                    item["_id"], attempts, BACKOFF[attempts - 1] + random.randint(0, 20),
                    f"{type(e).__name__}: {str(e)[:120]}")
            else:
                await self.repo.release_eb_hashes(org["_id"], eb_chat, p.get("keys", []))
                await self.repo.finish_backup_item(item["_id"], "failed", f"{type(e).__name__}: {str(e)[:120]}")
                await self._tell(org["owner_id"], org["name"],
                                 f"post {p['engine_msg_ids'][0]} failed after {attempts} tries ({type(e).__name__}).")
        return True

    async def _fetch(self, client, chat: int, first: int, last: int) -> list:
        msgs = await client.get_messages(chat, list(range(first, last + 1)))
        return [m for m in msgs if not getattr(m, "empty", False) and not getattr(m, "service", None)]

    @staticmethod
    def _units(msgs: list) -> list:
        units = []
        for m in sorted(msgs, key=lambda x: x.id):
            if units and m.media_group_id and units[-1][-1].media_group_id == m.media_group_id:
                units[-1].append(m)
            else:
                units.append([m])
        return units

    async def _step_backfills(self) -> None:
        for bf in await self.repo.running_eb_runs():
            if not await self._can_run():
                return
            org = await self.repo.org(bf["org_id"])
            if not org:
                await self.repo.cancel_eb_run(bf)
                continue
            engine = await self.repo.engine_by_chat(org["_id"], bf["source_chat_id"])
            if not engine:  # this engine was removed
                await self.repo.cancel_eb_run(bf)
                continue
            eb_chat = engine.get("eb_chat_id")
            if not (org["enabled"] or org.get("dest_on")) or not engine.get("eb_on") or not eb_chat:
                continue
            if await self.repo.open_eb_jobs(bf["_id"]):
                continue
            chat = engine["chat_id"]
            end = bf["end_id"]
            first = bf["cursor"] + 1
            if end and first > end:
                await self.repo.set_backfill(bf["_id"], status="done")
                continue
            last = first + bf["size"] - 1
            if end:
                last = min(last, end)
            try:
                client = await self.sessions.get(org["owner_id"])
                msgs = await self._fetch(client, chat, first, last)
                for _ in range(LOOKAHEAD):
                    if not msgs or not msgs[-1].media_group_id or msgs[-1].id < last:
                        break
                    more = await self._fetch(client, chat, last + 1, last + 1)
                    if not more or more[0].media_group_id != msgs[-1].media_group_id:
                        break
                    msgs, last = msgs + more, last + 1
            except FloodWait as e:
                await asyncio.sleep(min(e.value + 2, 120))
                return
            counts = {"scanned": 0, "queued": 0, "filtered": 0, "duplicate": 0}
            for unit in self._units(msgs):
                if not await self.repo.backfill(bf["_id"]):
                    return
                res = await self._queue_unit(org, bf, chat, eb_chat, unit)
                counts[res] += 1
                counts["scanned"] += 1
            streak = 0 if msgs else bf["empty_streak"] + 1
            done = (end and last >= end) or (not end and streak >= EMPTY_LIMIT)
            await self.repo.bump_backfill(bf["_id"], counts, cursor=last, empty_streak=streak,
                                          **({"status": "done"} if done else {}))

    async def _queue_unit(self, org: dict, bf: dict, engine_chat_id: int, eb_chat: int, unit: list) -> str:
        ids = [m.id for m in unit]
        if await self.repo.eb_queue_exists(org["_id"], engine_chat_id, eb_chat, ids):
            return "duplicate"
        posts = [to_post(m) for m in unit]
        claimed = []
        queued = False
        try:
            fresh_posts = []
            for m, p in zip(unit, posts):
                ek = f"em:{engine_chat_id}:{m.id}"
                if not await self.repo.claim_eb_hash(org["_id"], eb_chat, ek):
                    continue
                claimed.append(ek)
                dk = dup_key(p)
                if dk:
                    if not await self.repo.claim_eb_hash(org["_id"], eb_chat, dk):
                        continue
                    claimed.append(dk)
                fresh_posts.append(m.id)
            if not fresh_posts:
                return "duplicate"
            queued = await self.repo.enqueue_engine_backup(org, engine_chat_id, fresh_posts, eb_chat, claimed, bf["_id"])
            return "queued" if queued else "duplicate"
        finally:
            if not queued:
                await self.repo.release_eb_hashes(org["_id"], eb_chat, claimed)
