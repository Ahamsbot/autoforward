"""Restart-safe scheduler. All timing lives in the DB; this only ticks.

Later modules call register("job_name", coroutine(schedule_doc)).
"""
import asyncio
import logging
from datetime import timedelta

from utils.timefmt import next_occurrence, now_utc

log = logging.getLogger("scheduler")
TICK = 5
CLAIM_STALE = timedelta(minutes=30)


class SchedulerManager:
    def __init__(self, repo):
        self.repo = repo
        self.jobs = {}
        self.sweepers = []  # coroutines run on every tick
        self._task = None
        self.busy = False  # a tick is running (restore waits for it)
        self._stop = asyncio.Event()

    def register(self, name: str, func) -> None:
        self.jobs[name] = func

    async def start(self) -> None:
        # Only one bot instance runs, so anything still claimed was interrupted.
        await self.repo.db.queue.update_many({"status": "claimed"}, {"$set": {"status": "pending"}})
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            await self._task  # let the current job finish

    async def _run(self) -> None:
        while not self._stop.is_set():
            self.busy = not self.repo.paused
            for step in (self._release_stale, self._run_due, *self.sweepers) if self.busy else ():
                try:
                    await step()
                except Exception:
                    log.exception("scheduler step failed")
            self.busy = False
            try:
                await asyncio.wait_for(self._stop.wait(), TICK)
            except asyncio.TimeoutError:
                pass

    async def _release_stale(self) -> None:
        await self.repo.db.queue.update_many(
            {"status": "claimed", "claimed_at": {"$lt": now_utc() - CLAIM_STALE}},
            {"$set": {"status": "pending"}})

    async def _run_due(self) -> None:
        now = now_utc()
        col = self.repo.db.schedules
        for s in await col.find({"enabled": True, "next_run_at": {"$lte": now}}).limit(20).to_list():
            job = self.jobs.get(s["job"])
            if not job:
                continue
            # advance first: a missed slot runs once, never in a burst
            await col.update_one({"_id": s["_id"]}, {"$set": {
                "next_run_at": next_occurrence(s["times"], now), "last_run_at": now}})
            try:
                await job(s)
            except Exception:
                log.exception("job %s failed", s["job"])
