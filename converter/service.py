"""Runs converter jobs: source post -> converter bot -> converted post -> engine (stage B).

Every post (photo, video, GIF, text, album) is FORWARDED whole to the converter bot, so the bot sees the
"Forwarded from <source channel>" tag. Its reply then gets the engine rules (text, header/footer, lists) here.
"""
import asyncio
import logging
import time

from pyrogram import enums
from pyrogram.errors import FloodWait

from converter.gateway import ConverterError, NoReply
from converter.sessions import NoSession
from forwarding.adapter import to_post
from media.errors import MediaError
from media.settings import DEFAULT_FX
from pipeline import transform
from pipeline.process import ADV_FILTERS_AFTER_CONVERTER as AFTER

log = logging.getLogger("converter")
TICK = 5   # safety check; new jobs wake the loop at once (repo.job_wake)
DEFAULTS = {"conv_timeout": 120, "conv_retries": 3, "conv_settle": 3, "conv_tag": True}
MEDIA_KINDS = ("video", "animation", "document")   # mixed albums only: these still go to the converter
VIDEO_TIMEOUT = 600
VIDEO_SETTLE = 4


def conv_opts(org: dict) -> dict:
    return {**DEFAULTS, **{k: v for k, v in (org.get("options") or {}).items() if k in DEFAULTS}}


