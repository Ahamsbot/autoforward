"""Admin Backup / Restore menu."""
from datetime import datetime
import asyncio
import html
import os
import tempfile

from pyrogram import enums

from backup import spec
from backup.codec import BackupError
from backup.service import human, MAX_FILE_MB
from shared.channels import resolve_channel
from utils.status import mark
from utils.timefmt import fmt_dt, now_utc
from utils.ui import btn, kb, nav


WAIT = 300


PRESETS = (6, 12, 24, 72, 168)


PROMPTS = {
    "channel": "Send the backup channel @username or ID, or forward a post from it.\n"
               "Use a <b>private</b> channel: the file holds your users' settings. The bot must be admin with Post Messages.",
    "hours": "Send the interval in hours (1 to 720).",
    "file": "Send the backup file (<code>.json.gz</code> made by this bot).\n"
            "It is checked first; nothing changes until you confirm.",
}


def when(dt) -> str:
    return fmt_dt(dt) if dt else "—"


async def home(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    d = await ctx.router.backup.load()
    last = "Never"
    if d["last_at"]:
        last = (f"{when(d['last_at'])} • {human(d['last_size'])} • ✅ OK" if d["last_ok"]
                else f"{when(d['last_at'])} • ❌ {html.escape(str(d['last_error'])[:150])}")
    body = (f"{note}\n{mark(d['on'])} Automatic backup: {'ON' if d['on'] else 'OFF'}\n"
            f"📡 Channel: {html.escape(d['title']) if d['title'] else 'Not set'}\n"
            f"⏱ Every: {d['hours']} h\n🕒 Last backup: {last}\n⏭ Next: {when(d['next_at']) if d['on'] else 'OFF'}\n\n"
            f"{spec.menu_text()}")
    presets = [btn(f"{mark(d['hours'] == h)} {h}h" if h < 48 else f"{mark(d['hours'] == h)} {h // 24}d", f"bk:h:{h}")
               for h in PRESETS]
    await ctx.show("Backup", body, kb(
        [btn(f"{mark(d['on'])} Automatic backup", "bk:toggle")],
        [btn("📡 Backup channel", "bk:ask:channel")], presets, [btn("✏️ Custom interval", "bk:ask:hours")],
        [btn("📤 Backup now", "bk:now"), btn("♻️ Restore", "bk:ask:file")], nav()))


async def ask(ctx, field):
    await ctx.set_state(WAIT, kind="backup", field=field)
    extra = "\n\n⚠️ Restore replaces ALL current data." if field == "file" else ""
    await ctx.show("Input Needed", PROMPTS[field] + extra, kb([btn("❌ Cancel", "bk")], nav()))


async def backup_now(ctx):
    svc = ctx.router.backup
    await ctx.query.answer("Creating backup…")
    ok, msg = await svc.run()
    await home(ctx, ("✅ " if ok else "❌ ") + html.escape(msg))


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    svc = ctx.router.backup
    d = await svc.load()
    if action == "toggle":
        if not d["on"] and not d["chat_id"]:
            return await ctx.alert("Set the backup channel first.")
        await svc.set_on(not d["on"])
    elif action == "h" and arg.isdecimal() and int(arg) in PRESETS:
        await svc.set_hours(int(arg))
    elif action == "ask" and arg in PROMPTS:
        return await ask(ctx, arg)
    elif action == "now":
        return await backup_now(ctx)
    elif action == "no":
        await ctx.repo.clear_state(ctx.uid)
        _drop(ctx.uid)
        return await home(ctx, "Restore cancelled. Nothing was changed.")
    await home(ctx)


def staged(uid: int) -> str:
    return os.path.join(tempfile.gettempdir(), f"fwdrestore_{uid}.bin")


def _drop(uid: int) -> None:
    try:
        os.remove(staged(uid))
    except OSError:
        pass


async def read_file(ctx) -> str:
    """Download, validate and stage the file. Returns an error text, or '' after asking for confirmation."""
    doc = ctx.message.document
    if not doc:
        return "Send the backup file as a document."
    if (doc.file_size or 0) > MAX_FILE_MB * 1048576:
        return f"The file is larger than {MAX_FILE_MB} MB."
    dl = await ctx.client.download_media(ctx.message, in_memory=True)
    if not dl:
        return "Could not download that file. Please try sending it again."
    blob = dl.getvalue()
    try:
        head, _, counts = await asyncio.to_thread(ctx.router.backup.check, blob)
    except BackupError as e:
        return str(e)
    with open(staged(ctx.uid), "wb") as f:
        f.write(blob)
    await ctx.set_state(120, kind="backup", field="confirm")
    try:
        created = fmt_dt(datetime.fromisoformat(head["created_at"]))
    except (KeyError, TypeError, ValueError):
        created = "unknown"
    body = (f"✅ The file is valid.\n📅 Created: {created}\n"
            f"🏢 Organisations: {counts['organisations']} ({counts['advance']} advance)\n"
            f"👥 Users: {counts['users']} • 💎 Premium: {counts['premium']}\n"
            f"📡 Sources: {counts['sources']} • 🛢 Engines: {counts['engines']} • 🎯 Destinations: {counts['destinations']}\n"
            f"🕒 Schedules: {counts['schedules']} • 📦 Queue: {counts['queue']} ({counts['pending']} pending)\n\n"
            "⚠️ ALL current data of these sections will be replaced. A safety copy is taken first and the "
            "current data is put back if anything fails.\n"
            "🚫 API keys, sessions and the .env secrets are not in the file and are not touched.\n\n"
            "Type <b>RESTORE</b> within 2 minutes to continue.")
    await ctx.show("Confirm Restore", body, kb([btn("❌ Cancel", "bk:no")], nav()))
    return ""


async def run_restore(ctx, blob: bytes):
    svc = ctx.router.backup
    try:
        text = await svc.restore(blob, ctx.uid)
    except BackupError as e:
        text = f"❌ {e}"
    except Exception as e:
        text = f"❌ Restore failed: {type(e).__name__}"
    finally:
        _drop(ctx.uid)
    await ctx.client.send_message(ctx.message.chat.id, text[:4000], reply_markup=kb(nav()),
                                  parse_mode=enums.ParseMode.DISABLED)


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "backup"})
    if not ctx.is_admin or not state or state["expires_at"] <= now_utc():
        await ctx.repo.clear_state(ctx.uid)
        _drop(ctx.uid)
        return
    field, raw, svc = state["field"], str(ctx.message.text or "").strip(), ctx.router.backup
    if field == "confirm":
        state = await ctx.repo.take_state(ctx.uid, kind="backup", field="confirm")
        if not state or raw != "RESTORE":
            _drop(ctx.uid)
            return await home(ctx, "Restore cancelled. Nothing was changed.")
        try:
            with open(staged(ctx.uid), "rb") as f:
                blob = f.read()
        except OSError:
            return await home(ctx, "The staged file is gone. Send it again.")
        await ctx.client.send_message(ctx.message.chat.id, "⏳ Restoring… forwarding is paused meanwhile.")
        svc.spawn(run_restore(ctx, blob))
        return
    error = None
    if field == "channel":
        chat, error = await resolve_channel(ctx, True, as_bot=True)
        if not error:
            if chat.username:
                error = "That channel is public. Use a private channel for backups."
            elif any([await ctx.repo.is_source(chat.id), await ctx.repo.is_engine(chat.id),
                      await ctx.repo.is_destination(chat.id), await ctx.repo.is_engine_backup(chat.id)]):
                error = "A source, engine or destination channel cannot be the backup channel."
            else:
                d = await svc.load()
                d.update(chat_id=chat.id, title=chat.title)
                await svc.save(d)
    elif field == "hours":
        if not (raw.isdecimal() and 1 <= int(raw) <= 720):
            error = "Send a number from 1 to 720."
        else:
            await svc.set_hours(int(raw))
    elif field == "file":
        error = await read_file(ctx)
        if not error:
            return
    if error:
        return await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}", kb([btn("❌ Cancel", "bk")], nav()))
    await home(ctx, "✅ Saved.")


def register(router, _scheduler):
    router.callback("bk", route, admin=True)
    router.inputs["backup"] = on_input
