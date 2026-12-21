"""Destinations: channels, times, post count, priority (used by Smart and Advance)."""
import asyncio
import html
import logging
import re

from db.dispatch_repo import BATCH, mode_of, SAME
from dispatch import closer, slots
from forwarding.adapter import to_post
from shared import chat_picker as chats
from shared.channels import check_channel, resolve_channel
from shared.common import cycle_notify, number, oid
from utils.status import mark
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


NOTIFY_TEXT = {"off": ("🔕", "Silent"), "last": ("🔔", "Last post only"), "all": ("🔔", "All posts")}


WAIT = 300


MAX_COUNT = 100


log = logging.getLogger("destinations")


_slot_lock = asyncio.Lock()  # two saves at once cannot both pass the gap check


async def smart(ctx):
    return await ctx.org()


async def org_rows(ctx, org) -> list:
    """Organisation-wide switches: same/different batch, caption, batch message."""
    mode, caption = mode_of(org), org.get("options", {}).get("caption_on", True)
    tag = bool((org.get("options") or {}).get("dest_tag"))
    return [[btn(f"{mark(mode == SAME)} Same post", "ds:mode:same"),
             btn(f"{mark(mode == BATCH)} Different batch", "ds:mode:batch")],
            [btn(f"{mark(caption)} Caption", "ds:cap"), btn(f"{mark(tag)} Forward tag {'ON' if tag else 'OFF'}", "ds:tag")],
            [btn("{} Notification: {}".format(*NOTIFY_TEXT.get(
                (org.get("options") or {}).get("dest_notify", "off"), NOTIFY_TEXT["off"])), "ds:notify")],
            *(await batch_row(ctx, org))]


async def direct_home(ctx, org, note="", page=0):
    """Smart Forwarding: no engine channel. Every source feeds every destination of the organisation."""
    mode = mode_of(org)
    info = ("Every destination gets the same posts, in the same order." if mode == SAME
            else "Each post goes to one destination only. #1 is served first.")
    dests = await ctx.repo.destinations(org["_id"])
    selected = {d["chat_id"]: d["title"] for d in dests}
    settings = {d["chat_id"]: btn(f"⚙️ #{n + 1}", f"ds:d:{d['_id']}") for n, d in enumerate(dests)}
    rows = await chats.pick_rows(ctx, selected, "ds:tgs", page, "ds:home", settings.get)
    await ctx.show("Destinations", f"{note}\n{info}\n🎯 Selected: {len(selected)}\n"
                   "Tap to select ✅ / remove ❌. ⚙️ = time & priority.", kb(
        *rows, [btn("➕ Add by ID / forward", "ds:ask:dest"), btn("🔄 Refresh", "ds:ref:0")],
        *(await org_rows(ctx, org)), nav("sf")))


async def toggle_dest_direct(ctx, org, chat_id: int, page: int):
    dest = next((d for d in await ctx.repo.destinations(org["_id"]) if d["chat_id"] == chat_id), None)
    if dest:
        if await ctx.repo.times_of(dest["_id"]):  # saved times would be lost: ask first
            return await ctx.show("Remove?", f"Remove {html.escape(dest['title'])} and its times?", kb(
                [btn("✅ Yes, remove", f"ds:rm:{dest['_id']}"), btn("❌ No", "ds")], nav("ds")))
        await ctx.repo.remove_destination(org["_id"], dest["_id"])
        return await home(ctx, "❌ Removed.", page)
    chat, error = await check_channel(ctx, chat_id, True, groups=True)
    error = error or await link_dest(ctx, org, chat)
    if error:
        return await ctx.alert(error[:190])
    await home(ctx, "✅ Selected.", page)