class ConverterService:
    def __init__(self, bot, repo, cfg, flow, media, gateway, sessions):
        self.bot, self.repo, self.cfg, self.flow, self.media = bot, repo, cfg, flow, media
        self.gateway, self.sessions = gateway, sessions
        self.lanes, self.served, self.told = {}, {}, {}
        self._stop = asyncio.Event()
        self._task = None

    async def start(self) -> None:
        await self.repo.reset_sending()  # interrupted by a restart: send again
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        self.repo.job_wake.set()
        tasks = [t for t in (self._task, *self.lanes.values()) if t]
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=20)
            for t in late:
                t.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                for lane in (await self.repo.waiting_lanes() if not self.repo.paused else ()):
                    if lane not in self.lanes:
                        self.lanes[lane] = asyncio.create_task(self._lane(lane))
            except Exception:
                log.exception("converter loop failed")
            try:
                await asyncio.wait_for(self.repo.job_wake.wait(), TICK)
            except asyncio.TimeoutError:
                pass
            self.repo.job_wake.clear()  # before the next look at the DB, so no new job is missed

    async def _lane(self, lane: tuple) -> None:
        owner, key = lane
        served = self.served.setdefault(lane, {})
        tail = None  # engine upload of the previous job: runs while the converter works on the next one
        try:
            while not self._stop.is_set() and not self.repo.paused:
                job = await self.repo.claim_job(owner, key, served)
                if not job:
                    return
                try:
                    finish = await self._process(job)
                except asyncio.CancelledError:
                    raise
                except Exception as e:  # counts as an attempt, or a broken job would loop forever
                    log.exception("job %s crashed", job["_id"])
                    org = await self.repo.org(job["org_id"])
                    if org:
                        await self._fail(job, org, f"internal error: {type(e).__name__}")
                    continue
                if tail:
                    await tail  # one upload at a time, in order
                tail = asyncio.create_task(self._guard(job, finish)) if finish else None
        finally:
            if tail:
                try:
                    await tail
                except asyncio.CancelledError:
                    tail.cancel()
                    raise
            self.lanes.pop(lane, None)

    async def _guard(self, job: dict, finish) -> None:
        try:
            await finish()
        except asyncio.CancelledError:
            raise
        except Exception as e:
            log.exception("job %s crashed while finishing", job["_id"])
            org = await self.repo.org(job["org_id"])
            if org:
                await self._fail(job, org, f"internal error: {type(e).__name__}")

    async def _notify(self, owner: int, org: dict, kind: str, text: str) -> None:
        """At most one message per organisation and kind every 5 minutes (bulk runs must not spam)."""
        slot = (org["_id"], kind)
        if time.monotonic() - self.told.get(slot, -1e9) < 300:
            return
        self.told[slot] = time.monotonic()
        try:
            await self.bot.send_message(owner, f"⚠️ {org['name']}: {text}", parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.warning("cannot notify owner")

    async def _skip(self, job, org, why: str, tell: bool = False) -> None:
        await self.repo.release_hashes(job["org_id"], job.get("keys", []))
        await self.repo.finish_job(job["_id"], "skipped", why)
        if tell:
            await self._notify(job["owner_id"], org, "skip", f"post {job['first_id']} skipped: {why[:150]}")

    async def _fail(self, job, org, error: str, wait: float = 0) -> None:
        attempts, limit = job["attempts"] + 1, conv_opts(org)["conv_retries"]
        if attempts < limit:
            return await self.repo.retry_job(job["_id"], attempts, max(wait, 10 * 3 ** (attempts - 1)), error[:200])
        await self.repo.release_hashes(job["org_id"], job.get("keys", []))
        await self.repo.finish_job(job["_id"], "failed", error[:200])
        await self._notify(job["owner_id"], org, "fail",
                           f"post {job['first_id']} skipped after {attempts} tries: {error[:150]}. "
                           "Use Converter > Retry failed once it is fixed.")

    async def _request(self, job, org, heavy: bool, make):
        """Run one converter request. Returns its result, or None after the job was rescheduled / skipped / failed."""
        try:
            return await make()
        except MediaError as e:
            await self._skip(job, org, str(e), tell=True)
        except NoSession as e:  # account problem: not the post's fault, so no attempt is used
            await self._notify(job["owner_id"], org, "session", f"{e}. Open Advance Forwarding > Account session.")
            await self.repo.retry_job(job["_id"], job["attempts"], 120, str(e)[:200])
        except FloodWait as e:
            await self.repo.retry_job(job["_id"], job["attempts"], e.value + 5, "flood wait")
        except (NoReply, ConverterError) as e:  # video: long pause so a late answer is not paired with the re-send
            await self._fail(job, org, str(e), wait=90 if heavy else 0)
        except Exception as e:
            log.exception("converter request failed")
            await self._fail(job, org, f"{type(e).__name__}: {str(e)[:100]}")

    async def _process(self, job: dict):
        """Talk to the converter. Returns the coroutine function that finishes the job (engine upload), or None."""
        org = await self.repo.org(job["org_id"])
        if not org:
            return await self.repo.finish_job(job["_id"], "skipped", "organisation deleted")
        opts = conv_opts(org)
        key = (org.get("options") or {}).get("conv_key")
        src = await self.repo.source_of_chat(org["_id"], job["source_chat_id"]) or {}
        engine = await self.repo.engine_of(org["_id"], src.get("engine_chat_id"))  # the engine of THIS source
        if not org["enabled"] or not key or not engine:  # paused or half configured: wait
            return await self.repo.retry_job(job["_id"], job["attempts"], 30)
        try:
            account = await self.gateway.sessions.get(job["owner_id"])
            msgs = [m for m in await account.get_messages(job["source_chat_id"], job["msg_ids"])
                    if not getattr(m, "empty", False)]
        except Exception as e:
            return await self.repo.retry_job(job["_id"], job["attempts"], 120, str(e)[:200])
        send_ids = set(job.get("send_ids") or job["msg_ids"])
        msgs = [m for m in msgs if m.id in send_ids]
        if not msgs:
            return await self._skip(job, org, "the source post was deleted")
        posts = [to_post(m) for m in msgs]
        by_id = {m.id: m for m in msgs}
        heavy = any(p.kind in MEDIA_KINDS for p in posts)  # a file inside a mixed album
        timeout = max(opts["conv_timeout"], VIDEO_TIMEOUT) if heavy else opts["conv_timeout"]
        settle = max(opts["conv_settle"], VIDEO_SETTLE) if heavy else opts["conv_settle"]
        # first try: same account, so the file_id is reused (no download/upload = fast). Retries download photos.
        local = job["attempts"] > 0

        async def make():
            lane = await self.gateway.lane(job["owner_id"], key)
            async with self.media.processed(by_id, posts, DEFAULT_FX, None, client=account, local=local) as ready:
                tag = src["fwd_tag"] if src.get("fwd_tag") is not None else opts["conv_tag"]  # per source (backup-channel sources) or organisation
                origin = (job["source_chat_id"], sorted(m.id for m in msgs)) if tag else None  # tag ON: forwarded as is; OFF: plain copy
                return lane, await self.gateway.ask(lane, ready, any(p.kind != "text" for p in posts), timeout, settle,
                                                    origin=origin)

        got = await self._request(job, org, heavy, make)
        if not got:
            return None
        lane, replies = got
        return lambda: self._finish(job, org, engine, [to_post(m) for m in replies], {m.id: m for m in replies},
                                    lane.client, local, [m.id for m in replies])

    async def _finish(self, job, org, engine, posts: list, messages: dict, client, local: bool, reply_ids: list) -> None:
        """Stage B on the converted post: blacklist/whitelist, text rules, header/footer, blur/watermark (photos), engine upload."""
        result = transform(posts, org.get("options"), await self.repo.lists(org["_id"]), filters=AFTER)
        if not result.posts:
            return await self._skip(job, org, f"converted post dropped ({result.reason})")
        try:
            await self.flow.to_engine(org, engine, job["source_chat_id"], job["msg_ids"], result.posts,
                                      messages, client=client, local=local)
        except MediaError as e:
            return await self._skip(job, org, str(e), tell=True)
        except FloodWait as e:
            return await self.repo.retry_job(job["_id"], job["attempts"], e.value + 5, "flood wait")
        except Exception as e:
            log.exception("engine upload failed")
            return await self._fail(job, org, f"engine upload: {type(e).__name__}")
        await self.repo.finish_job(job["_id"], "done", reply_ids=reply_ids)
