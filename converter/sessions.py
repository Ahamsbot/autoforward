"""The user's own Telegram account (userbot). A bot cannot message another bot, so the converter
bot is talked to through the account whose session string the user saved (collection `sessions`)."""
import asyncio
import logging
import time

from pyrogram import Client, filters
from pyrogram.errors import (AuthKeyUnregistered, SessionPasswordNeeded, SessionRevoked, Unauthorized,
                             UserDeactivated, UserDeactivatedBan)
from pyrogram.handlers import EditedMessageHandler, MessageHandler

log = logging.getLogger("sessions")
LOGIN_TTL = 600  # seconds a half-finished phone login may stay open
DEAD = (AuthKeyUnregistered, SessionRevoked, Unauthorized, UserDeactivated, UserDeactivatedBan)


class NoSession(Exception):
    """No usable account for this user."""


class NeedPassword(Exception):
    """The account has two-step verification: ask for the password."""


class UserSessions:
    def __init__(self, repo, cfg, on_message):
        self.repo, self.cfg, self.on_message = repo, cfg, on_message
        self.clients, self.locks = {}, {}
        self.on_post = None  # set by Ingest: (uid, message) for channel/group posts
        self.logins = {}  # uid -> {client, phone, hash, at}: phone logins in progress

    def _make(self, uid: int, session: str) -> Client:
        kw = dict(api_id=self.cfg.api_id, api_hash=self.cfg.api_hash, session_string=session, in_memory=True, workers=4)
        try:  # parallel uploads / downloads (default 1)
            return Client(f"user_{uid}", max_concurrent_transmissions=4, **kw)
        except TypeError:
            return Client(f"user_{uid}", **kw)

    async def get(self, uid: int) -> Client:
        """The started client of this user (started on first use)."""
        async with self.locks.setdefault(uid, asyncio.Lock()):
            client = self.clients.get(uid)
            if client and client.is_connected:
                return client
            session = await self.repo.session_of(uid)
            if not session:
                raise NoSession("No account session saved")
            client = self._make(uid, session)

            async def handler(_, m):
                await self.on_message(uid, m)

            flt = filters.private & filters.incoming
            client.add_handler(MessageHandler(handler, flt))
            client.add_handler(EditedMessageHandler(handler, flt))

            async def post_handler(_, m):
                if self.on_post:
                    await self.on_post(uid, m)

            client.add_handler(MessageHandler(post_handler, filters.channel | filters.group))
            try:
                await client.start()
            except DEAD as e:
                await self.repo.drop_session(uid)
                raise NoSession(f"Session no longer valid ({type(e).__name__}). Add it again.") from e
            except Exception as e:
                raise NoSession(f"Cannot start the account ({type(e).__name__})") from e
            try:  # in-memory session: learn every chat once, or channel IDs cannot be resolved
                async for _ in client.get_dialogs():
                    pass
            except Exception as e:
                log.warning("could not load chats of %s: %s", uid, e)
            self.clients[uid] = client
            return client

    async def validate(self, session: str) -> str:
        """Start a throw-away client; returns the account name or raises ValueError."""
        client = self._make(0, session)
        try:
            await client.start()
            me = await client.get_me()
            if me.is_bot:
                raise ValueError("That is a bot session. Use a normal user account.")
            return me.first_name or str(me.id)
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Invalid session ({type(e).__name__})") from e
        finally:
            if client.is_connected:
                await client.stop()

    # ---------- phone login (creates the session string for the user) ----------
    async def login_cancel(self, uid: int) -> None:
        job = self.logins.pop(uid, None)
        if job and job["client"].is_connected:
            try:
                await job["client"].disconnect()
            except Exception:
                log.warning("could not close login client %s", uid)

    async def login_start(self, uid: int, phone: str) -> None:
        """Connect and ask Telegram to send a login code. Raises pyrogram errors for the caller to explain."""
        now = time.monotonic()
        for other in [u for u, j in self.logins.items() if now - j["at"] > LOGIN_TTL]:
            await self.login_cancel(other)  # forgotten logins must not keep connections open
        await self.login_cancel(uid)
        client = Client(f"login_{uid}", api_id=self.cfg.api_id, api_hash=self.cfg.api_hash, in_memory=True)
        await client.connect()
        try:
            sent = await client.send_code(phone)
        except BaseException:
            await client.disconnect()
            raise
        self.logins[uid] = {"client": client, "phone": phone, "hash": sent.phone_code_hash, "at": now}

    def _job(self, uid: int) -> dict:
        job = self.logins.get(uid)
        if not job or time.monotonic() - job["at"] > LOGIN_TTL:
            raise ValueError("Login expired. Start again.")
        return job

    async def _finish(self, uid: int, user) -> tuple:
        job = self.logins[uid]
        if getattr(user, "is_bot", False):
            raise ValueError("That is a bot account. Use a normal user account.")
        session = await job["client"].export_session_string()
        name = getattr(user, "first_name", None) or str(user.id)
        await self.login_cancel(uid)
        return session, name

    async def login_code(self, uid: int, code: str) -> tuple:
        """(session string, account name). Raises NeedPassword when two-step verification is on."""
        job = self._job(uid)
        try:
            user = await job["client"].sign_in(job["phone"], job["hash"], code)
        except SessionPasswordNeeded:
            raise NeedPassword() from None
        if not hasattr(user, "id"):  # TermsOfService: this phone has no Telegram account yet
            await self.login_cancel(uid)
            raise ValueError("This number has no Telegram account. Sign up in the Telegram app first.")
        return await self._finish(uid, user)

    async def login_password(self, uid: int, password: str) -> tuple:
        job = self._job(uid)
        return await self._finish(uid, await job["client"].check_password(password))

    async def drop(self, uid: int) -> None:
        client = self.clients.pop(uid, None)
        if client and client.is_connected:
            try:
                await client.stop()
            except Exception:
                log.warning("could not stop client %s", uid)

    async def stop(self) -> None:
        for uid in list(self.logins):
            await self.login_cancel(uid)
        for uid in list(self.clients):
            await self.drop(uid)
