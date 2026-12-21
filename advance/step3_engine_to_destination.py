"""ADVANCE STEP 3: Engine -> Destination channel (hop screen + destination switch)."""
import html

from shared.common import _hop_tail, current, notify_btn, notify_label
from shared.home import home
from utils.card import tree
from utils.status import mark
from utils.ui import btn, kb, nav


async def c2d(ctx, note=""):
    """Advance hop 3: Engine ➜ Destination channel (destinations, times, notification, forward tag, batch message)."""
    await ctx.repo.clear_state(ctx.uid)
    org, opts = await current(ctx)
    if org["kind"] != "advance":
        return await home(ctx)
    dests = await ctx.repo.destinations(org["_id"])
    counts = [len(await ctx.repo.times_of(d["_id"])) for d in dests]
    live, tag = bool(org.get("dest_on")), bool(opts.get("dest_tag"))
    lines = [f"{mark(live)} Engine ➜ Destination channel: {'ON' if live else 'OFF'}",
             f"🎯 Destinations: {len(dests)} • 🕒 Times: {sum(counts)}",
             f"🏷 Forward tag: {mark(tag)} {'ON (posts go out as forwards)' if tag else 'OFF (plain copies)'}",
             notify_label(opts)]
    if any(n == 0 for n in counts):
        lines.append("⚡ A destination without a time gets its posts at once. Add a time to send on schedule.")
    rows = [[btn(f"{mark(live)} Engine ➜ Destination {'ON' if live else 'OFF'}", "sf:dpower")],
            [btn("🎯 Destinations", "ds"), btn("💬 Batch Message", "cl")],
            [btn(f"{mark(tag)} Forward Tag {'ON' if tag else 'OFF'}", "sf:tag"), notify_btn(opts, "sf:notify")],
            _hop_tail()]
    await ctx.show("Engine ➜ Destination channel", (f"{note}\n" if note else "") + tree(lines), kb(*rows, nav("sf")))


async def dpower(ctx):
    """Advance part 2: the Converter -> Destination switch."""
    org, _ = await current(ctx)
    if org["kind"] != "advance":
        return await home(ctx)
    if not org.get("dest_on"):
        if not await ctx.repo.engine(org["_id"]):
            return await ctx.alert("Set an engine channel first (Engines).")
        if not await ctx.repo.destinations(org["_id"]):
            return await ctx.alert("Add at least one destination first (Destinations).")
        if not await ctx.repo.session_of(ctx.uid):
            return await ctx.alert("Log in first (🔑 Login on the Home screen).")
        off = await ctx.repo.enable_exclusive(org, "dest_on")  # only ONE forwarding runs at a time
        note = "⚠️ Switched OFF (only one forwarding runs at a time): " + ", ".join(
            html.escape(n) for n in off) if off else ""
        return await c2d(ctx, note)
    await ctx.repo.toggle_dest(org["_id"])
    await c2d(ctx)
