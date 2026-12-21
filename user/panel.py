"""User panel: /start, welcome, menu keyboard, home, profile, how to use, bot commands."""
import html
import logging
import os

from pyrogram import enums
from pyrogram.types import (
    BotCommand, BotCommandScopeAllChatAdministrators, BotCommandScopeAllGroupChats,
    BotCommandScopeAllPrivateChats, BotCommandScopeChat, BotCommandScopeDefault,
    InlineKeyboardButton, KeyboardButton, ReplyKeyboardMarkup)

from admin.panel import admin_panel
from user.login import login_menu
from utils import cleanup
from utils.card import tree
from utils.fonts import sc
from utils.timefmt import fmt_dt
from utils.ui import btn, edit, kb, nav, send


log = logging.getLogger("start")


# The only commands shown in the Telegram "Menu" button (set at every start, replaces older BotFather lists)
COMMANDS = (("start", "🚀 Start the bot"), ("login", "🔐 Login / Logout"),
            ("smart_forward", "⚡ Smart Forwarding"), ("advance_forward", "🚀 Advance Forwarding"))


PROFILE, LOGIN, SMART, ADVANCE, ADMIN = ("👤 My Profile", "🔐 Login / Logout", "⚡ Smart Forwarding",
                                         "🚀 Advance Forwarding", "🛠 Admin Panel")


def key(text: str, color: str) -> KeyboardButton:
    text = sc(text)  # same small-caps style as the rest (router.menu knows both spellings)
    try:  # colours need kurigram; other libraries get plain buttons
        return KeyboardButton(text, style=getattr(enums.ButtonStyle, color))
    except (AttributeError, TypeError):
        return KeyboardButton(text)


def menu(ctx) -> ReplyKeyboardMarkup:
    # Row 1: Profile (blue) + Login/Logout (green) | Row 2: Smart (blue) | Row 3: Advance (green) | Row 4: Admin (red)
    rows = [[key(PROFILE, "PRIMARY"), key(LOGIN, "SUCCESS")], [key(SMART, "PRIMARY")], [key(ADVANCE, "SUCCESS")]]
    if ctx.is_admin:
        rows.append([key(ADMIN, "DANGER")])
    return ReplyKeyboardMarkup(rows, resize_keyboard=True)


async def welcome_text(ctx) -> str:
    plan, _ = await ctx.repo.plan_of(ctx.user)
    card = tree([f"🆔 Your ID: <code>{ctx.uid}</code>", f"📦 Plan: {html.escape(plan['name']).upper()}"])
    return sc(f"👋 <b>WELCOME, {html.escape(ctx.user['name'])}</b> ✨\n\n{card}\n\nClick 👉 /howtouse")


def channel_markup():
    url = os.getenv("UPDATE_CHANNEL", "").strip()  # https://t.me/yourchannel
    return kb([InlineKeyboardButton(sc("📢 Update Channel"), url=url)]) if url else None


async def home(ctx):
    """Back / Home buttons: the menu itself stays under the text box."""
    text = await welcome_text(ctx)
    if ctx.query:
        return await edit(ctx.message, text, channel_markup())
    await send(ctx.client, ctx.message.chat.id, text, menu(ctx))


async def welcome(ctx):
    text, chat, links = await welcome_text(ctx), ctx.message.chat.id, channel_markup()
    photo = os.getenv("WELCOME_PHOTO", "").strip()  # image URL or file path
    markup = links or menu(ctx)
    try:
        if not photo:
            raise ValueError
        await ctx.client.send_photo(chat, photo, caption=text, reply_markup=markup)
    except Exception:
        await send(ctx.client, chat, text, markup, track=False)
    if links:  # one message cannot carry both keyboards
        await send(ctx.client, chat, "👇 Menu", menu(ctx), track=False)
    await cleanup.purge(chat)  # only old button panels; /start and the welcome stay


