"""Backup upload (periodic and on demand) and restore with validation, safety snapshot and rollback."""
import asyncio
import copy
import logging
import os
import tempfile
from datetime import timedelta

from pyrogram import enums

from backup import codec, spec
from backup.codec import BackupError
from utils.timefmt import IST, fmt_dt, now_utc

log = logging.getLogger("backup")
DEFAULTS = {"on": False, "hours": 24, "chat_id": None, "title": None, "last_at": None, "last_size": 0,
            "last_ok": None, "last_error": None, "next_at": None}
RETRY_AFTER = timedelta(minutes=30)
IDLE_WAIT = 180
MAX_FILE_MB = 200


def human(n: int) -> str:
    return f"{n / 1048576:.1f} MB" if n >= 1048576 else f"{max(n, 1) / 1024:.0f} KB"


class BackupService:
    def __init__(self, bot, repo, cfg):
        self.bot, self.repo, self.cfg = bot, repo, cfg
        self.parts = {}        # running components, for the "is everything idle" check
        self.lock = asyncio.Lock()   # one backup or restore at a time
        self._tasks = set()

    def attach(self, **parts) -> None:
        self.parts = parts

    # ---- settings ----
    async def load(self) -> dict:
        return {**copy.deepcopy(DEFAULTS), **(await self.repo.get_setting(0, None, "backup") or {})}

    async def save(self, data: dict) -> None:
        await self.repo.set_setting(0, None, "backup", data)

    async def set_on(self, on: bool) -> None:
        d = await self.load()
        d["on"] = on
        d["next_at"] = now_utc() + timedelta(minutes=1) if on else None
        await self.save(d)

    async def set_hours(self, hours: int) -> None:
        d = await self.load()
        d["hours"] = hours
        if d["on"]:
            base = d["last_at"] if d["last_ok"] and d["last_at"] else now_utc()
            d["next_at"] = max(base + timedelta(hours=hours), now_utc() + timedelta(minutes=1))
        await self.save(d)

    def spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def stop(self) -> None:
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=120)
        async with self.lock:  # also covers a backup started straight from the menu
            pass

    # ---- backup ----
    def secrets(self, extra=()) -> list:
        return [self.cfg.bot_token, self.cfg.api_hash, self.cfg.mongo_uri, *self.cfg.gemini_keys, *extra]

    async def export(self) -> tuple:
        """(file bytes, counts, dropped rows). Secrets are removed, then double-checked."""
        data = {}
        for name in spec.COLLECTIONS:
            rows = await self.repo.dump(name)
            if name == "settings":
                rows = [c for c in map(codec.clean_setting, rows) if c]
            data[name] = rows
        dropped = codec.drop_orphans(data)
        counts = codec.counts_of(data)
        local = [k for keys in (await self.repo.closer_keys()).values() for k in keys]
        sessions = [d["session_string"] for d in await self.repo.db.sessions.find({}).to_list()]
        meta = {"created_at": now_utc().isoformat(), "db_name": self.cfg.db_name, "counts": counts,
                "dropped_rows": dropped}
        blob = await asyncio.to_thread(codec.build, data, meta, self.secrets([*local, *sessions]))
        return blob, counts, dropped

    async def send_file(self, chat_id: int, blob: bytes, caption: str, tag: str) -> None:
        stamp = now_utc().astimezone(IST).strftime("%Y%m%d-%H%M")
        with tempfile.TemporaryDirectory(prefix="fwdbackup_") as tmp:
            path = os.path.join(tmp, f"forwarder-{tag}-{stamp}-IST.json.gz")
            with open(path, "wb") as f:
                f.write(blob)
            await self.bot.send_document(chat_id, path, caption=caption, parse_mode=enums.ParseMode.DISABLED)

    async def run(self, auto: bool = False) -> tuple:
        """Create and upload a backup now. Returns (ok, message)."""
        d = await self.load()
        if not d["chat_id"]:
            return False, "Set the backup channel first."
        if self.lock.locked():
            return False, "Another backup or restore is running."
        async with self.lock:
            now = now_utc()
            try:
                blob, counts, dropped = await self.export()
                await self.send_file(d["chat_id"], blob, spec.caption(fmt_dt(now), human(len(blob)), counts), "backup")
            except Exception as e:
                msg = str(e) if isinstance(e, BackupError) else f"{type(e).__name__}: {str(e)[:120]}"
                log.exception("backup failed")
                d = await self.load()
                d.update(last_ok=False, last_error=msg, last_at=now,
                         next_at=(now + RETRY_AFTER) if d["on"] else None)
                await self.save(d)
                if auto:
                    await self.tell_admins(f"⚠️ Automatic backup failed: {msg}\nNext try in 30 minutes.")
                return False, msg
            d = await self.load()
            d.update(last_ok=True, last_error=None, last_at=now, last_size=len(blob),
                     next_at=(now + timedelta(hours=d["hours"])) if d["on"] else None)
            await self.save(d)
            return True, f"Uploaded {human(len(blob))}."

    async def tick(self) -> None:
        """Scheduler sweeper (every few seconds): start a due automatic backup in the background."""
        if self.repo.paused or self.lock.locked():
            return
        d = await self.load()
        if d["on"] and d["chat_id"] and d["next_at"] and d["next_at"] <= now_utc():
            d["next_at"] = now_utc() + RETRY_AFTER  # never start twice
            await self.save(d)
            self.spawn(self.run(auto=True))

    async def tell_admins(self, text: str) -> None:
        for admin in tuple(self.cfg.admin_ids):
            try:
                await self.bot.send_message(admin, text, parse_mode=enums.ParseMode.DISABLED)
            except Exception:
                log.warning("cannot notify admin %s", admin)
                        
    # ---- restore ----
    @staticmethod
    def check(blob: bytes) -> tuple:
        """(header, data, counts) of a good file, or BackupError."""
        head, data = codec.parse(blob)
        return head, data, codec.validate(data)

    def idle(self) -> bool:
        p = self.parts
        eb = p.get("engine_backup")
        return not (p["dispatcher"].active or p["converter"].lanes or p["ingest"].workers
                    or p["backfill"].busy or p["scheduler"].busy
                    or ("old_sched" in p and p["old_sched"].busy) or (eb and eb.busy))

    async def _quiet(self) -> bool:
        self.repo.paused = True
        for _ in range(IDLE_WAIT):
            if self.idle():
                return True
            await asyncio.sleep(1)
        return False

    async def restore(self, blob: bytes, admin_id: int) -> str:
        """Replace all restorable data with the file. Returns the report to show the admin."""
        async with self.lock:
            try:
                _, data, counts = await asyncio.to_thread(self.check, blob)  # checked again: the file sat on disk since the question
                if not await self._quiet():
                    raise BackupError("Forwarding is still busy. Nothing was changed. Try again in a minute.")
                keep = await self.repo.closer_keys()
                snap, _, _ = await self.export()  # safety copy of the current state
                d = await self.load()
                note = ""
                if d["chat_id"]:
                    try:
                        await self.send_file(d["chat_id"], snap, "🛟 Safety copy taken just before a restore. "
                                             "Restore it to undo.", "before-restore")
                    except Exception:
                        raise BackupError("Could not upload the safety copy to the backup channel. Nothing was changed.")
                else:
                    note = "\n⚠️ No backup channel: the safety copy was kept in memory only."
                try:
                    await self.repo.replace_all(data, spec.COLLECTIONS, keep)
                except Exception as e:
                    log.exception("restore failed, rolling back")
                    await self._rollback(snap, keep, e)
                fix = await self.repo.after_restore()
                await self.repo.audit(admin_id, "restore", str(counts.get("organisations", 0)))
            finally:
                self.repo.paused = False
            if self.parts.get("ingest"):
                self.spawn(self.parts["ingest"].catch_up())
            return await self.report(counts, fix) + note

    async def _rollback(self, snap: bytes, keep: dict, cause: Exception) -> None:
        try:
            _, old = codec.parse(snap)
            codec.validate(old)
            await self.repo.replace_all(old, spec.COLLECTIONS, keep)
        except Exception:
            log.exception("ROLLBACK FAILED")
            raise BackupError("Restore failed AND the automatic rollback failed. Restore the 'before-restore' "
                              "file from the backup channel.") from cause
        raise BackupError(f"Restore failed ({type(cause).__name__}). Your previous data was put back unchanged.") from cause

    async def report(self, counts: dict, fix: dict) -> str:
        miss = await self.repo.missing_secrets(bool(self.cfg.gemini_keys))
        out = [f"✅ Restored: {counts['organisations']} organisations ({counts['advance']} advance), "
               f"{counts['users']} users, {counts['sources']} sources, {counts['destinations']} destinations, "
               f"{counts['queue']} queue rows.", "", "📝 Re-enter these (never stored in a backup):",
               "• .env on the server: BOT_TOKEN, API_ID/API_HASH, MONGO_URI, GEMINI_API_KEYS (if used)"]
        for uid, names in list(miss["sessions"].items())[:10]:
            out.append(f"• Account session of user {uid} (converter: {', '.join(names)[:80]}): Advance > Account session")
        if len(miss["sessions"]) > 10:
            out.append(f"• … and {len(miss['sessions']) - 10} more users")
        for name in miss["gemini"][:10]:
            out.append(f"• Gemini API key for batch message: {name}")
        out.append("• OCR keys and any converter API secrets, where you configured them")
        if fix["paused"]:
            out.append(f"\n⏸ Paused until their session is added: {', '.join(o['name'] for o in fix['paused'])[:300]}")
        return "\n".join(out)
