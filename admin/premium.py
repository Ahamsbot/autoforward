"""Premium: the user's request, the admin's approval and the admin Premium panel."""
import html
import logging

from bson import ObjectId
from bson.errors import InvalidId

from utils.timefmt import fmt_dt, now_utc
from utils.ui import btn, edit, kb, nav, send


log = logging.getLogger("premium")


WAIT = 300


MAX_TEXT = 1000


PROMPTS = {
    "uid": "Send the <b>Telegram user ID</b> of the user who should get Premium (numbers only).",
    "days": "For how many <b>days</b> should Premium run? Send a number (1 to 3650).",
    "text": "Send the <b>Premium description</b> users will see on the Unlock Premium page "
            f"(max {MAX_TEXT} characters). Telegram bold / italic formatting is kept.",
    "defdays": "Send the <b>default Premium days</b> used when you approve a user's request (1 to 3650).",
}


async def notify_admins(ctx, payment_id):
    text = f"💎 <b>Premium request</b>\nUser ID: <code>{ctx.uid}</code>"
    markup = kb([btn("✅ Approve", f"pok:{payment_id}"), btn("❌ Reject", f"pno:{payment_id}")])
        for admin in tuple(ctx.cfg.admin_ids):
        try:
            await send(ctx.client, admin, text, markup, track=False)  # pending request must stay
        except Exception as e:  # admin never started the bot
            log.warning("cannot notify admin %s: %s", admin, e)


async def premium(ctx):
    if ctx.args == ("req",):
        pid = await ctx.repo.request_premium(ctx.uid)
        if pid:
            await notify_admins(ctx, pid)
        await ctx.alert("✅ Request sent to admin." if pid else "⏳ Your request is already pending.")
    plan = await ctx.repo.db.plans.find_one({"_id": "premium"})
    current, expiry = await ctx.repo.plan_of(ctx.user)
    desc = await ctx.repo.premium_text()
    body = (f"💎 {plan['name']}\n💰 Price: {plan['price']}\n📅 Validity: {plan['days']} days\n"
            f"♾ Unlocks ALL features: unlimited sources, engines, destinations and daily posts\n\n"
            + (f"{desc}\n\n" if desc else "")
            + f"Your plan: {current['name']}" + (f" (till {fmt_dt(expiry)})" if expiry else ""))
    await ctx.show("Unlock Premium", body, kb([btn("📨 Request Premium", "prem:req")], nav()))


async def decide(ctx, approve: bool):
    try:
        pid = ObjectId(ctx.args[0])
    except (IndexError, InvalidId, TypeError):
        return await ctx.alert("Invalid request")
    pay = await ctx.repo.decide_premium(pid, ctx.uid, approve)
    if not pay:
        return await ctx.alert("Already handled")
    word = "approved ✅" if approve else "rejected ❌"
    await ctx.repo.audit(ctx.uid, "premium", f"{pay['user_id']} {word}")
    await edit(ctx.message, f"💎 Request from <code>{pay['user_id']}</code> {word}")
    try:
        await send(ctx.client, pay["user_id"], f"💎 Your premium request was {word}", track=False)
    except Exception as e:
        log.warning("cannot notify user: %s", e)


async def approve(ctx):
    await decide(ctx, True)


async def reject(ctx):
    await decide(ctx, False)


