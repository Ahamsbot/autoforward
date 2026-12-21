"""Daily old-post schedule, one per source, with ONE OR MORE daily times (each time has its own post count,
1..MAX_PER_TIME). Times of one account stay at least GAP minutes apart. Settings live in the source document
(field "old"), so removing a source or an organisation also removes its schedule.

old.slots = [{"id", "minute" (IST minute of day), "count"}]; old.next_at / old.next_minute = the time due next.
Old documents (single "minute" + "per_day") are read as one slot."""
import asyncio
import logging
import random
from datetime import timedelta

from pyrogram.errors import FloodWait

from forwarding.adapter import top_id
from utils.timefmt import next_occurrence, now_utc

log = logging.getLogger("oldsched")
TICK = 20
GAP = 30                  # minutes between two schedule times of the same account
MAX_PER_TIME = 50         # posts forwarded in ONE scheduled run
POST_DELAY = (20, 40)     # seconds between two posts
CHUNK = 30
MAX_CHUNKS = 20           # deleted-post gaps: stop for now after this many requests
MAX_TRIES = 3             # a post that keeps failing is skipped


def slots_of(old: dict) -> list:
    """[{"id", "minute", "count"}] sorted by time; reads the old single-time format too."""
    rows = old.get("slots")
    if not rows:
        rows = [{"id": "s0", "minute": old["minute"], "count": old.get("per_day", 1)}] if "minute" in old else []
    return sorted(rows, key=lambda x: x["minute"])


def next_slot(slots: list, after):
    """(next_at, minute) of the earliest upcoming time, or (None, None)."""
    best = None
    for sl in slots:
        at = next_occurrence([sl["minute"]], after)
        if at and (best is None or at < best[0]):
            best = (at, sl["minute"])
    return best or (None, None)


