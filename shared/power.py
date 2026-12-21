"""The main ON / OFF switch (Smart: one switch, Advance: Source -> Converter switch)."""
import html

from advance.step1_source_to_converter import s2c
from shared.common import current
from shared.home import home


async def power(ctx):
    """Smart: the one switch. Advance: the Source -> Converter switch (part 1)."""
    org, _ = await current(ctx)
    if not org["enabled"]:
        if org["kind"] == "smart":  # no engine channel: a source and a destination are enough
            if not await ctx.repo.sources(org["_id"]) or not await ctx.repo.destinations(org["_id"]):
                return await ctx.alert("Add at least one source and one destination first.")
        elif not await ctx.repo.sources(org["_id"]):
            return await ctx.alert("Add at least one source first (Sources).")
        elif not await ctx.repo.engine(org["_id"]):
            return await ctx.alert("Set an engine channel first (Converter ➜ Destination ▸ Engines).")
        if org["kind"] == "advance":
            if not (org.get("options") or {}).get("conv_key"):
                return await ctx.alert("Set the converter bot first (Converter).")
        if not await ctx.repo.session_of(ctx.uid):
            return await ctx.alert("Log in first (🔑 Login on the Home screen).")
        await ctx.repo.reset_seen(org["_id"])
        off = await ctx.repo.enable_exclusive(org)  # only ONE forwarding runs at a time
        note = "⚠️ Switched OFF (only one forwarding runs at a time): " + ", ".join(
            html.escape(n) for n in off) if off else ""
        return await (s2c if org["kind"] == "advance" else home)(ctx, note)
    await ctx.repo.toggle_org(org["_id"])
    await (s2c if org["kind"] == "advance" else home)(ctx)
