"""The engine stage, shared by Smart and Advance: blur/watermark -> upload to the engine -> queue."""
import logging

from pymongo.errors import DuplicateKeyError

from forwarding.adapter import send_copies
from media.settings import fx_of
from db.engine_backup_repo import EB_DELAY
from pipeline.process import dup_key

log = logging.getLogger("flow")


class Flow:
    def __init__(self, bot, repo, media, sessions):
        self.sessions = sessions
        self.bot, self.repo, self.media = bot, repo, media

    async def to_engine(self, org, engine, src_chat: int, src_ids: list, posts: list, messages: dict,
                        client=None, local: bool = False) -> None:
        """posts are final (header/footer done). client/local: set when the posts come from another
        account (converter replies), whose files must be downloaded and uploaded again."""
        fx = fx_of(org.get("options"))
        logo = await self.repo.get_setting(org["owner_id"], org["_id"], "wm_image")
        account = await self.sessions.get(org["owner_id"])
        async with self.media.processed(messages, posts, fx, logo, client or account, local) as ready:
            if not await self.repo.org(org["_id"]):  # deleted while converting
                return
            sent = await send_copies(account, engine["chat_id"], ready)
        try:
            await self.repo.enqueue(org, src_chat, src_ids, engine["chat_id"], sent, [p.kind for p in posts])
        except DuplicateKeyError:  # the same post was queued meanwhile: remove the extra copy
            log.warning("duplicate engine copy for %s/%s removed", src_chat, src_ids[0])
            try:
                await account.delete_messages(engine["chat_id"], sent)
            except Exception:
                log.warning("could not remove the extra engine copy")
            return
        eb_chat = engine.get("eb_chat_id")  # every engine has its own Engine Backup channel
        if engine.get("eb_on") and eb_chat:
            await self._queue_engine_backup(org, engine["chat_id"], sent, eb_chat, ready)

    async def _queue_engine_backup(self, org, engine_chat_id: int, sent: list, eb_chat: int, posts: list) -> None:
        claimed = []
        queued = False
        try:
            fresh = []
            for mid, p in zip(sent, posts):
                k = f"em:{engine_chat_id}:{mid}"
                if not await self.repo.claim_eb_hash(org["_id"], eb_chat, k):
                    continue
                claimed.append(k)
                dk = dup_key(p)
                if dk:
                    if not await self.repo.claim_eb_hash(org["_id"], eb_chat, dk):
                        continue
                    claimed.append(dk)
                fresh.append(mid)
            if not fresh:
                return
            # copied 600 seconds later (EB_DELAY), as a plain copy without forward tag
            queued = await self.repo.enqueue_engine_backup(org, engine_chat_id, fresh, eb_chat, claimed,
                                                           delay=EB_DELAY)
        finally:
            if not queued:
                await self.repo.release_eb_hashes(org["_id"], eb_chat, claimed)