class OldScheduleService:
    def __init__(self, bot, repo, sessions, ingest):
        self.bot, self.repo, self.sessions, self.ingest = bot, repo, sessions, ingest
        self._stop = asyncio.Event()
        self._task = None
        self.busy = False

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task

    async def _sleep(self, seconds: float) -> None:
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
        except asyncio.TimeoutError:
            pass

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self.repo.paused:
                    await self._tick()
            except Exception:
                log.exception("old schedule tick failed")
            await self._sleep(TICK)

    async def _tick(self) -> None:
        now = now_utc()
        rows = await self.repo.db.sources.find({"old.on": True, "old.next_at": {"$lte": now}}) \
            .sort("old.next_at", 1).to_list()
        for s in rows:  # one at a time, so two channels never send together
            if self._stop.is_set() or self.repo.paused:
                return
            if await self._ready(s) and not await self._too_close(s):
                self.busy = True
                try:
                    await self._run_one(s)
                finally:
                    self.busy = False
                return

    async def _ready(self, s: dict) -> bool:
        org = await self.repo.org(s["org_id"])
        return bool(org and org["enabled"] and s.get("enabled", True)
                    and (org.get("kind") == "smart"  # Smart has no engine channel
                         or await self.repo.engine_of(org["_id"], s.get("engine_chat_id"))))

    async def _too_close(self, s: dict) -> bool:
        since = now_utc() - timedelta(minutes=GAP)
        return bool(await self.repo.db.sources.count_documents(
            {"owner_id": s["owner_id"], "_id": {"$ne": s["_id"]}, "old.last_start": {"$gt": since}}))

    async def _save(self, s: dict, **fields) -> None:
        # "gen" guard: a run never overwrites a schedule that was set up again meanwhile
        await self.repo.db.sources.update_one(
            {"_id": s["_id"], "old.gen": s["old"]["gen"]},
            {"$set": {f"old.{k}": v for k, v in fields.items()}})

    async def _live(self, s: dict):
        """Fresh copy of the source, or None when this run must stop."""
        if self._stop.is_set() or self.repo.paused:
            return None
        cur = await self.repo.db.sources.find_one({"_id": s["_id"]})
        if not cur or not cur.get("old", {}).get("on") or cur["old"]["gen"] != s["old"]["gen"]:
            return None
        return cur if await self._ready(cur) else None

    async def _fetch(self, client, s: dict, first: int) -> tuple:
        """(albums/posts in order, last id covered). An album is never cut in two."""
        end = s["old"]["end_id"]
        last = min(first + CHUNK - 1, end)
        msgs = await client.get_messages(s["chat_id"], list(range(first, last + 1)))
        msgs = sorted((m for m in msgs if not getattr(m, "empty", False) and not getattr(m, "service", None)),
                      key=lambda m: m.id)
        units = []
        for m in msgs:
            if units and m.media_group_id and units[-1][-1].media_group_id == m.media_group_id:
                units[-1].append(m)
            else:
                units.append([m])
        if last < end and len(units) > 1 and units[-1][-1].media_group_id and units[-1][-1].id == last:
            last = units.pop()[0].id - 1
        return units, last

    async def _run_one(self, s: dict) -> None:
        old = s["old"]
        slots = slots_of(old)
        due = next((x for x in slots if x["minute"] == old.get("next_minute")), slots[0] if slots else None)
        if not due:
            return await self._save(s, on=False, error="No time is set")
        left, cursor = old.get("left") or min(due["count"], MAX_PER_TIME), old["cursor"]
        sent = old.get("sent", 0)
        await self._save(s, last_start=now_utc(), left=left)
        try:
            client = await self.sessions.get(s["owner_id"])
            if old.get("follow"):  # "upcoming": the end moves with the channel
                top = await top_id(client, s["chat_id"])
                if not top:
                    return await self._save(s, next_at=now_utc() + timedelta(minutes=10),
                                            error="Cannot read the newest post of this source")
                if top > old["end_id"]:
                    old = {**old, "end_id": top}
                    s = {**s, "old": old}
                    await self._save(s, end_id=top)
            for _ in range(MAX_CHUNKS):
                if left <= 0 or cursor >= old["end_id"]:
                    break
                units, last = await self._fetch(client, s, cursor + 1)
                for unit in units:
                    cur = await self._live(s)
                    if not cur:
                        return  # left and cursor are saved: it resumes from here
                    ok = await self.ingest._to_engine(cur, unit)
                    cursor = unit[-1].id
                    if ok:
                        left, sent = left - 1, sent + 1
                    await self._save(s, cursor=cursor, left=left, sent=sent, tries=0, error=None)
                    if left <= 0:
                        break
                    if ok:
                        await self._sleep(random.uniform(*POST_DELAY))
                else:
                    cursor = last
                    await self._save(s, cursor=cursor)
        except FloodWait as e:
            return await self._save(s, next_at=now_utc() + timedelta(seconds=e.value + 60),
                                    error=f"Telegram FloodWait {e.value}s")
        except Exception as e:
            log.exception("old schedule failed for %s", s["chat_id"])
            tries = old.get("tries", 0) + 1
            fields = {"tries": tries, "error": f"{type(e).__name__}: {e}"[:150],
                      "next_at": now_utc() + timedelta(minutes=GAP)}
            if tries >= MAX_TRIES:
                # skip one message id so that a broken post cannot block the channel forever
                fields.update(tries=0, cursor=cursor + 1)
                try:
                    await self.bot.send_message(s["owner_id"], f"⚠️ Old schedule: post {cursor + 1} skipped")
                except Exception:
                    log.warning("cannot notify owner")
            return await self._save(s, **fields)
        caught_up = cursor >= old["end_id"]
        done = caught_up and not old.get("follow")  # an "upcoming" schedule never finishes by itself
        nxt, nxt_minute = next_slot(slots, now_utc())
        await self._save(s, left=0 if (caught_up or left <= 0) else left, on=not done, done=done,
                         next_at=nxt, next_minute=nxt_minute)
        if done:
            try:
                await self.bot.send_message(s["owner_id"], f"✅ Old posts finished: {s['title']}",
                                            parse_mode=None)
            except Exception:
                log.warning("cannot notify owner")
