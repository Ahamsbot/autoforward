"""Button map of the 'sf' menus (Smart + Advance organisation screens) and their typed-input handler."""
from advance.step1_source_to_converter import s2c
from advance.step2_converter_to_engine import c2e, engine_screen
from advance.step3_engine_to_destination import c2d, dpower
from forwarding.adapter import entities_to_dicts
from pipeline.process import MEDIA_TYPES
from pipeline.text import strip_edges
from shared import chat_picker as chats
from shared.channels import check_channel, link_channel, save_channel
from shared.common import conv_tag_of, current, cycle_notify, number, oid
from shared.features import ask, feature, features, is_link, list_screen, LISTS, media_screen, PROMPTS, TOGGLES
from shared.home import home
from shared.power import power
from shared.sources import source_settings, sources_screen
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


async def unlink(ctx, org, field: str, item_id):
    if field == "source":
        await ctx.repo.forget_source(org["_id"], item_id)
        await ctx.repo.remove_item("sources", org["_id"], item_id)
    else:
        engine = await ctx.repo.db.engines.find_one({"_id": item_id, "org_id": org["_id"]})
        if engine:
            eb_run = await ctx.repo.active_eb_run(org["_id"], engine["chat_id"])
            if eb_run:
                await ctx.repo.cancel_eb_run(eb_run)
            await ctx.repo.remove_engine(org, engine)
    has_engine = org["kind"] == "smart" or bool(await ctx.repo.engine(org["_id"]))
    if not await ctx.repo.sources(org["_id"]) or not has_engine:
        if org["enabled"]:
            await ctx.repo.toggle_org(org["_id"])
    if org["kind"] == "advance" and not has_engine and org.get("dest_on"):
        await ctx.repo.toggle_dest(org["_id"])


