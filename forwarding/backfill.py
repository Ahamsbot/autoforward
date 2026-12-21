"""Old posts: reads a source from a start id to an end id in controlled batches and feeds the
same screen -> converter path as new posts. The next batch starts only when the previous one is finished."""
import asyncio
import logging

from pyrogram.errors import FloodWait

from forwarding.adapter import to_post, top_id
from pipeline import screen, transform
from pipeline.process import ADV_FILTERS_AFTER_CONVERTER as AFTER

log = logging.getLogger("backfill")
TICK = 3
LOOKAHEAD = 10      # an album is never cut in two
EMPTY_LIMIT = 10    # "to the latest": stop after this many empty batches in a row
BACKLOG = 200       # Smart: the next old posts are queued only while fewer than this many of the run still wait


class BackfillService:
    def __init__(self, bot, repo, sessions):
        self.sessions = sessions
        self.bot, self.repo = bot, repo
        self._stop = asyncio.Event()
        self._task = None
        self.busy = False

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task

    async def _run(self) -> None:
        while not self._stop.is_set():
            self.busy = not self.repo.paused
            for bf in (await self.repo.running_backfills() if self.busy else ()):
                if self._stop.is_set() or self.repo.paused:
                    break
                try:
                    await self._step(bf)
                except Exception:
                    log.exception("old-post step failed")
            self.busy = False
            try:
                await asyncio.wait_for(self._stop.wait(), TICK)
            except asyncio.TimeoutError:
                pass

    async def _fetch(self, client, chat: int, first: int, last: int) -> list:
        msgs = await client.get_messages(chat, list(range(first, last + 1)))
        return [m for m in msgs if not getattr(m, "empty", False) and not getattr(m, "service", None)]

    async def _step(self, bf: dict) -> None:
        org = await self.repo.org(bf["org_id"])
        if not org:
            return await self.repo.cancel_backfill(bf)
        if not org["enabled"] or await self.repo.open_jobs(bf["_id"]):
            return  # paused with the organisation, or the previous batch is still converting
        if org.get("kind") == "smart" and await self.repo.direct_backlog(bf["_id"]) >= BACKLOG:
            return  # Smart: enough old posts already wait for their destination times
        chat, end = bf["source_chat_id"], bf["end_id"]
        follow = bool(bf.get("follow")) and not end  # "continue": never finishes, also takes the posts that come later
        first = bf["cursor"] + 1
        if end and first > end:
            return await self.repo.set_backfill(bf["_id"], status="done")
        last = first + bf["size"] - 1
        if end:
            last = min(last, end)
        top = 0
        try:
            client = await self.sessions.get(org["owner_id"])
            if not end:  # "till latest" / "continue": the newest post of the source is the end for now
                top = await top_id(client, chat)
                if top and first > top:  # the run has caught up
                    if follow:
                        return  # keeps watching for new posts
                    return await self.repo.set_backfill(bf["_id"], status="done")
                if top:
                    last = min(last, top)
            msgs = await self._fetch(client, chat, first, last)
            for _ in range(LOOKAHEAD):  # finish an album that crosses the batch edge
                if not msgs or not msgs[-1].media_group_id or msgs[-1].id < last:
                    break
                more = await self._fetch(client, chat, last + 1, last + 1)
                if not more or more[0].media_group_id != msgs[-1].media_group_id:
                    break
                msgs, last = msgs + more, last + 1
        except FloodWait as e:
            return await asyncio.sleep(min(e.value + 2, 120))
        counts = {"scanned": 0, "queued": 0, "filtered": 0, "duplicate": 0}
        for unit in self._units(msgs):
            if not await self.repo.backfill(bf["_id"]):  # cancelled while this batch was running
                return
            counts[await self._one(org, bf, unit)] += 1
            counts["scanned"] += 1
        streak = 0 if msgs else bf["empty_streak"] + 1
        if end:
            done = last >= end
        elif top:
            done = last >= top and not follow
        else:  # the newest post could not be read: stop after many empty batches in a row
            done = streak >= EMPTY_LIMIT and not follow
        cursor = last if (msgs or top or not follow) else bf["cursor"]  # "continue" never runs ahead of the channel
        await self.repo.bump_backfill(bf["_id"], counts, cursor=cursor, empty_streak=streak,
                                      **({"status": "done"} if done else {}))

    @staticmethod
    def _units(msgs: list) -> list:
        units = []
        for m in sorted(msgs, key=lambda x: x.id):
            if units and m.media_group_id and units[-1][-1].media_group_id == m.media_group_id:
                units[-1].append(m)
            else:
                units.append([m])
        return units

    async def _one(self, org: dict, bf: dict, unit: list) -> str:
        """Returns 'queued', 'filtered' or 'duplicate'."""
        ids, chat = [m.id for m in unit], bf["source_chat_id"]
        if await self.repo.job_exists(org["_id"], chat, ids[0]) or await self.repo.already_queued(org["_id"], chat, ids):
            return "duplicate"  # already converted or being converted (live capture or an earlier run)
        claimed = []

        async def claim(key):
            ok = await self.repo.claim_hash(org["_id"], key)
            if ok:
                claimed.append(key)
            return ok

        queued = False
        try:
            direct = org.get("kind") == "smart"  # Smart: no converter, the post goes straight to the queue
            lists = await self.repo.lists(org["_id"])
            result = await screen([to_post(m) for m in unit], org.get("options"), lists, claim,
                                  filters=direct or not AFTER)
            if result.posts and direct and not transform(result.posts, org.get("options"), lists).posts:
                result.posts, result.reason = [], "empty after processing"
            if not result.posts:
                return "duplicate" if result.reason == "duplicate" else "filtered"
            if direct:
                queued = await self.repo.enqueue_direct(org, chat, ids, [p.id for p in result.posts],
                                                        [p.kind for p in result.posts], claimed, "old", bf["_id"])
            else:
                queued = await self.repo.add_job(org, chat, ids, [p.id for p in result.posts], "old", claimed, bf["_id"])
            return "queued" if queued else "duplicate"
        finally:
            if not queued:  # also on errors, or the post would count as a duplicate forever
                await self.repo.release_hashes(org["_id"], claimed)
