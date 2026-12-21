"""All queries used by the bot. Handlers never build queries themselves."""
import asyncio
import copy
import logging
import time
from datetime import timedelta

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from db.backup_repo import BackupRepo
from db.convert_repo import ConvertRepo
from db.dispatch_repo import DispatchRepo
from db.engine_backup_repo import EngineBackupRepo
from utils.timefmt import now_utc, today_key

log = logging.getLogger("repo")
USER_TTL = 10       # seconds a user document is reused before the next write (button speed)
OVERVIEW_TTL = 5    # seconds the slow part of the status block is reused
ORGS_TTL = 30       # safety cap for the organisations cache (any write to organisations drops it at once)


class Repo(DispatchRepo, ConvertRepo, BackupRepo, EngineBackupRepo):
    def __init__(self, database, cfg):
        self.db, self.cfg = database, cfg
        self._users = {}        # user id -> (time, document): saves one DB write per button tap
        self._no_state = set()  # users known to have no pending input state: clear_state skips the DB
        self._ov = {}           # user id -> (live orgs, time, data): status block cache
        self._orgs = {}         # user id -> (org_gen, time, rows): organisations of a user, dropped on any write
        self.src_gen = 0        # bumped when a source is added / removed (ingest reloads its source list)
        self.job_wake = asyncio.Event()  # set when a converter job is added: the converter loop wakes at once

    async def seed(self) -> None:
        """Insert default plans once; later edits in the DB are kept."""
        defaults = {
            "free": {"name": "Free", "price": "Free", "days": 0,
                     "limits": {"orgs": 0, "sources": 1, "engines": 1, "destinations": 1, "daily": 100}},
            "premium": {"name": "Premium", "price": self.cfg.premium_price, "days": self.cfg.premium_days,
                        "limits": {"orgs": 0, "sources": 0, "engines": 0, "destinations": 0, "daily": 0}},
        }  # 0 = unlimited (for free plan "orgs": 0 is also unlimited until the Advance module sets it)
        for key, doc in defaults.items():
            await self.db.plans.update_one({"_id": key}, {"$setOnInsert": doc}, upsert=True)
        # Module 4 smart organisations get seq 0 (buttons of other organisations carry their own seq)
        await self.db.organisations.update_many({"kind": "smart", "seq": {"$exists": False}}, {"$set": {"seq": 0}})
        await self._migrate_engine_backup()
        await self._migrate_smart_closer()
        await self._migrate_dest_on()

    async def _migrate_dest_on(self) -> None:
        """Advance has two switches now. Old organisations: the new one follows the old one, so nothing stops."""
        col = self.db.organisations
        await col.update_many({"kind": "advance", "dest_on": {"$exists": False}, "enabled": True}, {"$set": {"dest_on": True}})
        await col.update_many({"kind": "advance", "dest_on": {"$exists": False}}, {"$set": {"dest_on": False}})

    async def _migrate_smart_closer(self) -> None:
        """The Batch Message of Smart used to be one global (admin) setting. Now every organisation has its own:
        the admin's Smart organisation starts with a copy of the old global one."""
        glob = await self.db.settings.find_one({"owner_id": 0, "org_id": None, "key": "closer"})
        if not glob:
            return
        for owner in self.cfg.admin_ids:
            org = await self.db.organisations.find_one({"owner_id": owner, "kind": "smart"})
            if org and not await self.db.settings.find_one({"owner_id": owner, "org_id": org["_id"], "key": "closer"}):
                await self.db.settings.insert_one(
                    {"owner_id": owner, "org_id": org["_id"], "key": "closer", "value": glob["value"]})

    async def _migrate_engine_backup(self) -> None:
        """Engine Backup used to be one channel per organisation (options.eb_*). It now belongs to each engine."""
        for org in await self.db.organisations.find({"options.eb_chat_id": {"$ne": None}}).to_list():
            o = org.get("options") or {}
            engine = await self.db.engines.find_one({"org_id": org["_id"], "eb_chat_id": {"$exists": False}})
            if engine:
                await self.db.engines.update_one({"_id": engine["_id"]}, {"$set": {
                    "eb_chat_id": o.get("eb_chat_id"), "eb_title": o.get("eb_title"), "eb_on": bool(o.get("eb_on"))}})
            await self.db.organisations.update_one(
                {"_id": org["_id"]}, {"$unset": {"options.eb_chat_id": "", "options.eb_title": "", "options.eb_on": ""}})

    async def touch_user(self, tg_user) -> dict:
        hit = self._users.get(tg_user.id)
        if hit and time.monotonic() - hit[0] < USER_TTL:
            return dict(hit[1])  # a copy: handlers may edit it
        name = " ".join(x for x in (tg_user.first_name, tg_user.last_name) if x) or str(tg_user.id)
        user = await self.db.users.find_one_and_update(
            {"_id": tg_user.id},
            {"$set": {"name": name, "username": tg_user.username},
             "$setOnInsert": {"plan": "free", "plan_expires_at": None, "logged_out": False,
                              "blocked": False, "created_at": now_utc()}},
            upsert=True, return_document=ReturnDocument.AFTER)
        self._users[tg_user.id] = (time.monotonic(), user)
        return dict(user)

    async def set_logged_out(self, user_id: int, value: bool) -> None:
        self._users.pop(user_id, None)
        await self.db.users.update_one({"_id": user_id}, {"$set": {"logged_out": value}})
        self._users.pop(user_id, None)

    async def smart_org(self, user_id: int) -> dict:
        for o in await self.orgs(user_id):  # normal case: from the cache, no DB write on a button tap
            if o.get("kind") == "smart":
                return o
        query = {"owner_id": user_id, "kind": "smart"}
        try:
            return await self.db.organisations.find_one_and_update(
                query, {"$setOnInsert": {"name": "Smart Forwarding", "enabled": False, "order": 0, "seq": 0,
                                         "options": {}, "created_at": now_utc()}},
                upsert=True, return_document=ReturnDocument.AFTER)
        except DuplicateKeyError:  # two fast taps
            return await self.db.organisations.find_one(query)

    async def orgs(self, user_id: int) -> list:
        gen, hit = self.db.org_gen, self._orgs.get(user_id)
        if hit and hit[0] == gen and time.monotonic() - hit[1] < ORGS_TTL:
            return copy.deepcopy(hit[2])  # a copy: handlers may edit what they get
        rows = await self.db.organisations.find({"owner_id": user_id}).sort("order", 1).to_list()
        self._orgs[user_id] = (gen, time.monotonic(), rows)  # gen read BEFORE the query: a racing write makes it stale
        return copy.deepcopy(rows)

    async def toggle_org(self, org_id) -> None:
        org = await self.db.organisations.find_one({"_id": org_id})
        await self.db.organisations.update_one({"_id": org_id}, {"$set": {"enabled": not org["enabled"]}})

    async def toggle_dest(self, org_id) -> None:
        """Advance: Converter -> Destination switch."""
        org = await self.db.organisations.find_one({"_id": org_id})
        await self.db.organisations.update_one({"_id": org_id}, {"$set": {"dest_on": not org.get("dest_on", False)}})

    async def plan_of(self, user: dict):
        """Return (plan document, expiry or None), falling back to free when expired."""
        key, expiry = user.get("plan", "free"), user.get("plan_expires_at")
        if key != "free" and expiry and expiry <= now_utc():
            key, expiry = "free", None
        return await self.db.plans.find_one({"_id": key}), expiry

    async def _queue_counts(self, own: dict) -> dict:
        cursor = await self.db.queue.aggregate([
            {"$match": {**own, "status": {"$in": ["pending", "failed"]}}},
            {"$group": {"_id": "$status", "n": {"$sum": 1}}}])
        return {d["_id"]: d["n"] for d in await cursor.to_list()}

    async def overview(self, user_id: int, full: bool = False) -> dict:
        """Status block data. Every screen needs it, so it is kept to 3 queries; full=True (My Profile) adds counts."""
        own = {"owner_id": user_id}
        orgs = await self.orgs(user_id)  # always fresh: the ON / OFF marks must be right after a tap
        live = frozenset((o["_id"], bool(o["enabled"]), bool(o.get("dest_on"))) for o in orgs)
        hit = None if full else self._ov.get(user_id)
        if hit and hit[0] == live and time.monotonic() - hit[1] < OVERVIEW_TTL:
            rows, slot, queue, counts = hit[2]  # counts / queue / next slot change slowly: reused for a few seconds
        else:
            extra = (self.db.sources.count_documents(own), self.db.engines.count_documents(own),
                     self.db.destinations.count_documents(own)) if full else ()
            rows, slot, queue, *counts = await asyncio.gather(
                self.db.stats.find({**own, "day": today_key()}).to_list(),
                self.next_slot(user_id, orgs), self._queue_counts(own), *extra)
            if not full:
                self._ov[user_id] = (live, time.monotonic(), (rows, slot, queue, counts))
        sources, engines, destinations = counts or (0, 0, 0)
        return {
            "orgs": orgs,
            "sources": sources,
            "engines": engines,
            "destinations": destinations,
            "pending": queue.get("pending", 0),
            "failed": queue.get("failed", 0),
            "today": sum(r.get("forwarded", 0) for r in rows),
            "next": (slot[1]["title"], slot[0]["next_run_at"], slot[0]["count"]) if slot else None,
        }

    async def audit(self, user_id: int, action: str, detail: str = "") -> None:
        await self.db.logs.insert_one({"owner_id": user_id, "action": action, "detail": detail, "at": now_utc()})

    async def logout(self, user_id: int) -> None:
        """Drop the session and stop everything; configuration and history are kept."""
        await self.db.sessions.delete_one({"_id": user_id})
        await self.db.organisations.update_many({"owner_id": user_id}, {"$set": {"enabled": False}})
        await self.db.organisations.update_many({"owner_id": user_id, "kind": "advance"}, {"$set": {"dest_on": False}})
        await self.set_logged_out(user_id, True)
        await self.audit(user_id, "logout")

    # ---- short-lived conversation state (survives restarts) ----
    async def set_state(self, user_id: int, seconds: int, **fields) -> None:
        self._no_state.discard(user_id)
        await self.db.states.replace_one(
            {"_id": user_id}, {"_id": user_id, "expires_at": now_utc() + timedelta(seconds=seconds), **fields},
            upsert=True)

    async def take_state(self, user_id: int, **match):
        """Atomically consume a state, so a button or answer works only once."""
        return await self.db.states.find_one_and_delete({"_id": user_id, **match})

    async def clear_state(self, user_id: int) -> None:
        if user_id in self._no_state:  # nothing to delete: no DB call on most button taps
            return
        self._no_state.add(user_id)  # before the delete, so a set_state meanwhile is never hidden
        try:
            await self.db.states.delete_one({"_id": user_id})
        except Exception:
            self._no_state.discard(user_id)
            raise

    # ---- premium requests ----
    async def request_premium(self, user_id: int):
        try:
            res = await self.db.payments.insert_one(
                {"user_id": user_id, "status": "pending", "created_at": now_utc()})
            return res.inserted_id
        except DuplicateKeyError:
            return None

    async def decide_premium(self, payment_id, admin_id: int, approve: bool):
        pay = await self.db.payments.find_one_and_update(
            {"_id": payment_id, "status": "pending"},
            {"$set": {"status": "approved" if approve else "rejected", "decided_by": admin_id}})
        if pay and approve:
            plan = await self.db.plans.find_one({"_id": "premium"})
            user = await self.db.users.find_one({"_id": pay["user_id"]})
            old = user.get("plan_expires_at") if user.get("plan") == "premium" else None
            start = old if old and old > now_utc() else now_utc()  # renewals extend
            await self.db.users.update_one(
                {"_id": pay["user_id"]},
                {"$set": {"plan": "premium", "plan_expires_at": start + timedelta(days=plan["days"])}})
            self._users.pop(pay["user_id"], None)
        return pay

    # ---- admin-managed premium ----
    async def grant_premium(self, user_id: int, days: int):
        # Adds days to the user's premium (renewals extend). Works even if the user has not started the bot yet.
        user = await self.db.users.find_one({"_id": user_id})
        old = user.get("plan_expires_at") if user and user.get("plan") == "premium" else None
        start = old if old and old > now_utc() else now_utc()
        until = start + timedelta(days=days)
        await self.db.users.update_one(
            {"_id": user_id},
            {"$set": {"plan": "premium", "plan_expires_at": until},
             "$setOnInsert": {"name": str(user_id), "username": None, "logged_out": False,
                              "blocked": False, "created_at": now_utc()}},
            upsert=True)
        self._users.pop(user_id, None)
        return until, bool(user)

    async def revoke_premium(self, user_id: int) -> bool:
        res = await self.db.users.update_one(
            {"_id": user_id, "plan": "premium"}, {"$set": {"plan": "free", "plan_expires_at": None}})
        self._users.pop(user_id, None)
        return bool(res.modified_count)

    async def premium_users(self) -> list:
        return await self.db.users.find(
            {"plan": "premium", "plan_expires_at": {"$gt": now_utc()}}).sort("plan_expires_at", 1).to_list()

    async def premium_text(self) -> str:
        return await self.get_setting(0, None, "premium_text") or ""

    async def set_premium_text(self, text: str) -> None:
        await self.set_setting(0, None, "premium_text", text)

    async def set_premium_days(self, days: int) -> None:
        await self.db.plans.update_one({"_id": "premium"}, {"$set": {"days": days}})

    # ---- Smart / Advance pipeline data ----
    async def org(self, org_id):
        return await self.db.organisations.find_one({"_id": org_id})

    async def set_option(self, org_id, key: str, value) -> None:
        await self.db.organisations.update_one({"_id": org_id}, {"$set": {f"options.{key}": value}})

    async def sources(self, org_id) -> list:
        return await self.db.sources.find({"org_id": org_id}).to_list()

    async def sources_by_chat(self, chat_id: int) -> list:
        return await self.db.sources.find({"chat_id": chat_id}).to_list()

    async def is_source(self, chat_id: int) -> bool:
        return bool(await self.db.sources.count_documents({"chat_id": chat_id}))

    async def is_engine(self, chat_id: int) -> bool:
        return bool(await self.db.engines.count_documents({"chat_id": chat_id}))

    async def is_backup_channel(self, chat_id: int) -> bool:
        return (await self.get_setting(0, None, "backup") or {}).get("chat_id") == chat_id

    async def add_source(self, org, chat_id: int, title: str, backup_src: bool = False) -> bool:
        """backup_src: the channel is an Engine Backup channel of ANOTHER account (it has its own forward-tag switch)."""
        try:
            doc = {"owner_id": org["owner_id"], "org_id": org["_id"], "chat_id": chat_id, "title": title,
                   "enabled": True, "last_msg_id": 0, "engine_chat_id": None}
            if backup_src:
                doc.update({"backup_src": True, "fwd_tag": None})
            await self.db.sources.insert_one(doc)
            self.src_gen += 1
            return True
        except DuplicateKeyError:
            return False

    async def engines(self, org_id) -> list:
        """Every engine channel of the organisation (several are allowed), oldest first."""
        return await self.db.engines.find({"org_id": org_id, "enabled": True}).sort("_id", 1).to_list()

    async def engine(self, org_id):
        """The first (default) engine. Sources / destinations without their own engine use it."""
        rows = await self.engines(org_id)
        return rows[0] if rows else None

    async def engine_by_chat(self, org_id, chat_id):
        return await self.db.engines.find_one({"org_id": org_id, "chat_id": chat_id, "enabled": True})

    async def engine_of(self, org_id, engine_chat_id=None):
        """The engine with this chat id, else the default one (old data has no engine on sources / destinations)."""
        if engine_chat_id:
            found = await self.engine_by_chat(org_id, engine_chat_id)
            if found:
                return found
        return await self.engine(org_id)

    async def source_of_chat(self, org_id, chat_id: int):
        return await self.db.sources.find_one({"org_id": org_id, "chat_id": chat_id})

    async def engine_for_source(self, org_id, chat_id: int):
        """The engine a source feeds."""
        src = await self.source_of_chat(org_id, chat_id)
        return await self.engine_of(org_id, (src or {}).get("engine_chat_id"))

    async def add_engine(self, org, chat_id: int, title: str) -> bool:
        """Add one more engine. Its Engine Backup slot exists from the start (channel is chosen later)."""
        try:
            await self.db.engines.insert_one({
                "owner_id": org["owner_id"], "org_id": org["_id"], "chat_id": chat_id, "title": title,
                "bot_username": None, "enabled": True, "eb_chat_id": None, "eb_title": None, "eb_on": True})
            return True
        except DuplicateKeyError:
            return False

    async def set_engine(self, org, chat_id: int, title: str) -> None:  # kept for old callers: the only engine
        await self.db.engines.delete_many({"org_id": org["_id"]})
        await self.add_engine(org, chat_id, title)

    async def set_source_engine(self, org_id, src_id, engine_chat_id: int) -> None:
        await self.db.sources.update_one({"_id": src_id, "org_id": org_id}, {"$set": {"engine_chat_id": engine_chat_id}})

    async def set_source_option(self, org_id, src_id, **fields) -> None:
        await self.db.sources.update_one({"_id": src_id, "org_id": org_id}, {"$set": fields})

    async def remove_engine(self, org, engine: dict) -> None:
        """Sources / destinations that used it fall back to the default engine; its queued posts stay queued."""
        for col in ("sources", "destinations"):
            await getattr(self.db, col).update_many({"org_id": org["_id"], "engine_chat_id": engine["chat_id"]},
                                                    {"$unset": {"engine_chat_id": ""}})
        await self.db.engines.delete_one({"_id": engine["_id"], "org_id": org["_id"]})

    async def engine_backup_slots(self, org_id) -> list:
        return await self.engines(org_id)

    async def enable_exclusive(self, org, field: str = "enabled") -> list:
        """Only ONE forwarding runs at a time per user: switching one ON switches the others OFF.
        field: "enabled" (Smart, or Advance Source -> Converter) or "dest_on" (Advance Converter -> Destination).
        Returns the names that were switched off."""
        others = await self.db.organisations.find(
            {"owner_id": org["owner_id"], "_id": {"$ne": org["_id"]},
             "$or": [{"enabled": True}, {"dest_on": True}]}).to_list()
        for o in others:
            off = {"enabled": False, "dest_on": False} if o.get("kind") == "advance" else {"enabled": False}
            await self.db.organisations.update_one({"_id": o["_id"]}, {"$set": off})
        await self.db.organisations.update_one({"_id": org["_id"]}, {"$set": {field: True}})
        return [o["name"] for o in others]

    async def remove_item(self, collection: str, org_id, item_id) -> None:
        await getattr(self.db, collection).delete_one({"_id": item_id, "org_id": org_id})
        if collection == "sources":
            self.src_gen += 1

    async def items(self, org_id, kind: str) -> list:
        return await self.db.filters.find({"org_id": org_id, "type": kind}).to_list()

    async def add_items(self, org, kind: str, values: list, limit: int = 200) -> int:
        have = [d["value"] for d in await self.items(org["_id"], kind)]
        added = 0
        for value in values:
            if value in have or len(have) >= limit:
                continue
            await self.db.filters.insert_one({"owner_id": org["owner_id"], "org_id": org["_id"],
                                              "type": kind, "value": value, "enabled": True})
            have.append(value)
            added += 1
        return added

    async def lists(self, org_id) -> dict:
        out = {}
        for d in await self.db.filters.find({"org_id": org_id, "enabled": True}).to_list():
            value = d["value"]
            out.setdefault(d["type"], []).append(tuple(value) if d["type"] == "replace" else value)
        return out

    async def claim_hash(self, org_id, key: str) -> bool:
        try:
            await self.db.processed.insert_one(
                {"org_id": org_id, "hash": key, "destination_id": None, "created_at": now_utc()})
            return True
        except DuplicateKeyError:
            return False

    async def release_hashes(self, org_id, keys: list) -> None:
        for key in keys:
            await self.db.processed.delete_one({"org_id": org_id, "hash": key, "destination_id": None})

    async def already_queued(self, org_id, chat_id: int, ids: list) -> bool:
        """Already in the engine queue, or already sent to the converter."""
        return bool(await self.db.queue.count_documents(
            {"org_id": org_id, "source_chat_id": chat_id, "payload.source_msg_ids": {"$in": ids}})
            or await self.db.conv_jobs.count_documents(
                {"org_id": org_id, "source_chat_id": chat_id, "msg_ids": {"$in": ids}}))

    async def enqueue(self, org, chat_id, ids, engine_chat_id, engine_ids, kinds) -> None:
        await self.db.queue.insert_one({
            "owner_id": org["owner_id"], "org_id": org["_id"], "source_chat_id": chat_id,
            "source_msg_id": ids[0], "destination_id": None, "status": "pending", "priority": 0,
            "attempts": 0, "scheduled_at": now_utc(), "claimed_at": None,
            "payload": {"engine_chat_id": engine_chat_id, "engine_msg_ids": engine_ids,
                        "source_msg_ids": ids, "kinds": kinds}})

    async def enqueue_direct(self, org, chat_id, ids, post_ids, kinds, keys, origin="new", backfill_id=None) -> bool:
        """Smart (no engine): the queue points at the SOURCE posts. Text rules, header / footer and media FX are
        applied when the post is sent. engine_chat_id / engine_msg_ids hold the source chat and the posts to send."""
        try:
            await self.db.queue.insert_one({
                "owner_id": org["owner_id"], "org_id": org["_id"], "source_chat_id": chat_id,
                "source_msg_id": ids[0], "destination_id": None, "status": "pending",
                "priority": 0 if origin == "new" else 1, "attempts": 0, "scheduled_at": now_utc(),
                "claimed_at": None, "keys": keys, "backfill_id": backfill_id,
                "payload": {"direct": True, "engine_chat_id": chat_id, "engine_msg_ids": post_ids,
                            "source_msg_ids": ids, "kinds": kinds}})
            return True
        except DuplicateKeyError:
            return False

    async def reset_seen(self, org_id) -> None:
        """Called on switch ON, so posts from the OFF period are not replayed later."""
        await self.db.sources.update_many({"org_id": org_id}, {"$set": {"last_msg_id": 0}})

    async def get_setting(self, owner_id: int, org_id, key: str):
        doc = await self.db.settings.find_one({"owner_id": owner_id, "org_id": org_id, "key": key})
        return doc["value"] if doc else None

    async def set_setting(self, owner_id: int, org_id, key: str, value) -> None:
        await self.db.settings.update_one({"owner_id": owner_id, "org_id": org_id, "key": key},
                                          {"$set": {"value": value}}, upsert=True)
