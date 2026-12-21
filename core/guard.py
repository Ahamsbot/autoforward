"""Single entry point for updates: private chat only, access checks, routing."""
import asyncio
import logging
import time

from pyrogram import enums, filters
from pyrogram.handlers import CallbackQueryHandler, MessageHandler

from admin.admins import is_admin
from utils import cleanup
from utils.status import status_text
from utils.ui import edit, send


log = logging.getLogger("router")


SCOPED = ("sf", "ds", "fx", "cl", "ao", "eb", "os")  # menus that work on one organisation: data is "prefix@seq:..."


# Buttons that can never show a popup / toast are answered at once (the spinner stops instantly).
# Everything else waits at most FAST_WAIT seconds, so a real alert from the handler still shows as a popup.
FAST_WAIT = 0.2


INSTANT = frozenset(("home", "me", "pm", "af"))


QUIET_ACTIONS = {  # prefix -> actions that never alert
    "sf": frozenset(("home", "s2c", "c2e", "c2d", "src", "eng", "features", "media", "ref", "tag", "ctag", "notify",
                     "se", "sq", "st", "f", "t", "m", "ask", "clear", "list", "rm", "rmsrc", "rmeng")),
    "ds": frozenset(("home", "e", "ref", "ask", "mode", "cap", "notify", "tag", "bm", "d", "up", "down", "rmq", "rm",
                     "time", "rmt")),
}


QUIET_EXCEPT = {"cl": frozenset(("test",))}  # prefix -> the only actions that show a toast


class OrgGone(Exception):
    """The organisation of this button no longer exists."""


class Ctx:
    def __init__(self, router, user, message, query=None, args=(), seq=None):
        self.router, self.repo, self.cfg = router, router.repo, router.cfg
        self.user, self.message, self.query, self.args = user, message, query, args
        self.uid = user["_id"]
        self.is_admin = is_admin(router.cfg, self.uid)
        self.client = router.bot
        self.org_seq = seq  # None = the Smart organisation

    async def org(self) -> dict:
        """The organisation this menu works on: Smart, or the Advance one named in the button."""
        if self.org_seq is None:
            return await self.repo.smart_org(self.uid)
        org = await self.repo.org_by_seq(self.uid, self.org_seq)
        if not org:
            raise OrgGone()
        return org

    async def set_state(self, seconds: int, **fields) -> None:
        await self.repo.set_state(self.uid, seconds, seq=self.org_seq, **fields)

    def scoped(self, markup):
        """Tag every button of an organisation menu with its seq, so menus need no knowledge of it."""
        if self.org_seq is not None and markup:
            for row in markup.inline_keyboard:
                for b in row:
                    head, sep, rest = (b.callback_data or "").partition(":") if isinstance(b.callback_data, str) \
                        else ("", "", "")
                    if head in SCOPED:
                        b.callback_data = f"{head}@{self.org_seq}{sep}{rest}"
        return markup

    async def show(self, title: str, body: str = "", markup=None, status: bool = True):
        """Status block + body + buttons; edits in place for button taps. status=False: a plain card (no status block)."""
        markup = self.scoped(markup)
        text = status_text(title, await self.repo.overview(self.uid), body) if status else f"<b>{title}</b>\n\n{body}"
        if self.query:
            return await edit(self.message, text, markup)
        out = await send(self.client, self.message.chat.id, text, markup)
        if out is not None and markup:
            cleanup.spawn(cleanup.purge(out.chat.id, out.id))
        return out

    async def alert(self, text: str):
        await self.query.answer(text, show_alert=True)


