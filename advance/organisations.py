"""Advance: organisation list, organisation home, rename / delete."""
import html

from utils.card import tree
from utils.status import mark
from utils.ui import btn, kb, nav


async def advance_home(ctx, org, opts, note=""):
    """Advance: THREE main buttons, one per hop: (1) Source ➜ Converter bot, (2) Converter ➜ Engine channel,
    (3) Engine ➜ Destination channel. Each hop screen holds its own features."""
    sources = await ctx.repo.sources(org["_id"])
    conv = (org.get("options") or {}).get("conv_bot")
    jobs = await ctx.repo.job_counts(org_id=org["_id"])
    engines = await ctx.repo.engines(org["_id"])
    dests = await ctx.repo.destinations(org["_id"])
    times = sum([len(await ctx.repo.times_of(d["_id"])) for d in dests])
    s_on, d_on = bool(org["enabled"]), bool(org.get("dest_on"))
    lines = [f"{mark(s_on)} ① Source ➜ Converter bot: {'ON' if s_on else 'OFF'}\n"
             f"    📡 {len(sources)} sources • 🤖 {html.escape(conv) if conv else 'converter not set'}",
             f"② Converter ➜ Engine channel\n"
             f"    🛢 {len(engines)} engines • 🔁 {jobs['pending'] + jobs['sending']} waiting • {jobs['failed']} failed",
             f"{mark(d_on)} ③ Engine ➜ Destination channel: {'ON' if d_on else 'OFF'}\n"
             f"    🎯 {len(dests)} destinations • 🕒 {times} times"]
    rows = [[btn(f"{mark(s_on)} ① Source ➜ Converter bot", "sf:s2c")],
            [btn("② Converter ➜ Engine channel", "sf:c2e")],
            [btn(f"{mark(d_on)} ③ Engine ➜ Destination channel", "sf:c2d")]]
    body = (f"{note}\n" if note else "") + tree(lines)
    await ctx.show(org["name"], body, kb(*rows, nav("af")))


# ---------- list ----------
async def listing(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    await ctx.router.converter.sessions.login_cancel(ctx.uid)
    orgs = await ctx.repo.advance_orgs(ctx.uid)
    has = bool(await ctx.repo.session_of(ctx.uid))
    rows = [[btn(f"{mark(o['enabled'] or o.get('dest_on', False))} {o['name'][:32]}", f"sf@{o['seq']}")] for o in orgs[:40]]
    body = (f"{note}\n" if note else "") + (
        f"🏢 Organisations: {len(orgs)}\n🔑 Account session: {mark(has)}"
        + ("" if has else "\nAdd it first: it is used to talk to converter bots."))
    await ctx.show("Advance Forwarding", body, kb(
        *rows, [btn("➕ Add Organisation", "ao:add")],
        [btn("🔑 Account session", "ao:sess")], nav()))


# ---------- organisation settings ----------
async def cfg_screen(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    await ctx.show("Organisation", f"{note}\n{html.escape(org['name'])}\n{mark(org['enabled'])} Source ➜ Converter • "
                   f"{mark(bool(org.get('dest_on')))} Converter ➜ Destination\nEach part has its own switch.",
                   kb([btn("✏️ Rename", "ao:ask:rename"), btn("🗑 Delete", "ao:del")], nav("sf:s2c")))
