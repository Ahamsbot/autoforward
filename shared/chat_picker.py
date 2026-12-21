"""Chat picker: the channel list buttons and the cached chats of the logged-in account."""
import logging
import time

from pyrogram import enums, filters, raw, utils
from pyrogram.handlers import ChatMemberUpdatedHandler, MessageHandler

from utils.ui import btn


log = logging.getLogger("chats")


PICK_PAGE = 8


TTL = 300


ADMIN = (enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR)


_admin = {}  # (uid, chat_id) -> (checked at, bool)


_chats = {}  # uid -> (loaded at, list)


async def ensure_peer(client, chat_id) -> None:
    """The session is in memory: after a restart the bot must re-learn a channel before using it."""
    if not isinstance(chat_id, int) or chat_id > -1000000000000:
        return
    try:
        await client.resolve_peer(chat_id)
    except Exception:  # bots may ask with access_hash 0 for channels they are in
        await client.invoke(raw.functions.channels.GetChannels(
            id=[raw.types.InputChannel(channel_id=-1000000000000 - chat_id, access_hash=0)]))


def usable(chat) -> bool:
    # basic groups are left out: their message ids cannot be fetched per chat (catch-up would break)
    return getattr(chat.type, "name", "") in ("CHANNEL", "SUPERGROUP", "FORUM")


async def remember(repo, chat) -> None:
    if usable(chat):
        await repo.db.chats.update_one({"_id": chat.id}, {"$set": {"title": chat.title or str(chat.id)}},
                                       upsert=True)


def install(bot, repo) -> None:
    seen = {}

    async def on_post(_, m):
        try:
            if seen.get(m.chat.id) != m.chat.title and not repo.paused:
                await remember(repo, m.chat)
                seen[m.chat.id] = m.chat.title
        except Exception:
            log.exception("could not remember chat")

    async def on_member(client, u):
        try:
            member = u.new_chat_member or u.old_chat_member
            if repo.paused or not member or not member.user or not member.user.is_self:
                return
            _clear(u.chat.id)
            seen.pop(u.chat.id, None)
            new = u.new_chat_member
            if new and new.status in (*ADMIN, enums.ChatMemberStatus.MEMBER):
                await remember(repo, u.chat)
            else:
                await repo.db.chats.delete_one({"_id": u.chat.id})
        except Exception:
            log.exception("could not update chat list")

    bot.add_handler(MessageHandler(on_post, filters.channel | filters.group), group=5)
    bot.add_handler(ChatMemberUpdatedHandler(on_member), group=5)


def _clear(chat_id=None, uid=None) -> None:
    for key in [k for k in _admin if k[1] == chat_id or k[0] == uid]:
        del _admin[key]


async def pick_rows(ctx, selected: dict, prefix: str, page: int, pager: str, extra=None):
    """One button per chat the user is admin of (and every selected one). Returns button rows."""
    found = await account_chats(ctx)
    pinned = {c for c, _, p in found if p}
    titles = {c: t for c, t, _ in found}
    for c, t in selected.items():
        titles.setdefault(c, t)
    ordered = [c for c, _, _ in found] + [c for c in selected if c not in {x[0] for x in found}]
    page = max(0, min(page, (len(ordered) - 1) // PICK_PAGE))
    rows = []
    for c in ordered[page * PICK_PAGE:(page + 1) * PICK_PAGE]:
        row = [btn(f"{'✅' if c in selected else '⬜'} {'📌 ' if c in pinned else ''}{titles[c][:40]}", f"{prefix}:{c}:{page}", plain=True)]
        if extra and c in selected:
            row.append(extra(c))
        rows.append(row)
    nav_row = []
    if page:
        nav_row.append(btn("◀️ Prev", f"{pager}:{page - 1}"))
    if (page + 1) * PICK_PAGE < len(ordered):
        nav_row.append(btn("Next ▶️", f"{pager}:{page + 1}"))
    if nav_row:
        rows.append(nav_row)
    return rows


async def account_chats(ctx) -> list:
    """[(chat_id, title, pinned)] from the logged-in account, cached for TTL seconds."""
    hit = _chats.get(ctx.uid)
    if hit and time.monotonic() - hit[0] < TTL:
        return hit[1]
    try:
        client = await ctx.router.converter.sessions.get(ctx.uid)
        pinned = []
        try:
            r = await client.invoke(raw.functions.messages.GetPinnedDialogs(folder_id=0))
            pinned = [utils.get_peer_id(d.peer) for d in r.dialogs]
        except Exception as e:
            log.debug("pinned dialogs failed: %s", e)
        found = {}
        async for d in client.get_dialogs(limit=300):
            if usable(d.chat):
                found[d.chat.id] = d.chat.title or str(d.chat.id)
    except Exception as e:
        log.warning("cannot list chats of %s: %s", ctx.uid, e)
        return []
    order = [c for c in pinned if c in found] + [c for c in found if c not in pinned]
    result = [(c, found[c], c in pinned) for c in order]
    _chats[ctx.uid] = (time.monotonic(), result)
    return result


def refresh(uid: int) -> None:
    _chats.pop(uid, None)
    _clear(uid=uid)
