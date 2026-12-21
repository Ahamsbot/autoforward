"""Button map of the 'ao' / 'af' menus (Advance organisations) and their typed-input handler."""
import html

from advance.organisations import cfg_screen, listing
from advance.step1_source_to_converter import converter_screen, PRESETS, save_converter, test_converter
from converter.service import conv_opts
from shared.common import oid
from shared.home import home
from shared.input_prompts import ask, NAME, PROMPTS
from shared.old_posts import bf_screen, old_screen, read_end, read_start, start_run
from user.login import login_step, session_screen
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


SMART_ACTIONS = ("old", "bf", "bfnew", "bfbeg", "bflat", "bfcont", "bfp", "bfr", "bfx")  # old posts also work for Smart


async def route(ctx):
    action, *args = ctx.args or ("list",)
    arg = args[0] if args else ""
    if ctx.org_seq is None and action not in SMART_ACTIONS:  # list-level actions
        if action == "list":
            return await listing(ctx)
        if action == "add":
            return await ask(ctx, "name", "af")
        if action == "sess":
            return await session_screen(ctx)
        if action == "ask" and arg in ("session", "phone"):
            return await ask(ctx, arg, "ao:sess")
        if action == "sessdel":
            await ctx.repo.drop_session(ctx.uid)
            await ctx.router.converter.sessions.drop(ctx.uid)
            await ctx.router.converter.gateway.forget(ctx.uid)
            for o in await ctx.repo.advance_orgs(ctx.uid):  # nothing can run without the account
                if o["enabled"]:
                    await ctx.repo.toggle_org(o["_id"])
                if o.get("dest_on"):
                    await ctx.repo.toggle_dest(o["_id"])
            return await session_screen(ctx, "🗑 Removed. Advance organisations are paused.")
        return await listing(ctx)
    org = await ctx.org()
    if action == "cv":
        return await converter_screen(ctx)
    if action == "cvtest":
        return await test_converter(ctx)
    if action == "ask" and arg in ("cvbot", "rename"):
        return await ask(ctx, arg, "ao:cv" if arg == "cvbot" else "ao:cfg")
    if action == "p" and len(args) == 2 and args[0] in PRESETS and args[1].isdecimal() \
            and int(args[1]) in PRESETS[args[0]][2]:
        await ctx.repo.set_option(org["_id"], PRESETS[args[0]][0], int(args[1]))
        return await converter_screen(ctx)
    if action == "tag":  # source-channel forward tag on posts sent to the converter: ON / OFF
        await ctx.repo.set_option(org["_id"], "conv_tag", not conv_opts(org)["conv_tag"])
        return await converter_screen(ctx)
    if action == "retry":
        n = await ctx.repo.retry_failed(org["_id"])
        return await converter_screen(ctx, f"🔄 {n} post(s) will be converted again.")
    if action == "old":
        return await old_screen(ctx)
    if action == "cfg":
        return await cfg_screen(ctx)
    if action == "del":
        return await ctx.show("Delete?", f"Delete {html.escape(org['name'])} with its sources, engine, "
                              "destinations, queue and settings? This cannot be undone.",
                              kb([btn("✅ Yes, delete", "ao:delyes"), btn("❌ No", "ao:cfg")], nav("ao:cfg")))
    if action == "delyes":
        await ctx.repo.delete_org(org)
        ctx.org_seq = None
        return await listing(ctx, "🗑 Organisation deleted.")
    if action in ("bf", "bfnew") and oid(arg):
        src = next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == oid(arg)), None)
        if not src:
            return await old_screen(ctx, "Source not found.")
        if action == "bf":
            return await bf_screen(ctx, src["_id"])
        if await ctx.repo.active_backfill(org["_id"], src["chat_id"]):
            return await bf_screen(ctx, src["_id"], "A run for this source is already active.")
        return await ask(ctx, "bf_start", f"ao:bf:{src['_id']}", src=src["_id"])
    if action in ("bfbeg", "bflat", "bfcont"):
        state = await ctx.repo.take_state(ctx.uid, kind="adv")
        field = state and state["field"]
        src = state and next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == state["src"]), None)
        if not src or (action == "bfbeg") != (field == "bf_start"):
            return await ctx.alert("Old button. Open Old posts again.")
        if action == "bfbeg":
            return await ask(ctx, "bf_end", f"ao:bf:{src['_id']}", src=src["_id"], start=1)
        return await start_run(ctx, org, src, state["start"], None, follow=action == "bfcont")
    if action in ("bfp", "bfr", "bfx") and oid(arg):
        bf = await ctx.repo.backfill(oid(arg))
        if not bf or bf["org_id"] != org["_id"]:
            return await old_screen(ctx)
        if action == "bfx":
            await ctx.repo.cancel_backfill(bf)
        elif bf["status"] != "done":
            await ctx.repo.set_backfill(bf["_id"], status="paused" if action == "bfp" else "running")
        src = next((s for s in await ctx.repo.sources(org["_id"]) if s["chat_id"] == bf["source_chat_id"]), None)
        return await (bf_screen(ctx, src["_id"]) if src else old_screen(ctx))
    await ctx.alert("Old button. Open the menu again.")


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "adv"})
    if not state or state["expires_at"] <= now_utc():
        await ctx.repo.clear_state(ctx.uid)
        old_run = bool(state) and str(state["field"]).startswith("bf_")  # Smart: old-posts input
        return await listing(ctx, "⌛ Input timed out.") if ctx.org_seq is None and not old_run \
            else await home(ctx, "⌛ Input timed out.")
    field, raw, error = state["field"], str(ctx.message.text or "").strip(), None
    org = await ctx.org() if ctx.org_seq is not None or field.startswith("bf_") else None
    if field == "name":
        if not NAME.fullmatch(raw):
            error = "Use 1 to 40 characters, no < > &."
        else:
            new = await ctx.repo.new_org(ctx.uid, raw)
            ctx.org_seq = new["seq"]
            return await home(ctx, "✅ Organisation created. Add sources, an engine, the converter and destinations.")
    elif field == "rename":
        if not NAME.fullmatch(raw):
            error = "Use 1 to 40 characters, no < > &."
        else:
            await ctx.repo.rename_org(org["_id"], raw)
            return await cfg_screen(ctx, "✅ Renamed.")
    elif field == "session":
        try:
            await ctx.message.delete()
        except Exception:
            pass
        try:
            name = await ctx.router.converter.sessions.validate(raw)
        except ValueError as e:
            error = str(e)
        else:
            await ctx.router.converter.sessions.drop(ctx.uid)  # replace a running one
            await ctx.repo.save_session(ctx.uid, raw)
            await ctx.repo.clear_state(ctx.uid)
            return await session_screen(ctx, f"✅ Connected as {html.escape(name)}.")
    elif field in ("phone", "code", "password"):
        try:
            await ctx.message.delete()
        except Exception:
            pass
        error = await login_step(ctx, field, raw)
        if not error:
            return
    elif field == "cvbot":
        error = await save_converter(ctx, org)
        if not error:
            return await converter_screen(ctx, "✅ Saved.")
    elif field == "bf_start":
        error = await read_start(ctx, org, state, raw)
        if not error:
            return
    elif field == "bf_end":
        error = await read_end(ctx, org, state, raw)
        if not error:
            return
    back = {"name": "af", "session": "ao:sess", "phone": "ao:sess", "code": "ao:sess", "password": "ao:sess",
            "rename": "ao:cfg", "cvbot": "ao:cv"}.get(field, "ao:old")
    await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}", kb([btn("❌ Cancel", back)], nav()))


def register(router, _scheduler):
    router.callback("af", listing)
    router.callback("ao", route)
    router.inputs["adv"] = on_input