async def toggle_channel(ctx, field: str, chat_id: int, page: int):
    org, _ = await current(ctx)
    screen = sources_screen if field == "source" else engine_screen
    if field == "source":
        have = next((s for s in await ctx.repo.sources(org["_id"]) if s["chat_id"] == chat_id), None)
    else:
        have = await ctx.repo.engine_by_chat(org["_id"], chat_id)
    if have:
        await unlink(ctx, org, field, have["_id"])
        return await screen(ctx, "❌ Removed.", page)
    chat, error = await check_channel(ctx, chat_id, field == "engine", groups=True)
    error = error or await link_channel(ctx, org, field, chat)
    if error:
        return await ctx.alert(error[:190])
    await screen(ctx, "✅ Selected.", page)


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "smart"})
    if not state:  # a second message arrived while the first was being handled
        return
    field = state["field"]
    if state["expires_at"] <= now_utc():
        return await home(ctx, "⌛ Input timed out.")
    org, _ = await current(ctx)
    raw = str(ctx.message.text or "")
    lines = list(dict.fromkeys(x.strip() for x in raw.splitlines() if x.strip()))
    error = None
    if field in ("source", "engine"):
        error = await save_channel(ctx, org, field)
    elif field in ("header", "footer"):
        if not raw.strip() or len(raw) > 500:
            error = "Send 1 to 500 characters of text."
        else:
            text, ents = strip_edges(raw, entities_to_dicts(raw, ctx.message.entities))
            ents = [{k: v for k, v in e.items() if k != "src"} | (
                {"custom_emoji_id": e["src"].custom_emoji_id} if e["type"] == "CUSTOM_EMOJI" else {})
                for e in ents]
            await ctx.repo.set_option(org["_id"], field, {"text": text, "ents": ents})
            await ctx.repo.set_option(org["_id"], f"{field}_on", True)
    elif field == "allink":
        if not is_link(raw.strip()):
            error = "That is not a valid link."
        else:
            await ctx.repo.set_option(org["_id"], "replace_all_link", raw.strip())
    elif field == "replace":
        pairs = [[p.strip() for p in line.split("=>")] for line in lines]
        if not pairs or any(len(p) != 2 or not all(map(is_link, p)) for p in pairs):
            error = "Every line must be: old => new (both links or domains)."
        else:
            await ctx.repo.add_items(org, field, pairs)
    else:
        valid = is_link if field.endswith("_link") else (lambda v: len(v) <= 100)
        if not lines or not all(map(valid, lines)):
            error = "Invalid entry (words: max 100 characters; links: domain or URL)."
        else:
            await ctx.repo.add_items(org, field, lines)
    if error:  # keep waiting so the user can retry
        where = {"source": "sf:src", "engine": "sf:eng", "allink": "sf:f:replace"}.get(field) or (
            f"sf:list:{field}:0" if field in LISTS else f"sf:f:{field}")
        return await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}",
                              kb([btn("❌ Cancel", where)], nav()))
    note = "✅ Saved."
    if field == "source":
        await sources_screen(ctx, note)
    elif field == "engine":
        await engine_screen(ctx, note)
    elif field in LISTS:
        await list_screen(ctx, field, 0, note)
    else:
        await feature(ctx, "replace" if field == "allink" else field, note)


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    if action in ("eng", "teng", "se", "sq", "st", "rmeng") or (action == "ref" and arg == "eng") \
            or (action == "ask" and arg == "engine"):
        if (await ctx.org())["kind"] == "smart":  # Smart has no engine channel: an old button just opens the home
            return await home(ctx)
    simple = {"home": home, "power": power, "dpower": dpower, "s2c": s2c, "c2e": c2e, "c2d": c2d,
              "src": sources_screen, "eng": engine_screen,
              "features": features, "media": media_screen}
    if action in ("src", "eng"):
        return await simple[action](ctx, page=number(arg))
    if action in simple:
        return await simple[action](ctx)
    if action == "ref" and arg in ("src", "eng"):
        chats.refresh(ctx.uid)
        return await simple[arg](ctx)
    if action in ("tsrc", "teng") and len(args) == 2 and number(arg):
        return await toggle_channel(ctx, "source" if action == "tsrc" else "engine", number(arg), number(args[1]))
    org, opts = await current(ctx)
    if action == "tag":  # forward tag of the LAST hop: source (Smart) / engine (Advance) -> destination
        await ctx.repo.set_option(org["_id"], "dest_tag", not opts.get("dest_tag", False))
        return await (c2d if org["kind"] == "advance" else home)(ctx)
    if action == "ctag" and org["kind"] == "advance":  # forward tag of the FIRST hop: source -> converter
        await ctx.repo.set_option(org["_id"], "conv_tag", not conv_tag_of(org))
        return await s2c(ctx)
    if action == "notify":  # silent / last post only / all posts
        await cycle_notify(ctx, org)
        return await (c2d if org["kind"] == "advance" else home)(ctx)
    if action == "se" and oid(arg):  # source settings: engine + forward tag
        return await source_settings(ctx, oid(arg))
    if action == "sq" and len(args) == 2 and oid(arg) and number(args[1]):  # source -> engine
        if await ctx.repo.engine_by_chat(org["_id"], number(args[1])):
            await ctx.repo.set_source_engine(org["_id"], oid(arg), number(args[1]))
        return await source_settings(ctx, oid(arg), "✅ Engine saved.")
    if action == "st" and oid(arg):  # forward tag of a backup-channel source
        src = next((x for x in await ctx.repo.sources(org["_id"]) if x["_id"] == oid(arg)), None)
        if src and src.get("backup_src"):
            now = src["fwd_tag"] if src.get("fwd_tag") is not None else conv_tag_of(org)
            await ctx.repo.set_source_option(org["_id"], src["_id"], fwd_tag=not now)
        return await source_settings(ctx, oid(arg))
    if action == "f" and arg in TOGGLES:
        return await feature(ctx, arg)
    if action == "t" and arg in TOGGLES:
        key = TOGGLES[arg][0]
        await ctx.repo.set_option(org["_id"], key, not opts[key])
        return await feature(ctx, arg)
    if action == "all":
        if not opts["replace_all_link"]:
            return await ctx.alert("Set the ALL-link first.")
        await ctx.repo.set_option(org["_id"], "replace_all_on", not opts["replace_all_on"])
        return await feature(ctx, "replace")
    if action == "m" and arg in MEDIA_TYPES:
        await ctx.repo.set_option(org["_id"], "media", {**opts["media"], arg: not opts["media"][arg]})
        return await media_screen(ctx)
    if action == "ask" and arg in PROMPTS:
        return await ask(ctx, arg)
    if action == "clear" and arg in ("header", "footer"):
        await ctx.repo.set_option(org["_id"], arg, None)
        await ctx.repo.set_option(org["_id"], f"{arg}_on", False)
        return await feature(ctx, arg, "🗑 Cleared.")
    if action == "list" and arg in LISTS and len(args) == 2 and args[1].isdigit():
        return await list_screen(ctx, arg, int(args[1]))
    if action == "rm" and arg in LISTS and len(args) == 2 and oid(args[1]):
        await ctx.repo.remove_item("filters", org["_id"], oid(args[1]))
        return await list_screen(ctx, arg, 0, "🗑 Removed.")
    if action in ("rmsrc", "rmeng") and oid(arg):  # buttons on old messages
        await unlink(ctx, org, "source" if action == "rmsrc" else "engine", oid(arg))
        return await (sources_screen if action == "rmsrc" else engine_screen)(ctx, "❌ Removed.")
    await ctx.alert("Old button. Open the menu again.")


def register(router, _scheduler):
    router.callback("sf", route)
    router.inputs["smart"] = on_input
