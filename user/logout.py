"""Logout with a confirmation question."""
import logging
import random
import secrets

from utils.status import status_text
from utils.timefmt import now_utc
from utils.ui import btn, edit, kb, nav


log = logging.getLogger("logout")


ANSWER_SECONDS = 60


def make_question():
    a, b, op = random.randint(12, 60), random.randint(3, 11), random.choice("+-×")
    return f"{a} {op} {b}", {"+": a + b, "-": a - b, "×": a * b}[op]


def confirm_kb(step: int, nonce: str):
    return kb([btn("✅ Yes", f"lo:{step}:{nonce}"), btn("❌ No", "lo:x")], nav())


async def logout_cb(ctx):
    args = ctx.args
    if not args:
        nonce = secrets.token_hex(4)
        await ctx.repo.set_state(ctx.uid, 120, kind="logout", step=1, nonce=nonce)
        return await ctx.show("Logout 1/3", "⚠️ Do you want to logout?", confirm_kb(1, nonce))
    if args[0] == "x":
        await ctx.repo.clear_state(ctx.uid)
        return await ctx.show("Logout Cancelled", "✅ You are still logged in.", kb(nav()))
    if len(args) != 2 or args[0] not in ("1", "2"):
        return await ctx.alert("Invalid button")
    state = await ctx.repo.take_state(ctx.uid, kind="logout", step=int(args[0]), nonce=args[1])
    if not state or state["expires_at"] <= now_utc():
        return await ctx.show("Logout Cancelled", "⌛ Confirmation expired.", kb(nav()))
    if args[0] == "1":
        await ctx.repo.set_state(ctx.uid, 120, kind="logout", step=2, nonce=args[1])
        return await ctx.show("Logout 2/3", "🚨 Are you REALLY sure? All forwarding will stop.",
                              confirm_kb(2, args[1]))
    question, answer = make_question()
    await ctx.repo.set_state(ctx.uid, ANSWER_SECONDS, kind="logout", step=3, answer=answer,
                             chat_id=ctx.message.chat.id, msg_id=ctx.message.id)
    await ctx.show("Logout 3/3", f"🧮 Solve within {ANSWER_SECONDS} seconds:\n\n<b>{question} = ?</b>\n\n"
                                 "Type only the number.", kb([btn("❌ Cancel", "lo:x")], nav()))


async def answer_text(ctx):
    state = await ctx.repo.take_state(ctx.uid, kind="logout", step=3)
    if not state:
        return  # no question pending
    raw = (ctx.message.text or "").strip()
    if state["expires_at"] <= now_utc():
        reason = "⌛ Time over."
    elif raw != str(state["answer"]):
        reason = "❌ Wrong answer."
    else:
        await ctx.repo.logout(ctx.uid)
        conv = getattr(ctx.router, "converter", None)
        if conv:  # close the user's own account too
            await conv.sessions.drop(ctx.uid)
            await conv.gateway.forget(ctx.uid)
        return await ctx.show("Logged Out", "👋 All forwarding stopped. Your settings are saved.\nSend /start to return.")
    await ctx.show("Logout Cancelled", f"{reason} You are still logged in.", kb(nav()))


def register(router, scheduler):
    router.callback("lo", logout_cb)
    router.inputs["logout"] = answer_text

    async def expire():
        col = router.repo.db.states
        while True:
            state = await col.find_one_and_delete({"kind": "logout", "expires_at": {"$lte": now_utc()}})
            if not state:
                return
            if state.get("step") != 3:
                continue
            try:
                msg = await router.bot.get_messages(state["chat_id"], state["msg_id"])
                text = status_text("Logout Cancelled", await router.repo.overview(state["_id"]),
                                   "⌛ Time over. You are still logged in.")
                await edit(msg, text, kb(nav()))
            except Exception as e:
                log.warning("cannot edit expired question: %s", e)

    scheduler.sweepers.append(expire)
