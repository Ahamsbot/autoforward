"""Old Post Schedule: send old posts at fixed daily times."""
import html
import re
import secrets
import time

from forwarding.oldsched import GAP, MAX_PER_TIME, next_slot, slots_of
from shared.common import oid, parse_ref
from shared.home import home
from utils.status import mark
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


WAIT = 300


MAX_PER_DAY = MAX_PER_TIME   # kept under the old name: posts forwarded in one scheduled run


TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*([ap])\.?m\.?", re.I)


PROMPTS = {
    "start": "Send the link of the FIRST old post.",
    "end": "Send the link of the LAST old post (a range from the first to the last post).\n"
           "Or tap <b>Upcoming</b>: from the first post on, and new posts that arrive later are included too.",
    "per": f"How many posts at this time? (1 to {MAX_PER_DAY} in one run)",
    "time": "Daily time in IST, for example 10:00 AM or 9:30 PM.\n"
            f"Every time must be at least {GAP} minutes away from your other schedule times.",
}


def clock(minute: int) -> str:
    h, m = divmod(minute, 60)
    return f"{h % 12 or 12}:{m:02d} {'AM' if h < 12 else 'PM'}"


def parse_time(text: str):
    m = TIME.fullmatch(text.strip())
    if not m or not 1 <= int(m[1]) <= 12 or int(m[2] or 0) > 59:
        return None
    return (int(m[1]) % 12 + (12 if m[3].lower() == "p" else 0)) * 60 + int(m[2] or 0)


def clash(minute: int, taken: list):
    """The taken time that is closer than GAP minutes (also across midnight), else None."""
    return next((t for t in taken if min(abs(minute - t), 1440 - abs(minute - t)) < GAP), None)


async def source_of(ctx, src_id):
    org = await ctx.org()
    return next((s for s in await ctx.repo.sources(org["_id"]) if s["_id"] == src_id), None)


