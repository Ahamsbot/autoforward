"""Entry point: event loop, wiring, graceful shutdown. No features live here."""
import asyncio

# The loop must exist BEFORE pyrogram is imported. uvloop is intentionally not used.
LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(LOOP)

import logging
import signal

from pyrogram import Client, enums

import config
from admin import admins
from converter.gateway import Gateway
from converter.service import ConverterService
from converter.sessions import UserSessions
from backup.service import BackupService
from db.mongo import Database
from db.repo import Repo
from dispatch.engine import Dispatcher
from dispatch.engine_backup import EngineBackupService
from dispatch.limiter import RateLimiter
from forwarding.backfill import BackfillService
from forwarding.flow import Flow
from forwarding.ingest import Ingest
from forwarding.oldsched import OldScheduleService
from core.register import register_all
from shared import chat_picker as chats
from user import panel as start_menu
from media.stage import MediaStage
from schedulers.manager import SchedulerManager
from utils import cleanup
from utils.health import start_health
from utils.logger import setup_logging

log = logging.getLogger("main")


async def run() -> None:
    cfg = config.load()
    setup_logging(cfg.log_level)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows
            pass

    database = Database(cfg.mongo_uri, cfg.db_name)
    bot = health = old_sched = scheduler = ingest = dispatcher = converter = backfill = backup_svc = engine_backup = catching = None
    cleaner = None
    try:
        await database.connect()
        repo = Repo(database, cfg)
        await repo.seed()
        health = await start_health(cfg.port) if cfg.port else None
        kw = dict(api_id=cfg.api_id, api_hash=cfg.api_hash, bot_token=cfg.bot_token,
                  in_memory=True, parse_mode=enums.ParseMode.HTML, workers=16)
        try:  # several uploads / downloads at once (default is 1: one big file blocks everything else)
            bot = Client("forwarder", max_concurrent_transmissions=4, **kw)
        except TypeError:
            bot = Client("forwarder", **kw)
        scheduler = SchedulerManager(repo)
        media = MediaStage(bot, cfg)
        flow = Flow(bot, repo, media, None)
        gateway = Gateway()
        sessions = UserSessions(repo, cfg, gateway.dispatch)
        gateway.bind(sessions)
        flow.sessions = sessions
        converter = ConverterService(bot, repo, cfg, flow, media, gateway, sessions)
        backfill = BackfillService(bot, repo, sessions)
        limiter = RateLimiter(*cfg.send_gap)
        backup_svc = BackupService(bot, repo, cfg)
        engine_backup = EngineBackupService(bot, repo, limiter, sessions)
        register_all(bot, repo, cfg, scheduler, media, converter, backup_svc, engine_backup)
        await admins.load(repo, cfg)
        ingest = Ingest(bot, repo, flow, sessions)
        ingest.install()
        old_sched = OldScheduleService(bot, repo, sessions, ingest)
        chats.install(bot, repo)
        dispatcher = Dispatcher(bot, repo, cfg, limiter, sessions, media)
        scheduler.register("dispatch", dispatcher.on_slot)
        await bot.start()
        await start_menu.set_commands(bot, cfg.admin_ids)
        cleaner = cleanup.Cleaner(bot, database)
        cleanup.instance = cleaner
        await cleaner.start()
        parts = dict(dispatcher=dispatcher, converter=converter, ingest=ingest, backfill=backfill,
                     scheduler=scheduler, backup_svc=backup_svc, engine_backup=engine_backup, old_sched=old_sched)
        backup_svc.attach(**parts)
        engine_backup.attach(**parts)
        scheduler.sweepers.append(backup_svc.tick)
        await dispatcher.start()
        await converter.start()
        await backfill.start()
        await old_sched.start()
        await engine_backup.start()
        await scheduler.start()
        log.info("Bot started")
        catching = asyncio.create_task(ingest.catch_up())  # keep a reference
        await stop.wait()
    finally:
        log.info("Shutting down")
        cleanup.instance = None
        if cleaner:
            await cleaner.stop()
        if catching:
            catching.cancel()
        if engine_backup:
            await engine_backup.stop()
        if old_sched:
            await old_sched.stop()
        if backfill:
            await backfill.stop()
        if converter:
            await converter.stop()
            await converter.sessions.stop()
        if ingest:
            await ingest.stop()
        if scheduler:
            await scheduler.stop()
        if dispatcher:
            await dispatcher.stop()
        if backup_svc:
            await backup_svc.stop()  # never close the database in the middle of a restore
        if bot and bot.is_connected:
            await bot.stop()
        if health:
            await health.cleanup()
        await database.close()


if __name__ == "__main__":
    try:
        LOOP.run_until_complete(run())
    except KeyboardInterrupt:
        pass
    finally:
        LOOP.close()
