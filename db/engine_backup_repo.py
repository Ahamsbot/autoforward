"""Queries for Module 4E: per-organisation Engine Backup channel, backup_queue, and old-post engine backup."""
from datetime import timedelta

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from utils.timefmt import now_utc

EB_STATES = ("pending", "sending", "done", "failed", "skipped")
EB_DELAY = 600   # seconds: a live engine post is copied to its Engine Backup channel only after this long


class EngineBackupRepo:
    async def is_engine_backup(self, chat_id: int) -> bool:
        return bool(await self.db.engines.count_documents({"eb_chat_id": chat_id}))

    async def engine_backup_owner(self, chat_id: int):
        """Owner (bot user) whose engine has this channel as its Engine Backup, else None."""
        row = await self.db.engines.find_one({"eb_chat_id": chat_id})
        return row["owner_id"] if row else None

    async def set_engine_backup(self, engine_id, chat_id, title) -> None:
        """Channel set -> backup is ON at once; channel removed -> OFF."""
        await self.db.engines.update_one({"_id": engine_id}, {"$set": {
            "eb_chat_id": chat_id, "eb_title": title, "eb_on": bool(chat_id)}})

    async def toggle_engine_backup(self, engine_id, value: bool) -> None:
        await self.db.engines.update_one({"_id": engine_id}, {"$set": {"eb_on": value}})

    async def claim_eb_hash(self, org_id, eb_chat_id: int, key: str) -> bool:
        try:
            await self.db.processed.insert_one(
                {"org_id": org_id, "hash": key, "destination_id": f"eb:{eb_chat_id}", "created_at": now_utc()})
            return True
        except DuplicateKeyError:
            return False

    async def release_eb_hashes(self, org_id, eb_chat_id: int, keys: list) -> None:
        dest = f"eb:{eb_chat_id}"
        for key in keys:
            await self.db.processed.delete_one({"org_id": org_id, "hash": key, "destination_id": dest})

    async def eb_queue_exists(self, org_id, engine_chat_id: int, eb_chat_id: int, ids: list) -> bool:
        return bool(await self.db.backup_queue.count_documents(
            {"org_id": org_id, "payload.engine_chat_id": engine_chat_id,
             "payload.backup_chat_id": eb_chat_id,
             "status": {"$in": ["pending", "sending", "done"]},
             "payload.engine_msg_ids": {"$in": ids}}))

    async def enqueue_engine_backup(self, org, engine_chat_id: int, engine_ids: list, eb_chat_id: int,
                                    keys: list, backfill_id=None, delay: int = 0) -> bool:
        """delay: seconds before the copy may be made (live posts use EB_DELAY)."""
        if await self.eb_queue_exists(org["_id"], engine_chat_id, eb_chat_id, engine_ids):
            return False
        await self.db.backup_queue.insert_one({
            "owner_id": org["owner_id"], "org_id": org["_id"], "status": "pending",
            "attempts": 0, "retry_at": now_utc() + timedelta(seconds=delay), "backfill_id": backfill_id,
            "priority": 1 if backfill_id else 0, "error": None, "created_at": now_utc(),
            "payload": {"engine_chat_id": engine_chat_id, "engine_msg_ids": engine_ids,
                        "backup_chat_id": eb_chat_id, "keys": keys}})
        return True

    async def drop_engine_backup_queue(self, org_id, engine_chat_id: int) -> None:
        """The backup channel of an engine changed or was removed: waiting copies for the old channel are dropped."""
        query = {"org_id": org_id, "payload.engine_chat_id": engine_chat_id, "status": "pending"}
        for item in await self.db.backup_queue.find(query).to_list():
            p = item.get("payload") or {}
            if p.get("backup_chat_id"):
                await self.release_eb_hashes(item["org_id"], p["backup_chat_id"], p.get("keys", []))
        await self.db.backup_queue.delete_many(query)

    async def reset_sending_backups(self) -> None:
        await self.db.backup_queue.update_many({"status": "sending"}, {"$set": {"status": "pending"}})

    async def claim_backup_item(self):
        """Next due copy of an engine whose Engine Backup is ON (pipeline enabled, channel set)."""
        now = now_utc()
        orgs = await self.db.organisations.find({"$or": [{"enabled": True}, {"dest_on": True}]}).to_list()
        if not orgs:
            return None
        ids = [o["_id"] for o in orgs]
        pairs = [{"org_id": e["org_id"], "payload.engine_chat_id": e["chat_id"]}
                 for e in await self.db.engines.find(
                     {"org_id": {"$in": ids}, "eb_on": True, "eb_chat_id": {"$ne": None}}).to_list()]
        if not pairs:
            return None
        return await self.db.backup_queue.find_one_and_update(
            {"$or": pairs, "status": "pending", "retry_at": {"$lte": now}},
            {"$set": {"status": "sending", "claimed_at": now}},
            sort=[("priority", 1), ("created_at", 1)], return_document=ReturnDocument.AFTER)

    async def finish_backup_item(self, item_id, status: str, error=None) -> None:
        await self.db.backup_queue.update_one(
            {"_id": item_id}, {"$set": {"status": status, "error": error}})

    async def retry_backup_item(self, item_id, attempts: int, seconds: float, error=None) -> None:
        await self.db.backup_queue.update_one({"_id": item_id}, {"$set": {
            "status": "pending", "attempts": attempts, "error": error,
            "retry_at": now_utc() + timedelta(seconds=seconds)}})

    @staticmethod
    def _eb_scope(org_id, engine_chat_id=None) -> dict:
        return {"org_id": org_id, **({"payload.engine_chat_id": engine_chat_id} if engine_chat_id else {})}

    async def eb_queue_counts(self, org_id, engine_chat_id=None) -> dict:
        scope = self._eb_scope(org_id, engine_chat_id)
        return {s: await self.db.backup_queue.count_documents({**scope, "status": s}) for s in EB_STATES}

    async def retry_failed_backups(self, org_id, engine_chat_id=None) -> int:
        scope = self._eb_scope(org_id, engine_chat_id)
        rows = await self.db.backup_queue.find({**scope, "status": "failed"}).to_list()
        for item in rows:
            p = item.get("payload") or {}
            eb_chat = p.get("backup_chat_id")
            if eb_chat:
                for key in p.get("keys", []):
                    await self.claim_eb_hash(org_id, eb_chat, key)
        res = await self.db.backup_queue.update_many(
            {**scope, "status": "failed"},
            {"$set": {"status": "pending", "attempts": 0, "retry_at": now_utc(), "error": None}})
        return res.modified_count

    # ---- old-post engine backup runs (stored in backfills with kind="engine_backup") ----
    async def create_eb_run(self, org, engine: dict, start_id: int, end_id) -> bool:
        if await self.active_eb_run(org["_id"], engine["chat_id"]):
            return False
        await self.db.backfills.insert_one({
            "owner_id": org["owner_id"], "org_id": org["_id"], "kind": "engine_backup",
            "source_chat_id": engine["chat_id"], "title": engine["title"],
            "start_id": start_id, "end_id": end_id, "cursor": start_id - 1, "size": 20,
            "status": "running", "scanned": 0, "queued": 0, "filtered": 0, "duplicate": 0,
            "empty_streak": 0, "created_at": now_utc()})
        return True

    async def active_eb_run(self, org_id, engine_chat_id=None):
        scope = {"source_chat_id": engine_chat_id} if engine_chat_id else {}
        return await self.db.backfills.find_one(
            {"org_id": org_id, "kind": "engine_backup", **scope, "status": {"$in": ["running", "paused"]}})

    async def last_eb_run(self, org_id, engine_chat_id=None):
        scope = {"source_chat_id": engine_chat_id} if engine_chat_id else {}
        rows = await self.db.backfills.find({"org_id": org_id, "kind": "engine_backup", **scope}) \
            .sort("created_at", -1).limit(1).to_list()
        return rows[0] if rows else None

    async def running_eb_runs(self) -> list:
        return await self.db.backfills.find({"kind": "engine_backup", "status": "running"}).to_list()

    async def open_eb_jobs(self, bf_id) -> int:
        return await self.db.backup_queue.count_documents(
            {"backfill_id": bf_id, "status": {"$in": ["pending", "sending"]}})

    async def cancel_eb_run(self, bf: dict) -> None:
        await self.db.backfills.delete_one({"_id": bf["_id"]})
        query = {"backfill_id": bf["_id"], "status": "pending"}
        for item in await self.db.backup_queue.find(query).to_list():
            p = item.get("payload") or {}
            if p.get("backup_chat_id"):
                await self.release_eb_hashes(item["org_id"], p["backup_chat_id"], p.get("keys", []))
        await self.db.backup_queue.delete_many(query)