async def listing(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    rows = []
    for s in (await ctx.repo.sources(org["_id"]))[:40]:
        old = s.get("old")
        tag = f"{mark(old['on'])} {len(slots_of(old))}× • " if old else "➕ "
        rows.append([btn(f"{tag}{s['title'][:28]}", f"os:v:{s['_id']}")])
    await ctx.show("Old Post Schedule", f"{note}\nPick a source channel. A source can have several daily times; "
                   f"all times stay at least {GAP} minutes apart." if rows else f"{note}\nAdd a source first.",
                   kb(*rows, nav("sf:s2c" if ctx.org_seq else "sf")))


async def view(ctx, src_id, note=""):
    await ctx.repo.clear_state(ctx.uid)
    s = await source_of(ctx, src_id)
    if not s:
        return await listing(ctx, "Source not found.")
    old, key = s.get("old"), s["_id"]
    lines, rows = [note, f"📡 {html.escape(s['title'])}"], []
    if old:
        slots = slots_of(old)
        state = "✅ Finished" if old.get("done") else f"{mark(old['on'])} {'ON' if old['on'] else 'OFF'}"
        upto = "♾ upcoming" if old.get("follow") else old["end_id"]
        lines += [state, f"📍 Posts {old['start_id']} to {upto} • done till {max(old['cursor'], 0)}",
                  f"➡️ Forwarded: {old.get('sent', 0)}", f"🕒 Daily times (IST): {len(slots)}"]
        lines += [f"   • {clock(x['minute'])} → {x['count']} posts" for x in slots]
        if old.get("error"):
            lines.append(f"⚠️ {html.escape(old['error'])}")
        if not old.get("done"):
            rows.append([btn("🔴 Turn OFF" if old["on"] else "🟢 Turn ON", f"os:t:{key}")])
        for x in slots[:12]:
            rows.append([btn(f"📦 {clock(x['minute'])} • {x['count']} posts", f"os:ec:{key}:{x['id']}"),
                         btn("🗑", f"os:rt:{key}:{x['id']}")])
        rows.append([btn("➕ Add time", f"os:at:{key}")])
        rows.append([btn("🗑 Remove schedule", f"os:x:{key}")])
    else:
        lines.append("No schedule yet.")
    rows.append([btn("🔁 New range" if old else "➕ Set schedule", f"os:new:{key}")])
    rows.append([btn("🔄 Refresh", f"os:v:{key}")])
    await ctx.show("Old Post Schedule", "\n".join(lines), kb(*rows, nav("os")))


async def ask(ctx, step: str, src_id, note="", **data):
    await ctx.set_state(WAIT, kind="os", step=step, src=src_id, data=data)
    rows = [[btn("♾ Upcoming (no end)", f"os:up:{src_id}")]] if step == "end" else []
    await ctx.show("Input Needed", f"{note}\n{PROMPTS[step]}", kb(*rows, [btn("❌ Cancel", f"os:v:{src_id}")]))


async def route(ctx):
    action, *args = ctx.args or ("list",)
    src_id = oid(args[0]) if args else None
    s = await source_of(ctx, src_id) if src_id else None
    if not s:
        return await listing(ctx)
    old, col = s.get("old"), ctx.repo.db.sources
    slot_id = args[1] if len(args) > 1 else None
    if action == "up":  # "Upcoming": no end post, the schedule keeps following the channel
        state = await ctx.repo.take_state(ctx.uid, kind="os")
        data = (state or {}).get("data") or {}
        if not state or state.get("step") != "end" or state.get("src") != src_id or not data.get("start"):
            return await ctx.alert("Old button. Set the schedule again.")
        return await ask(ctx, "time", src_id, start=data["start"], end=data["start"] - 1, follow=True)
    if action == "new":
        return await ask(ctx, "start", src_id)
    if action == "at" and old:  # one more daily time
        return await ask(ctx, "time", src_id, add=True)
    if action == "ec" and old and any(x["id"] == slot_id for x in slots_of(old)):  # change the post count of one time
        return await ask(ctx, "per", src_id, edit=slot_id)
    if action == "rt" and old:
        slots = slots_of(old)
        if len(slots) <= 1:
            return await ctx.alert("A schedule needs one time. Add another first, or use Remove schedule.")
        keep = [x for x in slots if x["id"] != slot_id]
        nxt, nxt_minute = next_slot(keep, now_utc())
        await col.update_one({"_id": src_id}, {"$set": {
            "old.slots": keep, "old.minute": keep[0]["minute"], "old.per_day": keep[0]["count"],
            "old.next_at": nxt, "old.next_minute": nxt_minute, "old.left": 0}})
        return await view(ctx, src_id, "🗑 Time removed.")
    if action == "t" and old and not old.get("done"):
        fields = {"old.on": not old["on"]}
        if not old["on"]:  # starts at the next daily time, never immediately
            nxt, nxt_minute = next_slot(slots_of(old), now_utc())
            fields.update({"old.next_at": nxt, "old.next_minute": nxt_minute, "old.left": 0, "old.error": None})
        await col.update_one({"_id": src_id}, {"$set": fields})
    if action == "x":
        await col.update_one({"_id": src_id}, {"$unset": {"old": ""}})
    return await view(ctx, src_id)


async def post_id(ctx, s: dict, text: str) -> int:
    """Message id from a post link of this source, else 0."""
    ref, mid = parse_ref(text)
    if isinstance(ref, str):
        try:
            client = await ctx.router.converter.sessions.get(ctx.uid)
            ref = (await client.get_chat(ref)).id
        except Exception:
            return 0
    return mid if ref in (None, s["chat_id"]) else 0


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "os"})
    if not state or state["expires_at"] <= now_utc():
        await ctx.repo.clear_state(ctx.uid)
        return await home(ctx, "⌛ Input timed out.")
    step, src_id, data = state["step"], state["src"], state.get("data") or {}
    s = await source_of(ctx, src_id)
    if not s:
        return await listing(ctx, "Source not found.")
    raw = str(ctx.message.text or "").strip()
    old, col = s.get("old"), ctx.repo.db.sources
    if step in ("start", "end"):
        mid = await post_id(ctx, s, raw)
        if not mid:
            return await ask(ctx, step, src_id, "❌ Send a post link from this source channel.", **data)
        if step == "start":
            return await ask(ctx, "end", src_id, start=mid)
        if mid < data["start"]:
            return await ask(ctx, "end", src_id, "❌ Last post must come after the first post.", **data)
        return await ask(ctx, "time", src_id, end=mid, **data)
    if (data.get("edit") or data.get("add")) and not old:
        return await view(ctx, src_id)
    if step == "per":
        if not raw.isdecimal() or not 1 <= int(raw) <= MAX_PER_DAY:
            return await ask(ctx, "per", src_id, f"❌ Send a number from 1 to {MAX_PER_DAY}.", **data)
        count = int(raw)
        if data.get("edit"):  # new post count for one existing time
            slots = [{**x, "count": count} if x["id"] == data["edit"] else x for x in slots_of(old)]
            await col.update_one({"_id": src_id}, {"$set": {
                "old.slots": slots, "old.per_day": slots[0]["count"], "old.minute": slots[0]["minute"], "old.left": 0}})
            return await view(ctx, src_id, "✅ Saved.")
        if data.get("add"):  # one more time for an existing schedule
            slots = slots_of(old) + [{"id": secrets.token_hex(3), "minute": data["minute"], "count": count}]
            nxt, nxt_minute = next_slot(slots, now_utc())
            await col.update_one({"_id": src_id}, {"$set": {
                "old.slots": slots, "old.minute": slots[0]["minute"], "old.per_day": slots[0]["count"],
                "old.next_at": nxt, "old.next_minute": nxt_minute}})
            return await view(ctx, src_id, "✅ Time added.")
        minute = data["minute"]  # new schedule: first time + its count
        nxt, nxt_minute = next_slot([{"minute": minute}], now_utc())
        await col.update_one({"_id": src_id}, {"$set": {"old": {
            "gen": time.time_ns(), "start_id": data["start"], "end_id": data["end"],
            "follow": bool(data.get("follow")),
            "cursor": data["start"] - 1, "per_day": count, "minute": minute,
            "slots": [{"id": secrets.token_hex(3), "minute": minute, "count": count}],
            "next_at": nxt, "next_minute": nxt_minute,
            "on": True, "done": False, "left": 0, "sent": 0, "tries": 0, "error": None}}})
        return await view(ctx, src_id, "✅ Saved.")
    minute = parse_time(raw)  # step == "time"
    if minute is None:
        return await ask(ctx, "time", src_id, "❌ Use a time like 10:00 AM.", **data)
    taken = []  # every time of this account, over all sources (this source's own times included when adding)
    for r in await col.find({"owner_id": ctx.uid, "old": {"$exists": True}}).to_list():
        if r["_id"] == src_id and not data.get("add"):
            continue  # a new range replaces this source's schedule
        taken += [x["minute"] for x in slots_of(r["old"])]
    other = clash(minute, taken)
    if other is not None:
        free = next((m % 1440 for m in range(minute, minute + 1440) if clash(m % 1440, taken) is None), None)
        hint = f" Next free time: {clock(free)}" if free is not None else " No free time left."
        return await ask(ctx, "time", src_id,
                         f"❌ Too close to {clock(other)} (need {GAP} min gap).{hint}", **data)
    return await ask(ctx, "per", src_id, minute=minute, **{k: v for k, v in data.items() if k != "minute"})


def register(router, scheduler) -> None:
    router.callback("os", route)
    router.inputs["os"] = on_input
