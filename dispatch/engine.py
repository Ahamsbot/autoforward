"""Turns due slots into stored batches and sends them, one batch at a time."""
import asyncio
import logging
import random
import time

from pyrogram import enums
from pyrogram.errors import FloodWait

from db.dispatch_repo import dest_live
from dispatch import closer
from forwarding.adapter import _flood_safe, send_copies, to_post
from media.errors import MediaError
from media.settings import fx_of
from pipeline import transform

log = logging.getLogger("dispatch")
BACKOFF = (60, 300, 900, 3600)
IDLE = 5
INSTANT_BATCH = 10   # a destination without times gets at most this many posts per round (then the next round)


class Dispatcher:
    def __init__(self, bot, repo, cfg, limiter, sessions, media=None):
        self.sessions = sessions
        self.media = media   # Smart (no engine): blur / cover / watermark run when the post is sent
        self.told = {}       # owner id -> time of the last "post skipped" message
        self.bot, self.repo, self.cfg, self.limiter = bot, repo, cfg, limiter
        self.active = {}  # org_id -> task: one batch per organisation, organisations never wait for each other
        self._stop = asyncio.Event()
        self._task = None

    async def on_slot(self, schedule: dict) -> None:
        """Scheduler job 'dispatch'. Only reserves posts, so the tick is never blocked."""
        org = await self.repo.org(schedule["org_id"])
        dest = await self.repo.destination(schedule["destination_id"])
        if not org or not dest_live(org) or not dest:
            return
        count = await self._allowed(org, schedule["count"])
        if count:
            planned = await self.repo.plan_batch(org, dest, count, slot_at=schedule.get("next_run_at"))
            log.info("slot %s: %s posts for %s", schedule["minute"], planned, dest["chat_id"])

    async def _allowed(self, org, count: int) -> int:
        """The post count, cut down to what the plan still allows today."""
        if org["owner_id"] in self.cfg.admin_ids:
            return count
        user = await self.repo.db.users.find_one({"_id": org["owner_id"]})
        plan, _ = await self.repo.plan_of(user or {})
        daily = plan["limits"]["daily"]
        if daily:
            count = min(count, max(0, daily - await self.repo.today_count(org["owner_id"])))
        return count

    async def _instant(self) -> None:
        """A destination WITHOUT any time is served at once: waiting posts go out in small rounds, no batch notice.
        (Destinations with times keep sending only at their times.)"""
        orgs = await self.repo.db.organisations.find({"$or": [{"enabled": True}, {"dest_on": True}]}).to_list()
        for org in orgs:
            if org["_id"] in self.active or not dest_live(org):
                continue
            for dest in await self.repo.destinations(org["_id"]):
                if await self.repo.times_of(dest["_id"]) or await self.repo.open_batch(dest["_id"]):
                    continue
                count = await self._allowed(org, INSTANT_BATCH)
                if count and await self.repo.plan_batch(org, dest, count, live=True):
                    break  # one batch per organisation at a time

    async def start(self) -> None:
        await self.repo.resume_batches()
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        self._stop.set()
        tasks = [t for t in (self._task, *self.active.values()) if t]
        if tasks:
            _, late = await asyncio.wait(tasks, timeout=25)
            for t in late:
                t.cancel()
            await asyncio.gather(*late, return_exceptions=True)
            if late:
                log.warning("batch interrupted; it resumes on next start")

    async def _sleep(self, seconds: float) -> bool:
        """True if shutdown was requested while waiting."""
        try:
            await asyncio.wait_for(self._stop.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    async def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if not self._stop.is_set() and not self.repo.paused:
                    await self._instant()
                while not self._stop.is_set() and not self.repo.paused:
                    batch = await self.repo.claim_batch(set(self.active))
                    if not batch:
                        break
                    self.active[batch["org_id"]] = asyncio.create_task(self._guard(batch))
            except Exception:
                log.exception("dispatch loop failed")
            await self._sleep(IDLE)

    async def _guard(self, batch: dict) -> None:
        try:
            await self.run_batch(batch)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("batch failed")
            await self.repo.retry_batch(batch, batch["attempts"], 60)
        finally:
            self.active.pop(batch["org_id"], None)

    async def run_batch(self, batch: dict) -> None:
        dest = await self.repo.destination(batch["destination_id"])
        if not dest:
            return await self.repo.cancel_batches({"_id": batch["_id"]})
        live = bool(batch.get("live"))  # instant batch: no waiting, no notice
        if not live and await self._sleep(random.uniform(*self.cfg.start_jitter)):
            return
        first_org = await self.repo.org(batch["org_id"])
        if first_org and not live:
            await self._announce(first_org, dest, batch)
        for item_id in batch["queue_ids"]:
            current = await self.repo.batch(batch["_id"])
            org = await self.repo.org(batch["org_id"])
            if not org or not current:  # organisation deleted meanwhile
                return
            if self._stop.is_set() or current["status"] != "running":
                return
            if self.repo.paused:  # restore in progress: wait, keep the batch
                return await self.repo.retry_batch(batch, current["attempts"], 30)
            if not dest_live(org):
                return await self.repo.retry_batch(batch, current["attempts"], IDLE)
            if item_id in current["done_ids"]:
                continue
            item = await self.repo.queue_item(item_id)
            if not item:
                continue
            if batch["destination_id"] in item.get("delivered", []):  # sent just before a restart
                await self.repo.skip_in_batch(batch, item_id)
                continue
            try:
                mode = (org.get("options") or {}).get("dest_notify", "off")
                # "last": only the final post of the batch notifies, so Telegram sees ONE notification for the batch
                notify = mode == "all" or (mode == "last" and item_id == batch["queue_ids"][-1])
                await self.limiter.wait()
                if not await self._send(org, dest, item, notify):
                    await self.repo.give_up(batch, item_id)  # deleted from the engine channel
                    continue
            except FloodWait as e:
                wait = e.value + random.randint(5, 20)
                log.warning("FloodWait %ss", e.value)
                return await self.repo.retry_batch(batch, current["attempts"], wait)
            except MediaError as e:  # this post cannot be processed: skip it, the rest of the batch goes on
                log.warning("media error for %s: %s", dest["chat_id"], e)
                await self.repo.give_up(batch, item_id)
                await self._tell(org["owner_id"], dest, e)
                continue
            except Exception as e:
                log.exception("send to %s failed", dest["chat_id"])
                return await self._failed(batch, current["attempts"] + 1, item_id, dest, e)
            await self.repo.mark_delivered(batch, item)
        org = await self.repo.org(batch["org_id"])
        final = await self.repo.batch(batch["_id"])
        if not final or final["status"] != "running":
            return
        await self.repo.finish_batch(batch["_id"])
        if final["sent"] and org and not live:
            await self._close(org, dest, final["sent"])

    async def _announce(self, org, dest, batch: dict) -> None:
        """Before the first post of a batch: 'New Video Uploading' notice (with notification), pinned silently."""
        if batch.get("pre_sent") or batch.get("done_ids"):
            return  # a retry or restart never announces the same batch twice
        await self.repo.db.batches.update_one({"_id": batch["_id"]}, {"$set": {"pre_sent": True}})
        errors = []
        try:
            if not (await closer.load(self.repo, org))["pre"]:
                return
            client = await self.sessions.get(org["owner_id"])
            chat_id = dest["chat_id"]
            total = batch.get("total") or len(batch["queue_ids"])
            text = closer.pre_text(total, batch.get("slot_at"))
            await self.limiter.wait()
            sent = await _flood_safe(lambda: client.send_message(
                chat_id, text, parse_mode=enums.ParseMode.DISABLED, disable_notification=False))
            try:
                old = dest.get("pre_msg_id")
                if old:  # only one notice stays pinned: ours from the previous batch
                    try:
                        await client.unpin_chat_message(chat_id, old)
                    except Exception:
                        pass
                await self.limiter.wait()
                svc = await _flood_safe(lambda: client.pin_chat_message(chat_id, sent.id, disable_notification=True))
                await self.repo.db.destinations.update_one({"_id": dest["_id"]}, {"$set": {"pre_msg_id": sent.id}})
                await self._drop_pin_notice(client, chat_id, svc)
            except Exception as e:
                log.exception("pin of batch notice failed")
                errors.append(f"pin: {type(e).__name__}")
        except Exception as e:
            log.exception("batch notice failed")
            errors.append(f"notice: {type(e).__name__}")
        if errors:
            try:
                await self.bot.send_message(
                    org["owner_id"], f"⚠️ Pre-post notice for {dest['title']} failed (" + ", ".join(errors)
                    + "). The account needs the rights to post, pin and delete messages there.",
                    parse_mode=enums.ParseMode.DISABLED)
            except Exception:
                log.warning("cannot notify owner")

    async def _drop_pin_notice(self, client, chat_id: int, svc) -> None:
        """Telegram posts a 'message pinned' service line; delete it so the channel stays clean."""
        try:
            if svc is not None and getattr(svc, "id", None):
                await client.delete_messages(chat_id, svc.id)
                return
        except Exception:
            log.warning("pin service message delete failed, scanning history")
        await asyncio.sleep(1.5)
        try:
            ids = [m.id async for m in client.get_chat_history(chat_id, limit=6)
                   if getattr(m, "service", None) and getattr(m, "pinned_message", None)]
            if ids:
                await client.delete_messages(chat_id, ids)
        except Exception:
            log.warning("cannot remove the pin service message")

    async def _tell(self, owner: int, dest: dict, error: Exception) -> None:
        """A skipped post is never silent, but at most one message per owner every 5 minutes."""
        if time.monotonic() - self.told.get(owner, -1e9) < 300:
            return
        self.told[owner] = time.monotonic()
        try:
            await self.bot.send_message(owner, f"⚠️ A post for {dest['title']} was skipped: {str(error)[:150]}",
                                        parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.warning("cannot notify owner")

    async def _send_direct(self, client, org, dest, msgs, notify: bool = False) -> bool:
        """Smart Forwarding: the queue points at the SOURCE post. Text rules, header / footer and media FX
        are applied now, then a plain copy (no forward tag) goes to the destination."""
        msgs = sorted((m for m in msgs if not getattr(m, "empty", False) and not getattr(m, "service", None)),
                      key=lambda m: m.id)
        if not msgs:
            return False  # deleted from the source meanwhile
        opts = org.get("options")
        result = transform([to_post(m) for m in msgs], opts, await self.repo.lists(org["_id"]))
        if not result.posts:
            return False
        posts = result.posts
        if not (opts or {}).get("caption_on", True):
            for p in posts:
                if p.kind != "text":
                    p.text, p.ents = "", []
        logo = await self.repo.get_setting(org["owner_id"], org["_id"], "wm_image")
        async with self.media.processed({m.id: m for m in msgs}, posts, fx_of(opts), logo, client, False) as ready:
            await send_copies(client, dest["chat_id"], ready, silent=not notify)
        return True

    async def _forward(self, client, dest, from_chat: int, ids: list, notify: bool = False) -> bool:
        """Forward tag ON: the original post is forwarded (it carries "Forwarded from ..."). A forward cannot be edited,
        so header / footer / link replace / media FX / caption OFF do not apply. False when Telegram refuses it
        (protected channel): the caller then sends a plain copy."""
        try:
            await _flood_safe(lambda: client.forward_messages(
                dest["chat_id"], from_chat, ids, disable_notification=not notify))
            return True
        except FloodWait:
            raise
        except Exception as e:
            log.warning("forward to %s failed (%s), sending a copy", dest["chat_id"], type(e).__name__)
            return False

    async def _send(self, org, dest, item, notify: bool = False) -> bool:
        payload = item["payload"]
        client = await self.sessions.get(org["owner_id"])
        msgs = await client.get_messages(payload["engine_chat_id"], list(payload["engine_msg_ids"]))
        if (org.get("options") or {}).get("dest_tag"):  # Forward tag ON (Smart: source -> destination, Advance: engine -> destination)
            alive = sorted(m.id for m in msgs if not getattr(m, "empty", False) and not getattr(m, "service", None))
            if not alive:
                return False  # deleted meanwhile
            if await self._forward(client, dest, payload["engine_chat_id"], alive, notify):
                return True
        if payload.get("direct"):  # Smart: engine_chat_id / engine_msg_ids are the SOURCE chat and posts
            return await self._send_direct(client, org, dest, msgs, notify)
        posts = [to_post(m) for m in msgs if not getattr(m, "empty", False)]
        if not posts:
            return False
        if not (org.get("options") or {}).get("caption_on", True):
            for p in posts:
                if p.kind != "text":
                    p.text, p.ents = "", []
        await send_copies(client, dest["chat_id"], posts, silent=not notify)  # copies: no forward tag
        return True

    async def _failed(self, batch, attempts, item_id, dest, error) -> None:
        if attempts <= len(BACKOFF):
            return await self.repo.retry_batch(batch, attempts, BACKOFF[attempts - 1] + random.randint(0, 30))
        await self.repo.give_up(batch, item_id)
        await self.repo.cancel_batches({"_id": batch["_id"]})  # the rest go back to the queue
        try:
            await self.bot.send_message(
                batch["owner_id"], f"⚠️ Sending to {dest['title']} failed {attempts} times "
                f"({type(error).__name__}). 1 post skipped, the rest stay queued. Check your account's posting rights (Login).",
                parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.warning("cannot notify owner")

    async def _close(self, org, dest, count: int) -> None:
        try:
            data = await closer.load(self.repo, org)
            if not data["on"]:
                return
            # server-wide Gemini keys are for admin-owned organisations only
            env = self.cfg.gemini_keys if org and org["owner_id"] in self.cfg.admin_ids else ()
            text, _ = await closer.make_text(data, env, count)
            client = await self.sessions.get(org["owner_id"])
            errors = []
            try:
                await self.limiter.wait()
                await _flood_safe(lambda: client.send_message(dest["chat_id"], text, parse_mode=enums.ParseMode.DISABLED))
            except Exception as e:
                log.exception("batch-complete text failed")
                errors.append(f"text: {type(e).__name__}")
            try:
                data = await closer.load(self.repo, org)  # reload: the admin may have edited it meanwhile
                item = closer.take_item(data)
                if item:
                    await closer.save(self.repo, data, org)
                    await self.limiter.wait()
                    await _flood_safe(lambda: closer.send_item(client, dest["chat_id"], item, self.bot, silent=True))
            except Exception as e:
                log.exception("batch-complete sticker/GIF/emoji failed")
                errors.append(f"sticker/GIF/emoji: {type(e).__name__}")
            if errors:
                await self.bot.send_message(org["owner_id"], f"⚠️ Batch message to {dest['title']} failed ("
                                            + ", ".join(errors) + ").", parse_mode=enums.ParseMode.DISABLED)
        except Exception:
            log.exception("batch-complete message failed")  # never resends the batch