class Router:
    def __init__(self, bot, repo, cfg):
        self.bot, self.repo, self.cfg = bot, repo, cfg
        self.commands, self.callbacks = {}, {}
        self.inputs = {}  # state kind -> handler for the next message
        self.menu = {}  # reply-keyboard label -> handler

    def command(self, name, func):
        self.commands[name] = func

    def callback(self, prefix, func, admin=False):
        self.callbacks[prefix] = (func, admin)

    def install(self) -> None:
        self.bot.add_handler(MessageHandler(self._message, filters.private))
        self.bot.add_handler(CallbackQueryHandler(self._callback))

    async def _message(self, _, m):
        if not m.from_user or m.from_user.is_bot:
            return
        try:
            if self.repo.paused:  # checked first: touch_user writes, and a restore is replacing that data
                return await send(self.bot, m.chat.id, "🛠 Maintenance in progress. Try again in a minute.")
            user = await self.repo.touch_user(m.from_user)
            if user.get("blocked"):
                return
            text = (m.text or "").strip()
            if text.startswith("/"):
                name = text.split()[0][1:].split("@")[0].lower()
                func = self.commands.get(name, self.commands.get("start"))
                if user.get("logged_out") and name != "start":
                    return await send(self.bot, m.chat.id, "🔒 You are logged out. Send /start")
                await func(Ctx(self, user, m))
            elif text in self.menu and not user.get("logged_out"):
                await self.repo.clear_state(user["_id"])  # a menu tap cancels any pending input
                await self.menu[text](Ctx(self, user, m))
            elif not user.get("logged_out"):
                state = await self.repo.db.states.find_one({"_id": user["_id"]})
                handler = state and self.inputs.get(state["kind"])
                if handler:
                    try:
                        await handler(Ctx(self, user, m, seq=state.get("seq")))
                    except OrgGone:
                        await self.repo.clear_state(user["_id"])
                        await send(self.bot, m.chat.id, "That organisation no longer exists. Send /start")
        except Exception:
            log.exception("message handler failed")

    @staticmethod
    def _instant(prefix: str, parts) -> bool:
        """True when this button never shows a popup, so it can be answered without waiting."""
        if prefix in INSTANT:
            return True
        action = parts[1] if len(parts) > 1 else ""
        if prefix in QUIET_ACTIONS:
            return (action or "home") in QUIET_ACTIONS[prefix]
        if prefix in QUIET_EXCEPT:
            return action not in QUIET_EXCEPT[prefix]
        return False

    @staticmethod
    def _answer_once(q):
        """A button can be answered only once. Answer quickly, and never lose a late alert.
        Returns arm(delay): starts the background answer (0 = at the next loop turn)."""
        real, done = q.answer, []

        async def answer(text=None, show_alert=None, **kw):
            if not done:
                done.append(True)
                return await real(text, show_alert=show_alert, **kw)
            if text and show_alert:
                await q.message.reply_text(text, parse_mode=enums.ParseMode.DISABLED)

        def arm(delay):
            async def fallback():
                await asyncio.sleep(delay)
                try:
                    await answer()
                except Exception:
                    pass

            return asyncio.create_task(fallback())

        q.answer = answer
        return arm

    async def _callback(self, _, q):
        arm, started, timer = self._answer_once(q), time.monotonic(), None
        try:
            if not q.message or q.message.chat.id != q.from_user.id:
                return await q.answer()
            if self.repo.paused:
                return await q.answer("🛠 Maintenance in progress. Try again in a minute.", show_alert=True)
            parts = (q.data or "").split(":")
            prefix, at, seq = parts[0].partition("@")
            timer = arm(0 if self._instant(prefix, parts) else FAST_WAIT)  # spinner stops now, not after the handler
            user = await self.repo.touch_user(q.from_user)
            route = self.callbacks.get(prefix)
            # callback data can be forged: "@seq" is valid only on organisation menus and for Advance (>= 1)
            if not route or (at and not (prefix in SCOPED and seq.isdecimal() and int(seq) >= 1)):
                return await q.answer("Old button. Send /start", show_alert=True)
            await cleanup.touch(q.message)  # panel is in use: restart its idle timer
            func, admin = route
            admin = admin and not at  # organisation menus belong to the organisation's owner
            if user.get("blocked") or (admin and not is_admin(self.cfg, q.from_user.id)):
                return await q.answer("⛔ Not allowed", show_alert=True)
            if user.get("logged_out") and not admin:
                return await q.answer("🔒 Logged out. Send /start", show_alert=True)
            try:
                # leaving an input screen cancels it, so a later message is never taken as that input
                uses_state = prefix in ("lo", "pok", "pno", "who") or (
                    prefix in ("ao", "eb") and parts[1:2] in (["bfbeg"], ["bflat"], ["bfcont"])) or (
                    prefix == "os" and parts[1:2] == ["up"])
                if not uses_state:
                    await self.repo.clear_state(user["_id"])
                await func(Ctx(self, user, q.message, q, tuple(parts[1:]), int(seq) if at else None))
            except OrgGone:
                await self.repo.clear_state(user["_id"])
                return await q.answer("That organisation no longer exists.", show_alert=True)
            try:
                await q.answer()  # no-op if the handler already answered
            except Exception:
                pass
        except Exception:
            log.exception("callback failed: %s", q.data)
            try:
                await q.answer("⚠️ Something went wrong. Try again.", show_alert=True)
            except Exception:
                pass
        finally:
            if timer:
                timer.cancel()
            took = time.monotonic() - started
            if took > 1.0:
                log.warning("slow button %s: %.1f s", q.data, took)
