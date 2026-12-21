"""SMART FORWARDING home screen (source -> destination). Everything else it uses is in shared/."""
from pipeline.process import MEDIA_TYPES
from shared.common import notify_btn, notify_label
from shared.features import MEDIA_NAMES, TOGGLES
from utils.card import tree
from utils.status import mark
from utils.ui import btn, kb, nav


async def smart_home(ctx, org, opts, note=""):
    """Smart: source -> destination (no engine, no converter). Time schedule and old-post schedule included."""
    sources = await ctx.repo.sources(org["_id"])
    on = " ".join(f"{mark(opts[k])}{t}" for k, t, _ in TOGGLES.values())
    media = " ".join(f"{mark(opts['media'][k])}{MEDIA_NAMES[k]}" for k in MEDIA_TYPES)
    tag = bool(opts.get("dest_tag"))
    dests = await ctx.repo.destinations(org["_id"])
    counts = [len(await ctx.repo.times_of(d["_id"])) for d in dests]
    lines = [f"📡 Sources: {len(sources)}", f"🎯 Destinations: {len(dests)} • 🕒 Times: {sum(counts)}",
             f"🏷 Forward tag: {mark(tag)} {'ON (posts go out as forwards)' if tag else 'OFF (plain copies)'}",
             f"{notify_label(opts)}"]
    if any(n == 0 for n in counts):
        lines.append("⚡ A destination without a time gets its posts at once. Add a time to send on schedule.")
    rows = [[btn(f"{mark(org['enabled'])} Smart Forwarding", "sf:power")],
            [btn("📡 Sources", "sf:src"), btn("🎯 Destinations", "ds")],
            [btn("🗂 Old posts", "ao:old"), btn("🕒 Old Post Schedule", "os")],
            [btn("🧩 Features", "sf:features"), btn("🎨 Media FX", "fx")],
            [btn(f"{mark(tag)} Forward Tag {'ON' if tag else 'OFF'}", "sf:tag"), notify_btn(opts, "sf:notify")],
            [btn("💬 Batch Message", "cl")]]
    lines += [f"🧩 {on}", f"🎞 {media}"]
    body = (f"{note}\n" if note else "") + tree(lines)
    await ctx.show("Smart Forwarding", body, kb(*rows, nav("home")))
