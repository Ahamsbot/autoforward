"""Old posts: convert / forward old posts of a source (Smart and Advance)."""
import asyncio
import html

from shared.common import parse_ref
from shared.input_prompts import ask
from utils.ui import btn, kb, nav


_run_lock = asyncio.Lock()


async def old_screen(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    srcs = await ctx.repo.sources(org["_id"])
    rows = []
    for s in srcs[:40]:
        bf = await ctx.repo.last_backfill(org["_id"], s["chat_id"])
        icon = {"running": "▶️", "paused": "⏸", "done": "✅"}.get(bf["status"], "") if bf else ""
        rows.append([btn(f"{icon} {s['title'][:36]}", f"ao:bf:{s['_id']}")])
    await ctx.show("Old Posts (Now)", f"{note}\nPick a source to {'queue' if org['kind'] == 'smart' else 'convert'} its older posts "
                   "now: a range (start link to end link) or continue (start link, then also every new post).\n"
                   "For daily times use 🕒 Old Post Schedule. New posts are captured automatically; both can run together."
                   if srcs else f"{note}\nAdd a source first.", kb(*rows, nav("sf:s2c" if org["kind"] == "advance" else "sf")))


async def bf_screen(ctx, src_id, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    src = next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == src_id), None)
    if not src:
        return await old_screen(ctx)
    bf = await ctx.repo.last_backfill(org["_id"], src["chat_id"])
    rows, lines = [], [f"📡 {html.escape(src['title'])}"]
    if bf:
        jobs = await ctx.repo.job_counts(backfill_id=bf["_id"])
        if org["kind"] == "smart":  # no converter: queued posts wait for the destination times
            waiting = await ctx.repo.db.queue.count_documents({"backfill_id": bf["_id"], "status": "pending"})
            posted = await ctx.repo.db.queue.count_documents({"backfill_id": bf["_id"], "status": "done"})
            tail = [f"📦 Waiting to be posted {waiting} • ✅ Posted {posted}",
                    "ℹ️ More old posts are queued as the waiting ones go out."]
        else:
            tail = [f"🔁 Converting {jobs['pending'] + jobs['sending']} • ✅ Done {jobs['done']} • "
                    f"⚠️ Skipped {jobs['skipped']} • ❌ Failed {jobs['failed']}"]
        follow = bool(bf.get("follow")) and not bf["end_id"]
        end = "♾ continue (new posts too)" if follow else (bf["end_id"] or "latest")
        lines += [f"{ {'running': '▶️ Running', 'paused': '⏸ Paused', 'done': '✅ Scan finished'}[bf['status']] } "
                  f"• from {bf['start_id']} to {end}",
                  f"🔎 Scanned {bf['scanned']} • position {max(bf['cursor'], 0)}",
                  f"➕ Queued {bf['queued']} • 🚫 Filtered {bf['filtered']} • ♻️ Duplicate/already done {bf['duplicate']}",
                  *tail]
        if not org["enabled"] and bf["status"] == "running":
            lines.append("⏸ Source ➜ Converter is OFF, so this run waits." if org["kind"] == "advance"
                         else "⏸ The organisation is paused, so this run waits.")
        if bf["status"] == "running":
            rows.append([btn("⏸ Pause", f"ao:bfp:{bf['_id']}"), btn("⏹ Cancel", f"ao:bfx:{bf['_id']}")])
        elif bf["status"] == "paused":
            rows.append([btn("▶️ Resume", f"ao:bfr:{bf['_id']}"), btn("⏹ Cancel", f"ao:bfx:{bf['_id']}")])
    else:
        lines.append("No old-post run yet.")
    if not bf or bf["status"] == "done":
        rows.append([btn("➕ New old-posts run", f"ao:bfnew:{src_id}")])
    rows.append([btn("🔄 Refresh", f"ao:bf:{src_id}")])
    await ctx.show("Old Posts", note + "\n" + "\n".join(lines), kb(*rows, nav("ao:old")))


async def start_run(ctx, org, src, start_id: int, end_id, follow: bool = False):
    async with _run_lock:  # a double tap must not create two runs
        ok = await ctx.repo.create_backfill(org, src, start_id, end_id, follow)
    note = "✅ Old-posts run started." if ok else "A run for this source is already active."
    await bf_screen(ctx, src["_id"], note)


async def link_ok(ctx, chat_ref, src) -> bool:
    if chat_ref is None:
        return True
    if isinstance(chat_ref, int):
        return chat_ref == src["chat_id"]
    try:
        return (await ctx.client.get_chat(chat_ref)).id == src["chat_id"]
    except Exception:
        return False


async def read_start(ctx, org, state, raw):
    src = next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == state["src"]), None)
    chat_ref, mid = parse_ref(raw)
    if not src or mid < 1:
        return "Send a post link or a message ID."
    if not await link_ok(ctx, chat_ref, src):
        return "That link is from a different channel than the selected source."
    await ask(ctx, "bf_end", f"ao:bf:{src['_id']}", src=src["_id"], start=mid)


async def read_end(ctx, org, state, raw):
    src = next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == state["src"]), None)
    chat_ref, mid = parse_ref(raw)
    if not src or mid < 1:
        return "Send a post link or a message ID."
    if mid < state["start"]:
        return f"The end must not be before the start ({state['start']})."
    if not await link_ok(ctx, chat_ref, src):
        return "That link is from a different channel than the selected source."
    await ctx.repo.clear_state(ctx.uid)
    await start_run(ctx, org, src, state["start"], mid)