async def home(ctx, note="", page=0, engine_chat=None):
    await ctx.repo.clear_state(ctx.uid)
    org = await smart(ctx)
    if org["kind"] == "smart":
        return await direct_home(ctx, org, note, page)
    engines = await ctx.repo.engines(org["_id"])
    mode = mode_of(org)
    info = ("Every destination gets the same posts, in the same order." if mode == SAME
            else "Each post goes to one destination only. #1 is served first.")
    if not engines:
        return await ctx.show("Destinations", f"{note}\nSet an Engine channel first (🛢 Engines).",
                              kb(*(await org_rows(ctx, org)), nav("sf:c2d")))
    chosen = next((e for e in engines if e["chat_id"] == engine_chat), None)
    if not chosen and len(engines) == 1:
        chosen = engines[0]
    if not chosen:  # step 1: which engine channel?
        rows = []
        for e in engines[:30]:
            n = len(await ctx.repo.destinations_of_engine(org["_id"], e["chat_id"]))
            rows.append([btn(f"🛢 {e['title'][:30]} • 🎯 {n}", f"ds:e:{e['chat_id']}:0")])
        return await ctx.show("Destinations", f"{note}\n{info}\n1️⃣ First pick the ENGINE channel, then select its "
                              "destination channels.", kb(*rows, *(await org_rows(ctx, org)), nav("sf:c2d")))
    eng = chosen["chat_id"]  # step 2: destination channels of this engine
    dests = await ctx.repo.destinations_of_engine(org["_id"], eng)
    selected = {d["chat_id"]: d["title"] for d in dests}
    settings = {d["chat_id"]: btn(f"⚙️ #{n + 1}", f"ds:d:{d['_id']}") for n, d in enumerate(dests)}
    rows = await chats.pick_rows(ctx, selected, f"ds:tg:{eng}", page, f"ds:e:{eng}", settings.get)
    head = f"🛢 Engine: {html.escape(chosen['title'])}" + ("" if len(engines) == 1 else "  (change: Back)")
    await ctx.show("Destinations", f"{note}\n{head}\n{info}\n🎯 Selected: {len(selected)}\n"
                   "Tap to select ✅ / remove ❌. ⚙️ = time & priority.", kb(
        *rows, [btn("➕ Add by ID / forward", f"ds:ask:dest:{eng}"), btn("🔄 Refresh", f"ds:ref:{eng}")],
        *(await org_rows(ctx, org)),
        [btn("▶️ Start from engine post", f"ds:ask:start:{eng}")], nav("ds" if len(engines) > 1 else "sf:c2d")))


async def batch_row(ctx, org) -> list:
    on = (await closer.load(ctx.repo, org))["on"]
    return [[btn(f"{mark(on)} 💬 Batch Message", "ds:bm")]]


async def set_start(ctx, org, engine_chat=None):
    """None on success, else the error text. engine_chat: the engine this start point belongs to."""
    engine = await ctx.repo.engine_of(org["_id"], engine_chat)
    if not engine:
        return "Set the Engine channel first."
    chat_id, m = engine["chat_id"], ctx.message
    text = str(m.text or "").strip()
    origin = getattr(m, "forward_from_chat", None)
    if origin:
        if origin.id != chat_id:
            return "That post is not from your Engine channel."
        start = m.forward_from_message_id
    else:
        link = re.search(r"t\.me/(?:c/(\d+)|[A-Za-z]\w+)/(?:\d+/)?(\d+)", text)
        if link and link[1] and int("-100" + link[1]) != chat_id:
            return "That link is not from your Engine channel."
        start = int(link[2]) if link else int(text) if text.isdecimal() else 0
    if not start:
        return "Send the post link, forward the post, or send its message ID."
    client = await ctx.router.converter.sessions.get(org["owner_id"])
    msgs, first, empty = [], start, 0
    while empty < 5 and len(msgs) < 5000:  # 500 missing IDs in a row = end of channel
        got = await client.get_messages(chat_id, list(range(first, first + 100)))
        got = [x for x in got if not getattr(x, "empty", False)]
        empty = 0 if got else empty + 1
        msgs += [x for x in got if not getattr(x, "service", None)]
        first += 100
    units, group = [], None
    for x in sorted(msgs, key=lambda x: x.id):
        kind = to_post(x).kind
        if kind == "other":
            continue
        if units and x.media_group_id and x.media_group_id == group:
            units[-1][0].append(x.id)
            units[-1][1].append(kind)
        else:
            units.append(([x.id], [kind]))
        group = x.media_group_id
    if not units:
        return "No posts found from that ID."
    await ctx.repo.start_from(org, chat_id, start, units)
    ctx.started, ctx.start_engine = len(units), chat_id


