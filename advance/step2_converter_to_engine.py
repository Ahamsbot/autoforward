"""ADVANCE STEP 2: Converter bot -> Engine channel (hop screen + engine channels)."""
import html

from pipeline.process import MEDIA_TYPES
from shared import chat_picker as chats
from shared.common import _hop_tail, back, current
from shared.features import MEDIA_NAMES, TOGGLES
from shared.home import home
from utils.card import tree
from utils.status import mark
from utils.ui import btn, kb, nav


async def c2e(ctx, note=""):
    """Advance hop 2: Converter ➜ Engine channel (what is done to the converted post before it waits in the engine)."""
    await ctx.repo.clear_state(ctx.uid)
    org, opts = await current(ctx)
    if org["kind"] != "advance":
        return await home(ctx)
    engines = await ctx.repo.engines(org["_id"])
    jobs = await ctx.repo.job_counts(org_id=org["_id"])
    on = " ".join(f"{mark(opts[k])}{t}" for k, t, _ in TOGGLES.values())
    media = " ".join(f"{mark(opts['media'][k])}{MEDIA_NAMES[k]}" for k in MEDIA_TYPES)
    lines = ["🛢 Engines: " + (", ".join(html.escape(e["title"][:24]) for e in engines[:6]) if engines else "Not set"),
             f"🔁 Converting: {jobs['pending'] + jobs['sending']} waiting • {jobs['failed']} failed",
             "🏷 Forward tag: always a copy here (header, footer and text rules must edit the post).",
             "ℹ️ This hop runs with the Source ➜ Converter switch.", f"🧩 {on}", f"🎞 {media}"]
    rows = [[btn("🛢 Engines", "sf:eng"), btn("💾 Engine Backup", "eb")],
            [btn("🧩 Features", "sf:features"), btn("🎨 Media FX", "fx")],
            _hop_tail()]
    await ctx.show("Converter ➜ Engine channel", (f"{note}\n" if note else "") + tree(lines), kb(*rows, nav("sf")))


async def engine_screen(ctx, note="", page=0):
    await ctx.repo.clear_state(ctx.uid)
    org, _ = await current(ctx)
    engines = await ctx.repo.engines(org["_id"])
    selected = {e["chat_id"]: e["title"] for e in engines}
    docs = {e["chat_id"]: e for e in engines}

    def backup(chat_id):
        e = docs[chat_id]
        return btn(f"💾 {mark(bool(e.get('eb_chat_id')) and e.get('eb_on', False))} Backup", f"eb:e:{chat_id}")

    rows = await chats.pick_rows(ctx, selected, "sf:teng", page, "sf:eng", backup)
    body = (f"{note}\n🛢 Engines: {len(selected)}\nAdd as many engine channels as you need: tap to select ✅ / "
            "remove ❌.\n💾 Every engine has its own Engine Backup channel. Create the channel, then set it with the "
            "💾 button next to the engine.")
    await ctx.show("Engine Channels", body, kb(
        *rows, [btn("➕ Add by ID / forward", "sf:ask:engine"), btn("🔄 Refresh", "sf:ref:eng")], back("sf:c2e")))
