"""Admins setup: who is an admin, and the  Admin Panel > 👮 Admins  screen (add / remove).

* OWNERS = the IDs in ADMIN_IDS (.env). They are always admins and can never be removed from the bot.
* Extra admins are added / removed here by an owner. They are saved in the database (settings: extra_admins)
  and loaded again at every start.
* cfg.admin_ids is ONE shared set: adding / removing here changes it for the whole bot at once.
"""
import html
import logging

from utils.timefmt import now_utc
from utils.ui import btn, kb, nav, send

log = logging.getLogger("admins")

WAIT = 300
KEY = "extra_admins"
PROMPT = "Send the <b>Telegram user ID</b> of the new admin (numbers only).\nThe user must have started this bot once."
OWNERS = frozenset()  # set in register(): the IDs from .env


def is_admin(cfg, user_id: int) -> bool:
    return user_id in cfg.admin_ids


def is_owner(user_id: int) -> bool:
    return user_id in OWNERS


async def load(repo, cfg) -> None:
    """Call once at start (main.py): add the saved extra admins to cfg.admin_ids."""
    cfg.admin_ids.update(int(x) for x in (await repo.get_setting(0, None, KEY) or []))


async def save(ctx) -> None:
    await ctx.repo.set_setting(0, None, KEY, sorted(ctx.cfg.admin_ids - OWNERS))


async def name_of(ctx, uid: int) -> str:
    user = await ctx.repo.db.users.find_one({"_id": uid})
    return html.escape((user or {}).get("name") or "")[:30]


async def home(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    extra = sorted(ctx.cfg.admin_ids - OWNERS)
    lines = [f"👑 Owner: <code>{u}</code> {await name_of(ctx, u)}" for u in sorted(OWNERS)]
    lines += [f"👮 Admin: <code>{u}</code> {await name_of(ctx, u)}" for u in extra]
    rows = [[btn("➕ Add Admin", "ad:ask")]] + [[btn(f"❌ Remove {u}", f"ad:rm:{u}")] for u in extra]
    body = f"{note}\n" + "\n".join(lines) + "\n\n👑 Owners come from ADMIN_IDS (.env) and cannot be removed here."
    await ctx.show("Admins", body.strip(), kb(*rows, nav("pm")))


async def ask(ctx):
    await ctx.set_state(WAIT, kind="admins", field="uid")
    await ctx.show("Input Needed", PROMPT, kb([btn("❌ Cancel", "ad")], nav("pm")))


async def remove(ctx, uid: int):
    if uid in OWNERS:
        return await ctx.alert("An owner (from .env) cannot be removed.")
    if uid in ctx.cfg.admin_ids:
        ctx.cfg.admin_ids.discard(uid)
        await save(ctx)
        await ctx.repo.audit(ctx.uid, "admin", f"{uid} removed")
        try:
            await send(ctx.client, uid, "👮 Your admin access has been removed.", track=False)
        except Exception as e:
            log.warning("cannot notify admin %s: %s", uid, e)
    await home(ctx, f"🗑 Admin removed: <code>{uid}</code>\n")


async def route(ctx):
    if not is_owner(ctx.uid):
        return await ctx.alert("Only the owner can manage admins.")
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    if action == "ask":
        return await ask(ctx)
    if action == "rm" and arg.isdecimal():
        return await remove(ctx, int(arg))
    await home(ctx)


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "admins"})
    if not is_owner(ctx.uid) or not state or state["expires_at"] <= now_utc():
        return await ctx.repo.clear_state(ctx.uid)
    raw = str(ctx.message.text or "").strip()
    error = None
    if not raw.isdecimal() or int(raw) <= 0:
        error = "Send a valid numeric Telegram user ID."
    elif int(raw) in ctx.cfg.admin_ids:
        error = "That user is already an admin."
    if error:
        return await ctx.show("Try Again", f"❌ {error}\n\n{PROMPT}", kb([btn("❌ Cancel", "ad")], nav("pm")))
    uid = int(raw)
    ctx.cfg.admin_ids.add(uid)
    await save(ctx)
    await ctx.repo.audit(ctx.uid, "admin", f"{uid} added")
    note = f"✅ Admin added: <code>{uid}</code>."
    try:
        await send(ctx.client, uid, "👮 <b>You are now an admin.</b>\nSend /start to open the Admin Panel.", track=False)
    except Exception as e:
        log.warning("cannot notify admin %s: %s", uid, e)
        note += "\n⚠️ Could not message the user (they have not started the bot yet)."
    await home(ctx, note + "\n")


def register(router, _scheduler):
    global OWNERS
    OWNERS = frozenset(router.cfg.admin_ids)  # at this point only the .env owners are in the set
    router.callback("ad", route, admin=True)
    router.inputs["admins"] = on_input