async def detail(ctx, dest_id, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await smart(ctx)
    dest = await ctx.repo.destination(dest_id)
    if not dest or dest["org_id"] != org["_id"]:
        return await home(ctx)
    times = await ctx.repo.times_of(dest_id)
    eng = None if org["kind"] == "smart" else await ctx.repo.dest_engine_chat(dest)
    engine = await ctx.repo.engine_by_chat(org["_id"], eng) if eng else None
    engine_line = "" if org["kind"] == "smart" else f"🛢 Engine: {html.escape(engine['title']) if engine else 'Not set'}\n"
    rows = [[btn(f"🗑 {slots.fmt_minute(t['minute'])} • {t['count']} posts", f"ds:rmt:{t['_id']}:{dest_id}")]
            for t in times]
    await ctx.show("Destination", f"{note}\n🎯 {html.escape(dest['title'])}\n{engine_line}"
                   f"🕒 Times (IST): {len(times)}"
                   + ("" if times else "\n⚡ No time set: posts go to this destination at once. Add a time to send on schedule."),
                   kb(
        [btn("⬆️ Move up", f"ds:up:{dest_id}"), btn("⬇️ Move down", f"ds:down:{dest_id}")],
        *rows[:40], [btn("➕ Add time", f"ds:time:{dest_id}")],
        [btn("🗑 Remove destination", f"ds:rmq:{dest_id}")], nav(f"ds:e:{eng}:0" if eng else "ds")))


async def prompt(ctx, field, text, **extra):
    await ctx.set_state(WAIT, kind="dest", field=field, **extra)
    eng = extra.get("eng")
    await ctx.show("Input Needed", text, kb([btn("❌ Cancel", f"ds:e:{eng}:0" if eng else "ds")], nav()))


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    org = await smart(ctx)
    if org["kind"] == "smart":  # no engine channel: old engine buttons just open the screen
        if action in ("e", "tg") or (action == "ask" and arg == "start"):
            return await home(ctx)
        if action == "tgs" and number(arg):
            return await toggle_dest_direct(ctx, org, number(arg), number(args[1]) if len(args) > 1 else 0)
    if action == "home":
        return await home(ctx, page=number(arg))
    if action == "e" and number(arg):  # engine chosen -> its destinations
        return await home(ctx, page=number(args[1]) if len(args) > 1 else 0, engine_chat=number(arg))
    if action == "ref":
        chats.refresh(ctx.uid)
        return await home(ctx, engine_chat=number(arg) or None)
    if action == "tg" and len(args) == 3 and number(args[1]):  # ds:tg:<engine>:<chat>:<page>
        return await toggle_dest(ctx, org, number(args[1]), number(args[2]), number(arg))
    if action == "tg" and len(args) == 2 and number(arg):  # button of an older message: default engine
        return await toggle_dest(ctx, org, number(arg), number(args[1]), None)
    if action == "ask" and arg == "start":
        eng = number(args[1]) if len(args) > 1 else None
        return await prompt(ctx, "start", "Send the link of the <b>Engine channel</b> post to start from "
                                          "(or forward it, or send its ID).\n"
                                          "The destinations of this engine restart from that post. "
                                          "Older pending posts are skipped.", eng=eng)
    if action == "bm":
        data = await closer.load(ctx.repo, org)
        data["on"] = not data["on"]
        await closer.save(ctx.repo, data, org)
        return await home(ctx)
    if action == "ask":
        eng = number(args[1]) if len(args) > 1 else None
        return await prompt(ctx, "dest", "Send the channel/group @username or ID, or forward a channel post.\n"
                                         "Your account must be able to post there.", eng=eng)
    if action == "mode" and arg in (SAME, BATCH):
        if arg != mode_of(org):
            await ctx.repo.set_mode(org["_id"], arg)
        return await home(ctx)
    if action == "cap":
        await ctx.repo.set_option(org["_id"], "caption_on", not org.get("options", {}).get("caption_on", True))
        return await home(ctx)
    if action == "notify":
        await cycle_notify(ctx, org)
        return await home(ctx)
    if action == "tag":  # forward tag of the last hop (same switch as in the organisation menu)
        await ctx.repo.set_option(org["_id"], "dest_tag", not org.get("options", {}).get("dest_tag", False))
        return await home(ctx)
    if action == "rmt" and len(args) == 2 and oid(args[0]) and oid(args[1]):
        dest = await ctx.repo.destination(oid(args[1]))
        if dest and dest["org_id"] == org["_id"]:
            await ctx.repo.remove_time(dest["_id"], oid(args[0]))
        return await detail(ctx, oid(args[1]), "🗑 Time removed.")
    dest_id = oid(arg)
    dest = dest_id and await ctx.repo.destination(dest_id)
    if not dest or dest["org_id"] != org["_id"]:
        return await ctx.alert("Old button. Open the menu again.")
    eng = await ctx.repo.dest_engine_chat(dest)
    if action == "d":
        return await detail(ctx, dest_id)
    if action in ("up", "down"):
        await ctx.repo.move_destination(org["_id"], dest_id, -1 if action == "up" else 1)
        return await detail(ctx, dest_id, "↕️ Priority updated.")
    if action == "time":
        return await prompt(ctx, "time", "Send a time in IST, for example <code>9:30 PM</code>.", dest=dest_id)
    if action == "rmq":
        return await ctx.show("Remove?", f"Remove {html.escape(dest['title'])} and its times?", kb(
            [btn("✅ Yes, remove", f"ds:rm:{dest_id}"), btn("❌ No", f"ds:d:{dest_id}")], nav(f"ds:d:{dest_id}")))
    if action == "rm":
        await ctx.repo.remove_destination(org["_id"], dest_id)
        return await home(ctx, "🗑 Removed.", engine_chat=eng)
    await ctx.alert("Old button. Open the menu again.")


async def toggle_dest(ctx, org, chat_id: int, page: int, engine_chat=None):
    engine = await ctx.repo.engine_of(org["_id"], engine_chat)
    if not engine:
        return await ctx.alert("Set an Engine channel first.")
    eng = engine["chat_id"]
    dest = next((d for d in await ctx.repo.destinations(org["_id"]) if d["chat_id"] == chat_id), None)
    if dest:
        if await ctx.repo.dest_engine_chat(dest) != eng:
            return await ctx.alert("That channel is already a destination of another engine channel.")
        if await ctx.repo.times_of(dest["_id"]):  # saved times would be lost: ask first
            return await ctx.show("Remove?", f"Remove {html.escape(dest['title'])} and its times?", kb(
                [btn("✅ Yes, remove", f"ds:rm:{dest['_id']}"), btn("❌ No", f"ds:e:{eng}:0")], nav(f"ds:e:{eng}:0")))
        await ctx.repo.remove_destination(org["_id"], dest["_id"])
        return await home(ctx, "❌ Removed.", page, eng)
    chat, error = await check_channel(ctx, chat_id, True, groups=True)
    error = error or await link_dest(ctx, org, chat, eng)
    if error:
        return await ctx.alert(error[:190])
    await home(ctx, "✅ Selected.", page, eng)


async def add_dest(ctx, org, engine_chat=None):
    chat, error = await resolve_channel(ctx, True, groups=True)
    return error or await link_dest(ctx, org, chat, engine_chat)


async def link_dest(ctx, org, chat, engine_chat=None):
    if await ctx.repo.is_backup_channel(chat.id) or await ctx.repo.is_engine_backup(chat.id):
        return "That is a backup channel."
    if await ctx.repo.is_source(chat.id) or await ctx.repo.is_engine(chat.id):
        return "A source or engine channel cannot be a destination (it would loop)."
    plan, _ = await ctx.repo.plan_of(ctx.user)
    limit = plan["limits"]["destinations"]
    if not ctx.is_admin and limit and len(await ctx.repo.destinations(org["_id"])) >= limit:
        return f"Your plan allows {limit} destination(s). Unlock Premium for more."
    if org["kind"] == "smart":  # no engine channel: the destination gets every post of the organisation
        return None if await ctx.repo.add_destination(org, chat.id, chat.title) else "Already added."
    engine = await ctx.repo.engine_of(org["_id"], engine_chat)
    if not engine:
        return "Set an Engine channel first."
    return None if await ctx.repo.add_destination(org, chat.id, chat.title, engine["chat_id"]) \
        else "Already added (it may belong to another engine channel)."


async def check_time(ctx, minute):
    """None if free, else a clear rejection with the nearest free time."""
    taken = await ctx.repo.all_times()
    used = [t["minute"] for t in taken]
    clash = slots.conflict(minute, used)
    if clash is None:
        return None
    row = next(t for t in taken if t["minute"] == clash)
    name = "another schedule"
    if row["owner_id"] == ctx.uid:
        dest = await ctx.repo.destination(row["destination_id"])
        name = html.escape(dest["title"]) if dest else name
    free = slots.nearest_free(minute, used)
    hint = f"Nearest free time: <b>{slots.fmt_minute(free)}</b>" if free is not None else "No free time left."
    return (f"{slots.fmt_minute(minute)} IST is less than {slots.MIN_GAP} minutes from "
            f"{slots.fmt_minute(clash)} IST ({name}).\n{hint}")


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "dest"})
    if not state:
        return
    if state["expires_at"] <= now_utc():
        return await home(ctx, "⌛ Input timed out.")
    org = await smart(ctx)
    field, text = state["field"], str(ctx.message.text or "").strip()
    eng, error = state.get("eng"), None
    if field == "start":
        try:
            error = await set_start(ctx, org, eng)
        except Exception as e:
            log.exception("start-from failed")
            error = f"Could not read the Engine channel ({type(e).__name__})."
        if not error:
            return await home(ctx, f"✅ {ctx.started} posts queued from that post. They go out at your set times.",
                              engine_chat=ctx.start_engine)
    elif field == "dest":
        error = await add_dest(ctx, org, eng)
        if not error:
            return await home(ctx, "✅ Added.", engine_chat=eng)
    else:
        dest = await ctx.repo.destination(state["dest"])
        if not dest or dest["org_id"] != org["_id"]:
            return await home(ctx)
        if field == "time":
            minute = slots.parse_time(text)
            error = ("Use a 12-hour time with AM or PM, like 9:30 PM." if minute is None
                     else await check_time(ctx, minute))
            if not error:
                return await prompt(ctx, "count", f"How many posts at {slots.fmt_minute(minute)}? "
                                    f"(1-{MAX_COUNT})", dest=dest["_id"], minute=minute)
        else:
            if not (text.isdecimal() and 1 <= int(text) <= MAX_COUNT):
                error = f"Send a number from 1 to {MAX_COUNT}."
            else:
                async with _slot_lock:
                    dest = await ctx.repo.destination(state["dest"])
                    if not dest or dest["org_id"] != org["_id"]:
                        return await home(ctx)
                    error = await check_time(ctx, state["minute"])  # may have been taken meanwhile
                    if not error:
                        await ctx.repo.add_time(dest, state["minute"], int(text))
                if not error:
                    return await detail(ctx, dest["_id"], "✅ Time saved.")
    await ctx.show("Try Again", f"❌ {error}", kb([btn("❌ Cancel", f"ds:e:{eng}:0" if eng else "ds")], nav()))


def register(router, _scheduler):
    router.callback("ds", route)
    router.inputs["dest"] = on_input
