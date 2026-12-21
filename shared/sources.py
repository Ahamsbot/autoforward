"""Source channels screen and per-source settings (Smart and Advance)."""
import html

from shared import chat_picker as chats
from shared.common import back, conv_tag_of, current
from utils.status import mark
from utils.ui import btn, kb


async def sources_screen(ctx, note="", page=0):
    await ctx.repo.clear_state(ctx.uid)
    org, _ = await current(ctx)
    srcs = await ctx.repo.sources(org["_id"])
    engines = await ctx.repo.engines(org["_id"])
    by_chat = {e["chat_id"]: e for e in engines}
    default = engines[0] if engines else None
    selected = {s["chat_id"]: s["title"] for s in srcs}
    docs = {s["chat_id"]: s for s in srcs}

    def settings(chat_id):
        src = docs[chat_id]
        eng = by_chat.get(src.get("engine_chat_id")) or default
        return btn(f"⚙️ 🛢 {eng['title'][:14] if eng else '—'}", f"sf:se:{src['_id']}")

    advance = org["kind"] == "advance"  # Smart has no engine channel, so no per-source engine button
    rows = await chats.pick_rows(ctx, selected, "sf:tsrc", page, "sf:src", settings if advance else None)
    body = (f"{note}\n📡 Selected: {len(selected)}\nTap to select ✅ / remove ❌. "
            + ("⚙️ = which engine channel this source feeds." if advance else
               "Every source feeds all destinations of this organisation."))
    await ctx.show("Source Channels", body, kb(
        *rows, [btn("➕ Add by ID / forward", "sf:ask:source"), btn("🔄 Refresh", "sf:ref:src")],
        back("sf:s2c" if ctx.org_seq else "sf")))


async def source_settings(ctx, src_id, note=""):
    """One source: the engine channel it feeds, and (backup-channel sources) the forward tag."""
    await ctx.repo.clear_state(ctx.uid)
    org, _ = await current(ctx)
    src = next((x for x in await ctx.repo.sources(org["_id"]) if x["_id"] == src_id), None)
    if not src:
        return await sources_screen(ctx, "Source not found.")
    engines = await ctx.repo.engines(org["_id"])
    cur = await ctx.repo.engine_of(org["_id"], src.get("engine_chat_id"))
    rows = [[btn(f"{mark(bool(cur) and e['chat_id'] == cur['chat_id'])} 🛢 {e['title'][:34]}",
                 f"sf:sq:{src_id}:{e['chat_id']}")] for e in engines[:30]]
    lines = [note, f"📡 {html.escape(src['title'])}",
             f"🛢 Feeds engine: {html.escape(cur['title']) if cur else 'Not set'}"]
    if src.get("backup_src"):
        tag = src["fwd_tag"] if src.get("fwd_tag") is not None else conv_tag_of(org)
        lines.append("💾 This is an Engine Backup channel of another account.")
        if org["kind"] == "advance":
            lines.append(f"🏷 Forward tag: {mark(tag)} {'ON' if tag else 'OFF'} (post goes to the converter "
                         f"{'forwarded, with the source tag' if tag else 'as a plain copy'}).")
            rows.append([btn(f"{mark(tag)} Forward tag {'ON' if tag else 'OFF'}", f"sf:st:{src_id}")])
    await ctx.show("Source Settings", "\n".join(x for x in lines if x), kb(*rows, back("sf:src")))