# ---------------- Admin Panel: Premium ----------------
async def admin_home(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    plan = await ctx.repo.db.plans.find_one({"_id": "premium"})
    users = await ctx.repo.premium_users()
    desc = await ctx.repo.premium_text()
    body = (f"{note}\n💎 Active premium users: {len(users)}\n📅 Default days: {plan['days']}\n"
            f"📝 Description: {'set' if desc else 'not set'}" + (f"\n\n{desc}" if desc else ""))
    await ctx.show("Premium Manager", body.strip(), kb(
        [btn("➕ Add Premium User", "pa:ask:uid")],
        [btn("👥 Premium Users", "pa:list"), btn("📝 Description", "pa:ask:text")],
        [btn("📅 Default Days", "pa:ask:defdays")], nav("pm")))


async def admin_ask(ctx, field, uid=None):
    await ctx.set_state(WAIT, kind="premium", field=field, uid=uid)
    rows = [[btn("❌ Cancel", "pa")]]
    if field == "text":
        rows.insert(0, [btn("🗑 Clear Description", "pa:clr")])
    extra = f"\n\n👤 User: <code>{uid}</code>" if uid else ""
    await ctx.show("Input Needed", PROMPTS[field] + extra, kb(*rows, nav("pm")))


async def admin_list(ctx):
    users = await ctx.repo.premium_users()
    rows, lines = [], []
    for u in users[:20]:
        name = html.escape(u.get("name") or str(u["_id"]))[:30]
        lines.append(f"▫️ <code>{u['_id']}</code> {name} • till {fmt_dt(u['plan_expires_at'])}")
        rows.append([btn(f"❌ Remove {u['_id']}", f"pa:rm:{u['_id']}")])
    body = "\n".join(lines) or "No active premium users."
    if len(users) > 20:
        body += f"\n… and {len(users) - 20} more"
    await ctx.show("Premium Users", body, kb(*rows, [btn("⬅️ Back", "pa"), btn("🏠 Home", "home")]))


async def admin_route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    if action == "ask" and arg in PROMPTS and arg != "days":
        return await admin_ask(ctx, arg)
    if action == "list":
        return await admin_list(ctx)
    if action == "clr":
        await ctx.repo.set_premium_text("")
        return await admin_home(ctx, "🗑 Description cleared.\n")
    if action == "rm" and arg.isdecimal():
        done = await ctx.repo.revoke_premium(int(arg))
        if done:
            await ctx.repo.audit(ctx.uid, "premium", f"{arg} removed")
            try:
                await send(ctx.client, int(arg), "💎 Your Premium plan has been removed by the admin.", track=False)
            except Exception as e:
                log.warning("cannot notify user: %s", e)
        return await admin_list(ctx)
    await admin_home(ctx)


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "premium"})
    if not ctx.is_admin or not state or state["expires_at"] <= now_utc():
        return await ctx.repo.clear_state(ctx.uid)
    field, raw = state["field"], str(ctx.message.text or "").strip()
    error = None
    if field == "uid":
        if not raw.isdecimal() or int(raw) <= 0:
            error = "Send a valid numeric Telegram user ID."
        else:
            return await admin_ask(ctx, "days", uid=int(raw))
    elif field == "days":
        if not (raw.isdecimal() and 1 <= int(raw) <= 3650):
            error = "Send a number from 1 to 3650."
        else:
            uid, days = state["uid"], int(raw)
            await ctx.repo.clear_state(ctx.uid)
            until, existed = await ctx.repo.grant_premium(uid, days)
            await ctx.repo.audit(ctx.uid, "premium", f"{uid} added {days}d")
            note = f"✅ Premium added: <code>{uid}</code> for {days} days (till {fmt_dt(until)})."
            try:
                await send(ctx.client, uid, f"💎 <b>Premium activated!</b>\n📅 {days} days • valid till {fmt_dt(until)}\n"
                           f"♾ All features are unlocked.", track=False)
            except Exception as e:
                log.warning("cannot notify user: %s", e)
                note += "\n⚠️ Could not message the user (they have not started the bot yet)."
            return await admin_home(ctx, note + "\n")
    elif field == "text":
        if not raw:
            error = "Send some text."
        elif len(raw) > MAX_TEXT:
            error = f"Too long ({len(raw)}). Max {MAX_TEXT} characters."
        else:
            text = getattr(ctx.message.text, "html", None) or html.escape(raw)
            await ctx.repo.set_premium_text(text)
            return await admin_home(ctx, "✅ Description saved.\n")
    elif field == "defdays":
        if not (raw.isdecimal() and 1 <= int(raw) <= 3650):
            error = "Send a number from 1 to 3650."
        else:
            await ctx.repo.set_premium_days(int(raw))
            return await admin_home(ctx, f"✅ Default days set to {int(raw)}.\n")
    if error:
        await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}", kb([btn("❌ Cancel", "pa")], nav("pm")))


def register(router, _scheduler):
    router.callback("prem", premium)
    router.callback("pok", approve, admin=True)
    router.callback("pno", reject, admin=True)
    router.callback("pa", admin_route, admin=True)
    router.inputs["premium"] = on_input
