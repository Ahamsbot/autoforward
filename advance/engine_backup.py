"""Engine Backup (Advance step 2): one backup channel per engine channel."""
import asyncio
import html

from db.engine_backup_repo import EB_DELAY
from shared.channels import resolve_channel
from shared.common import number, oid, parse_ref
from utils.status import mark
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


WAIT = 300


_eb_lock = asyncio.Lock()


PROMPTS = {
    "channel": "Send the Engine Backup channel @username or ID, or forward a post from it.\n"
               "Create the channel first. Your account must be admin there with Post Messages.",
    "bf_start": "Send the <b>start</b> link or message ID of the first engine post to back up.",
    "bf_end": "Send the <b>end</b> link or message ID of the last engine post to back up.",
}


async def pick(ctx, eng):
    """(org, engine) for this button; the default engine when the button carries none (older messages)."""
    org = await ctx.org()
    return org, await ctx.repo.engine_of(org["_id"], eng or None)


async def home(ctx, note=""):
    """Step 1: every engine with its backup channel."""
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    engines = await ctx.repo.engines(org["_id"])
    if not engines:
        return await ctx.show("Engine Backup", "Add an Engine channel first (🛢 Engines).", kb(nav("sf:c2e")))
    if len(engines) == 1:
        return await engine_screen(ctx, engines[0]["chat_id"], note)
    rows = [[btn(f"{mark(bool(e.get('eb_chat_id')) and e.get('eb_on', False))} {e['title'][:22]} → "
                 f"{(e.get('eb_title') or 'not set')[:18]}", f"eb:e:{e['chat_id']}")] for e in engines[:30]]
    body = (f"{note}\n" if note else "") + ("Every engine has its own Engine Backup channel.\n"
                                            "Pick an engine, then set its backup channel.")
    await ctx.show("Engine Backup", body, kb(*rows, nav("sf:c2e")))