async def how_to_use(ctx):
    await send(ctx.client, ctx.message.chat.id,
               "📖 <b>How to use</b>\n\n1. 🔐 Login / Logout: apna Telegram account connect karo.\n"
               "2. ⚡ Smart Forwarding: Source channel set karo. Post seedha source se destination tak jaati hai "
               "(koi converter ya engine channel nahi).\n"
               "3. 🎯 Destinations: destination channel chuno, ⚙️ se time aur post count set karo.\n"
               "4. 🗂 Old posts / 🕒 Old Post Schedule: purani posts queue karo ya roz ke time par bhejo.\n"
               "5. Forwarding ON karo (ek time par sirf ek forwarding ON rehti hai).\n\n"
               "🚀 Advance Forwarding: converter aur engine channel ke saath alag organisations.", menu(ctx), track=False)


async def start_cmd(ctx):
    await ctx.repo.clear_state(ctx.uid)  # /start cancels any pending confirmation
    if ctx.user.get("logged_out"):
        await ctx.repo.set_logged_out(ctx.uid, False)
        ctx.user["logged_out"] = False
    await ctx.repo.smart_org(ctx.uid)
    await welcome(ctx)


async def home_cb(ctx):
    await ctx.repo.clear_state(ctx.uid)
    await home(ctx)


async def who(ctx):
    await ctx.alert(f"{ctx.user['name'][:100]}\nID: {ctx.uid}")


async def my_detail(ctx):
    plan, expiry = await ctx.repo.plan_of(ctx.user)
    o = await ctx.repo.overview(ctx.uid, full=True)
    rows = [
        ("🆔", "Member ID", f"<code>{ctx.uid}</code>"), ("👤", "Name", html.escape(ctx.user["name"])),
        ("📦", "Plan", plan["name"]), ("⏳", "Expiry", fmt_dt(expiry) if expiry else "No expiry"),
        ("📡", "Sources", o["sources"]), ("🛢", "Engines", o["engines"]), ("🎯", "Destinations", o["destinations"]),
        ("🔁", "Pending Queue", o["pending"]), ("🚀", "Forwarded Today", o["today"]),
    ]
    body = "✨ <b>ACCOUNT OVERVIEW</b>\n" + tree([f"{e} {k}: {v}" for e, k, v in rows])
    extra = [] if ctx.is_admin else [[btn("💎 Unlock Premium", "prem")]]
    await ctx.show("👤 Member Card  •  Verified", body, kb([btn("🔄 Refresh", "me", "PRIMARY")], *extra, nav()),
                   status=False)


async def set_commands(bot, admin_ids=()) -> None:
    cmds = [BotCommand(name, text) for name, text in COMMANDS]
    langs = ("", "en", "hi", "ru", "es", "ar", "pt", "id")
    # purani list kisi bhi scope / language mein ho sakti hai: pehle sab saaf karo
    scopes = [BotCommandScopeDefault(), BotCommandScopeAllPrivateChats(),
              BotCommandScopeAllGroupChats(), BotCommandScopeAllChatAdministrators()]
    scopes += [BotCommandScopeChat(uid) for uid in admin_ids]
    for scope in scopes:
        for lang in langs:
            try:
                await bot.delete_bot_commands(scope=scope, language_code=lang)
            except Exception:
                pass
    for scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
        try:
            await bot.set_bot_commands(cmds, scope=scope)
        except Exception:
            log.warning("could not set bot commands", exc_info=True)


def register(router, _scheduler):
    def opens(handler):  # a command that opens a screen cancels any pending input, like a menu tap
        async def run(ctx):
            await ctx.repo.clear_state(ctx.uid)
            await handler(ctx)
        return run

    router.command("start", start_cmd)
    router.command("login", opens(login_menu))
    router.command("smart_forward", opens(lambda ctx: router.callbacks["sf"][0](ctx)))
    router.command("advance_forward", opens(lambda ctx: router.callbacks["af"][0](ctx)))
    router.callback("home", home_cb)
    router.callback("who", who)
    router.callback("me", my_detail)
    router.callback("pm", admin_panel, admin=True)
    router.command("howtouse", how_to_use)
    router.menu.update({PROFILE: my_detail, LOGIN: login_menu, ADMIN: admin_panel,
                        SMART: lambda ctx: router.callbacks["sf"][0](ctx),
                        ADVANCE: lambda ctx: router.callbacks["af"][0](ctx)})
    router.menu.update({sc(k): v for k, v in list(router.menu.items())})  # styled labels (old plain ones still work)
