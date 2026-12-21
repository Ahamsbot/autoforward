"""Find a channel from an id / @username / forwarded post, check access, link it as source or engine."""
import re

from pyrogram import enums

from shared import chat_picker as chats


async def resolve_channel(ctx, need_post: bool, groups: bool = False, as_bot: bool = False):
    """Return (chat, None) or (None, error). The user and the bot must both be admins."""
    m = ctx.message
    origin = getattr(m, "forward_origin", None)
    forwarded = (getattr(origin, "chat", None) or getattr(origin, "sender_chat", None)
                 or getattr(m, "forward_from_chat", None))
    ref = forwarded.id if forwarded else (m.text or "").strip()
    if isinstance(ref, str):
        ref = re.sub(r"^(https?://)?t\.me/", "@", ref)
        if re.fullmatch(r"-100\d{5,}", ref):
            ref = int(ref)
        elif not re.fullmatch(r"@?[A-Za-z]\w{3,31}", ref):
            return None, "Invalid channel. Use @username, -100… ID or forward a post."
    return await check_channel(ctx, ref, need_post, groups, as_bot)


async def check_channel(ctx, ref, need_post: bool, groups: bool = False, as_bot: bool = False):
    """The logged-in account does the forwarding, so the bot needs no rights in these channels."""
    if as_bot:  # the settings-backup channel: the bot itself uploads there
        return await _check_as_bot(ctx, ref, need_post, groups)
    admin = (enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR)
    try:
        client = await ctx.router.converter.sessions.get(ctx.uid)
    except Exception:
        return None, "Log in first (🔑 Login on the Home screen)."
    try:
        chat = await client.get_chat(ref)
        is_channel = chat.type == enums.ChatType.CHANNEL
        if not (is_channel or groups and chats.usable(chat)):
            return None, "That is not a channel or supergroup."
        me = await client.get_chat_member(chat.id, "me")
        if need_post and is_channel and (me.status not in admin or (
                me.status != enums.ChatMemberStatus.OWNER
                and not getattr(me.privileges, "can_post_messages", False))):
            return None, "Your account cannot post in that channel."
    except Exception as e:
        return None, f"Your account cannot access that chat ({type(e).__name__}). Join it first."
    return chat, None


async def _check_as_bot(ctx, ref, need_post: bool, groups: bool = False):
    admin = (enums.ChatMemberStatus.OWNER, enums.ChatMemberStatus.ADMINISTRATOR)
    try:
        await chats.ensure_peer(ctx.client, ref)
        chat = await ctx.client.get_chat(ref)
        is_channel = chat.type == enums.ChatType.CHANNEL
        if not (is_channel or groups and chats.usable(chat)):
            return None, "That is not a channel or supergroup." if groups else "That is not a channel."
        me = await ctx.client.get_chat_member(chat.id, "me")
        if me.status not in admin:
            return None, "Make the bot an admin of that channel first."
        if need_post and is_channel and not getattr(me.privileges, "can_post_messages", False):
            return None, "The bot needs the Post Messages permission."
        if (await ctx.client.get_chat_member(chat.id, ctx.uid)).status not in admin:
            return None, "You must be an admin of that channel."
    except Exception as e:
        return None, f"Cannot access that channel ({type(e).__name__}). Check that the bot is admin there."
    await chats.remember(ctx.repo, chat)
    return chat, None


async def save_channel(ctx, org, field: str):
    chat, error = await resolve_channel(ctx, field == "engine", groups=True)
    return error or await link_channel(ctx, org, field, chat)


async def link_channel(ctx, org, field: str, chat):
    if await ctx.repo.is_backup_channel(chat.id):
        return "That is a backup channel."
    backup_src = False
    eb_owner = await ctx.repo.engine_backup_owner(chat.id)
    if eb_owner is not None:  # an Engine Backup channel: only another account may use it, and only as a source
        if field != "source":
            return "That is an Engine Backup channel."
        if eb_owner == org["owner_id"]:
            return "That is your own Engine Backup channel. Use it as a source from another account."
        backup_src = True
    if await ctx.repo.is_destination(chat.id):
        return "A destination channel cannot be a source or engine (it would loop)."
    if field == "source":
        if await ctx.repo.is_engine(chat.id):
            return "An engine channel cannot be a source (it would loop)."
        plan, _ = await ctx.repo.plan_of(ctx.user)
        limit = plan["limits"]["sources"]
        if not ctx.is_admin and limit and len(await ctx.repo.sources(org["_id"])) >= limit:
            return f"Your plan allows {limit} source(s). Unlock Premium for more."
        if not await ctx.repo.add_source(org, chat.id, chat.title, backup_src=backup_src):
            return "Already added."
    else:
        if await ctx.repo.is_source(chat.id):
            return "A source channel cannot be the engine (it would loop)."
        if await ctx.repo.engine_taken(chat.id, org["_id"]):
            return "That channel is already the engine of another organisation."
        plan, _ = await ctx.repo.plan_of(ctx.user)
        limit = plan["limits"]["engines"]
        if not ctx.is_admin and limit and len(await ctx.repo.engines(org["_id"])) >= limit:
            return f"Your plan allows {limit} engine channel(s). Unlock Premium for more."
        if not await ctx.repo.add_engine(org, chat.id, chat.title):
            return "Already added."
    return None