async def engine_screen(ctx, eng, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org, engine = await pick(ctx, eng)
    if not engine:
        return await home(ctx, "Engine not found.")
    eng = engine["chat_id"]
    on, title = bool(engine.get("eb_on")), engine.get("eb_title")
    counts = await ctx.repo.eb_queue_counts(org["_id"], eng)
    bf = await ctx.repo.last_eb_run(org["_id"], eng)
    lines = []
    if note:
        lines.append(note)
    lines += [
        f"🛢 Engine: {html.escape(engine['title'])}",
        f"Status: {mark(on)} {'ON' if on else 'OFF'}",
        f"💾 Backup channel: {html.escape(title) if title else 'Not set (create a channel, then set it)'}",
        f"📦 Queue: {counts['pending'] + counts['sending']} waiting • {counts['done']} done • "
        f"{counts['skipped']} skipped • {counts['failed']} failed",
        f"⏱ A post is copied {EB_DELAY // 60} minutes ({EB_DELAY} s) after it reaches the engine, "
        "as a plain copy (no forward tag).",
    ]
    if bf:
        lines.append(f"🗂 Old-post backup: {bf['status']} ({bf['queued']} queued, {bf['duplicate']} dup)")
    rows = [
        [btn(f"{mark(on)} Engine Backup", f"eb:toggle:{eng}")],
        [btn("📡 Set Backup Channel", f"eb:ask:channel:{eng}")],
    ]
    if engine.get("eb_chat_id"):
        rows[-1].append(btn("🗑 Remove Channel", f"eb:rmch:{eng}"))
    rows.append([btn("🗂 Old-Post Backup", f"eb:old:{eng}")])
    if counts["failed"]:
        rows.append([btn(f"🔄 Retry failed ({counts['failed']})", f"eb:retry:{eng}")])
    await ctx.show("Engine Backup", "\n".join(lines), kb(*rows, nav("eb" if len(await ctx.repo.engines(org["_id"])) > 1 else "sf:c2d")))


async def old_screen(ctx, eng, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org, engine = await pick(ctx, eng)
    if not engine:
        return await home(ctx, "Engine not found.")
    eng = engine["chat_id"]
    bf = await ctx.repo.last_eb_run(org["_id"], eng)
    counts = await ctx.repo.eb_queue_counts(org["_id"], eng)
    rows = []
    lines = [f"🛢 Engine: {html.escape(engine['title'])}",
             f"💾 Backup: {html.escape(engine['eb_title']) if engine.get('eb_title') else 'Not set'}"]
    if bf:
        end = bf["end_id"] or "latest"
        label = {"running": "▶️ Running", "paused": "⏸ Paused", "done": "✅ Scan finished"}[bf["status"]]
        lines += [
            f"{label} • from {bf['start_id']} to {end}",
            f"🔎 Scanned {bf['scanned']} • position {max(bf['cursor'], 0)}",
            f"➕ Queued {bf['queued']} • ♻️ Duplicate {bf['duplicate']}",
            f"📦 Backup Queue: {counts['pending'] + counts['sending']} waiting • "
            f"✅ Done {counts['done']} • ❌ Failed {counts['failed']}",
        ]
        if (not (org["enabled"] or org.get("dest_on")) or not engine.get("eb_on")) and bf["status"] == "running":
            lines.append("⏸ Waiting for pipeline and Engine Backup to be ON (and idle).")
        if bf["status"] == "running":
            rows.append([btn("⏸ Pause", f"eb:bfp:{bf['_id']}"), btn("⏹ Cancel", f"eb:bfx:{bf['_id']}")])
        elif bf["status"] == "paused":
            rows.append([btn("▶️ Resume", f"eb:bfr:{bf['_id']}"), btn("⏹ Cancel", f"eb:bfx:{bf['_id']}")])
    else:
        lines.append("No old-post engine backup run yet.")
    if (not bf or bf["status"] == "done") and engine.get("eb_chat_id"):
        rows.append([btn("➕ New Old-Post Backup", f"eb:bfnew:{eng}")])
    rows.append([btn("🔄 Refresh", f"eb:old:{eng}")])
    body = (f"{note}\n" if note else "") + "\n".join(lines)
    await ctx.show("Old-Post Engine Backup", body, kb(*rows, nav(f"eb:e:{eng}")))


async def ask(ctx, field: str, back: str, **extra):
    await ctx.set_state(WAIT, kind="eb", field=field, **extra)
    eng = extra.get("eng")
    rows = []
    if field == "bf_start":
        rows.append([btn("⏮ From the very beginning", f"eb:bfbeg:{eng}")])
    if field == "bf_end":
        rows.append([btn("⏭ To the latest post", f"eb:bflat:{eng}")])
    await ctx.show("Input Needed", PROMPTS[field], kb(*rows, [btn("❌ Cancel", back)], nav()))


async def start_eb_run(ctx, org, engine, start_id: int, end_id):
    async with _eb_lock:
        ok = await ctx.repo.create_eb_run(org, engine, start_id, end_id)
    note = "✅ Old-post engine backup started." if ok else "An old-post backup is already active."
    await old_screen(ctx, engine["chat_id"], note)


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    org = await ctx.org()
    if action == "home":
        return await home(ctx)
    if action == "e":
        return await engine_screen(ctx, number(arg))
    if action in ("bfp", "bfr", "bfx") and oid(arg):
        bf = await ctx.repo.backfill(oid(arg))
        if not bf or bf["org_id"] != org["_id"] or bf.get("kind") != "engine_backup":
            return await home(ctx)
        if action == "bfx":
            await ctx.repo.cancel_eb_run(bf)
        elif bf["status"] != "done":
            await ctx.repo.set_backfill(bf["_id"], status="paused" if action == "bfp" else "running")
        return await old_screen(ctx, bf["source_chat_id"])
    # everything below belongs to one engine: eb:<action>[:channel]:<engine chat id>
    eng = number(args[-1]) if args else 0
    org, engine = await pick(ctx, eng)
    if not engine:
        return await home(ctx, "Engine not found.")
    eng = engine["chat_id"]
    if action == "toggle":
        if not engine.get("eb_on") and not engine.get("eb_chat_id"):
            return await ctx.alert("Set the Engine Backup channel first.")
        await ctx.repo.toggle_engine_backup(engine["_id"], not engine.get("eb_on"))
        return await engine_screen(ctx, eng)
    if action == "ask" and arg == "channel":
        return await ask(ctx, "channel", f"eb:e:{eng}", eng=eng)
    if action == "rmch":
        await ctx.repo.drop_engine_backup_queue(org["_id"], eng)
        run = await ctx.repo.active_eb_run(org["_id"], eng)
        if run:
            await ctx.repo.cancel_eb_run(run)
        await ctx.repo.set_engine_backup(engine["_id"], None, None)
        return await engine_screen(ctx, eng, "🗑 Backup channel removed.")
    if action == "retry":
        n = await ctx.repo.retry_failed_backups(org["_id"], eng)
        return await engine_screen(ctx, eng, f"🔄 {n} post(s) queued again.")
    if action == "old":
        return await old_screen(ctx, eng)
    if action == "bfnew":
        if not engine.get("eb_chat_id"):
            return await old_screen(ctx, eng, "Set the Engine Backup channel first.")
        if await ctx.repo.active_eb_run(org["_id"], eng):
            return await old_screen(ctx, eng, "An old-post backup is already active.")
        return await ask(ctx, "bf_start", f"eb:old:{eng}", eng=eng)
    if action in ("bfbeg", "bflat"):
        state = await ctx.repo.take_state(ctx.uid, kind="eb")
        field = state and state.get("field")
        if (action == "bfbeg") != (field == "bf_start"):
            return await ctx.alert("Old button. Open Old-Post Backup again.")
        if action == "bfbeg":
            return await ask(ctx, "bf_end", f"eb:old:{eng}", start=1, eng=eng)
        return await start_eb_run(ctx, org, engine, state["start"], None)
    await ctx.alert("Old button. Open the menu again.")


async def link_ok(ctx, chat_ref, engine) -> bool:
    if chat_ref is None:
        return True
    if isinstance(chat_ref, int):
        return chat_ref == engine["chat_id"]
    try:
        return (await ctx.client.get_chat(chat_ref)).id == engine["chat_id"]
    except Exception:
        return False


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "eb"})
    if not state:
        return
    if state["expires_at"] <= now_utc():
        await ctx.repo.clear_state(ctx.uid)
        return await home(ctx, "⌛ Input timed out.")
    org, engine = await pick(ctx, state.get("eng"))
    field, raw = state["field"], str(ctx.message.text or "").strip()
    if not engine:
        await ctx.repo.clear_state(ctx.uid)
        return await home(ctx, "Set the Engine channel first.")
    eng, error = engine["chat_id"], None
    if field == "channel":
        chat, error = await resolve_channel(ctx, True)
        if not error:
            if await ctx.repo.is_backup_channel(chat.id):
                error = "That is the database backup channel."
            elif chat.id != engine.get("eb_chat_id") and await ctx.repo.is_engine_backup(chat.id):
                error = "That channel is already the Engine Backup of another engine."
            elif any([await ctx.repo.is_source(chat.id), await ctx.repo.is_engine(chat.id),
                      await ctx.repo.is_destination(chat.id)]):
                error = "A source, engine or destination channel cannot be the Engine Backup channel."
            else:
                await ctx.repo.clear_state(ctx.uid)
                if engine.get("eb_chat_id") != chat.id:
                    await ctx.repo.drop_engine_backup_queue(org["_id"], eng)
                await ctx.repo.set_engine_backup(engine["_id"], chat.id, chat.title)  # ON as soon as it is set
                return await engine_screen(ctx, eng, "✅ Backup channel saved. Engine Backup is ON.")
    elif field in ("bf_start", "bf_end"):
        chat_ref, mid = parse_ref(raw)
        if mid < 1:
            error = "Send a post link or a message ID."
        elif field == "bf_end" and mid < state["start"]:
            error = f"The end must not be before the start ({state['start']})."
        elif not await link_ok(ctx, chat_ref, engine):
            error = "That link is from a different channel than this engine."
        elif field == "bf_start":
            return await ask(ctx, "bf_end", f"eb:old:{eng}", start=mid, eng=eng)
        else:
            await ctx.repo.clear_state(ctx.uid)
            return await start_eb_run(ctx, org, engine, state["start"], mid)
    back = f"eb:e:{eng}" if field == "channel" else f"eb:old:{eng}"
    await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}", kb([btn("❌ Cancel", back)], nav()))


def register(router, _scheduler):
    router.callback("eb", route)
    router.inputs["eb"] = on_input
