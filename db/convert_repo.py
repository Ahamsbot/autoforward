"""Queries for Advance organisations: create/delete, account sessions, converter jobs, old-post runs."""
import time

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

from utils.timefmt import now_utc
from datetime import timedelta

JOB_STATES = ("pending", "sending", "done", "failed", "skipped")
ORG_DATA = ("sources", "engines", "destinations", "schedules", "batches", "queue", "filters",
            "processed", "backup_queue", "stats", "conv_jobs", "backfills")


class ConvertRepo:
    # ---- organisations ----
    async def new_org(self, owner_id: int, name: str) -> dict:
        user = await self.db.users.find_one_and_update(
            {"_id": owner_id}, {"$inc": {"org_seq": 1}}, return_document=ReturnDocument.AFTER)
        seq = user["org_seq"]
        # enabled = Source -> Converter switch, dest_on = Converter -> Destination switch (two parts of Advance)
        doc = {"owner_id": owner_id, "seq": seq, "kind": "advance", "name": name, "enabled": False,
               "dest_on": False, "order": seq, "options": {}, "created_at": now_utc()}
        doc["_id"] = (await self.db.organisations.insert_one(doc)).inserted_id
        return doc

    async def org_by_seq(self, owner_id: int, seq: int):
        return next((o for o in await self.orgs(owner_id) if o.get("seq") == seq), None)

    async def advance_orgs(self, owner_id: int) -> list:
        return await self.db.organisations.find({"owner_id": owner_id, "kind": "advance"}).sort("seq", 1).to_list()

    async def rename_org(self, org_id, name: str) -> None:
        await self.db.organisations.update_one({"_id": org_id}, {"$set": {"name": name}})

    async def delete_org(self, org: dict) -> None:
        """Remove one organisation and only its own data."""
        oid = org["_id"]
        await self.db.organisations.update_one({"_id": oid}, {"$set": {"enabled": False}})
        await self.cancel_batches({"org_id": oid})
        for col in ORG_DATA:
            await getattr(self.db, col).delete_many({"org_id": oid})
        await self.db.settings.delete_many({"owner_id": org["owner_id"], "org_id": oid})
        await self.db.organisations.delete_one({"_id": oid})
        self.src_gen += 1
        await self.audit(org["owner_id"], "org_deleted", org["name"])

    async def engine_taken(self, chat_id: int, org_id) -> bool:
        """An engine channel belongs to exactly one organisation."""
        return bool(await self.db.engines.count_documents({"chat_id": chat_id, "org_id": {"$ne": org_id}}))

    # ---- the user's own account (userbot) used to talk to converter bots ----
    async def session_of(self, user_id: int):
        doc = await self.db.sessions.find_one({"_id": user_id})
        return doc["session_string"] if doc else None

    async def save_session(self, user_id: int, value: str) -> None:
        await self.db.sessions.replace_one({"_id": user_id}, {"_id": user_id, "session_string": value}, upsert=True)

    async def drop_session(self, user_id: int) -> None:
        await self.db.sessions.delete_one({"_id": user_id})

    # ---- converter jobs ----
    async def add_job(self, org, chat_id, ids, send_ids, origin, keys, backfill_id=None) -> bool:
        try:
            await self.db.conv_jobs.insert_one({
                "owner_id": org["owner_id"], "org_id": org["_id"], "source_chat_id": chat_id,
                "msg_ids": ids, "send_ids": send_ids, "first_id": ids[0], "origin": origin,
                "backfill_id": backfill_id, "priority": 0 if origin == "new" else 1, "status": "pending",
                "attempts": 0, "retry_at": now_utc(), "keys": keys, "error": None, "reply_ids": [],
                "created_at": now_utc()})
            self.job_wake.set()  # the converter loop starts this job now instead of at its next check
            return True
        except DuplicateKeyError:
            return False

    async def job_exists(self, org_id, chat_id: int, first_id: int) -> bool:
        return bool(await self.db.conv_jobs.count_documents(
            {"org_id": org_id, "source_chat_id": chat_id, "first_id": first_id}))

    async def reset_sending(self) -> None:
        await self.db.conv_jobs.update_many({"status": "sending"}, {"$set": {"status": "pending"}})

    async def waiting_lanes(self) -> set:
        """{(owner_id, converter key)} that have jobs ready to run."""
        ids = await self.db.conv_jobs.distinct("org_id", {"status": "pending", "retry_at": {"$lte": now_utc()}})
        if not ids:
            return set()
        rows = await self.db.organisations.find({"_id": {"$in": ids}, "enabled": True}).to_list()
        return {(o["owner_id"], o["options"]["conv_key"]) for o in rows if (o.get("options") or {}).get("conv_key")}

    async def claim_job(self, owner_id: int, key: str, served: dict):
        """Next job of this converter chat. Organisations take turns; live posts go before old ones."""
        orgs = await self.db.organisations.find(
            {"owner_id": owner_id, "enabled": True, "options.conv_key": key}).to_list()
        now = now_utc()
        waiting = await self.db.conv_jobs.distinct(
            "org_id", {"org_id": {"$in": [o["_id"] for o in orgs]}, "status": "pending", "retry_at": {"$lte": now}})
        if not waiting:
            return None
        org_id = min(waiting, key=lambda i: served.get(i, 0.0))
        served[org_id] = time.monotonic()
        return await self.db.conv_jobs.find_one_and_update(
            {"org_id": org_id, "status": "pending", "retry_at": {"$lte": now}},
            {"$set": {"status": "sending", "claimed_at": now}},
            sort=[("priority", 1), ("created_at", 1), ("first_id", 1)], return_document=ReturnDocument.AFTER)

    async def finish_job(self, job_id, status: str, error=None, reply_ids=None) -> None:
        await self.db.conv_jobs.update_one(
            {"_id": job_id}, {"$set": {"status": status, "error": error, "reply_ids": reply_ids or []}})

    async def retry_job(self, job_id, attempts: int, seconds: float, error=None) -> None:
        await self.db.conv_jobs.update_one({"_id": job_id}, {"$set": {
            "status": "pending", "attempts": attempts, "error": error,
            "retry_at": now_utc() + timedelta(seconds=seconds)}})

    async def job_counts(self, **match) -> dict:
        return {s: await self.db.conv_jobs.count_documents({**match, "status": s}) for s in JOB_STATES}

    async def retry_failed(self, org_id) -> int:
        rows = await self.db.conv_jobs.find({"org_id": org_id, "status": "failed"}).to_list()
        for j in rows:  # their duplicate keys were released, so claim them again
            for key in j.get("keys", []):
                await self.claim_hash(org_id, key)
        res = await self.db.conv_jobs.update_many(
            {"org_id": org_id, "status": "failed"},
            {"$set": {"status": "pending", "attempts": 0, "retry_at": now_utc(), "error": None}})
        return res.modified_count

    # ---- old-post runs ----
    async def create_backfill(self, org, src: dict, start_id: int, end_id, follow: bool = False) -> bool:
        """follow=True: the run never finishes by itself, it also takes the posts that arrive later."""
        if await self.active_backfill(org["_id"], src["chat_id"]):
            return False
        await self.db.backfills.insert_one({
            "owner_id": org["owner_id"], "org_id": org["_id"], "source_chat_id": src["chat_id"],
            "title": src["title"], "start_id": start_id, "end_id": end_id, "follow": bool(follow),
            "cursor": start_id - 1, "size": 20,
            "status": "running", "scanned": 0, "queued": 0, "filtered": 0, "duplicate": 0,
            "empty_streak": 0, "created_at": now_utc()})
        return True

    async def active_backfill(self, org_id, chat_id: int):
        return await self.db.backfills.find_one(
            {"org_id": org_id, "source_chat_id": chat_id, "kind": {"$ne": "engine_backup"},
             "status": {"$in": ["running", "paused"]}})

    async def last_backfill(self, org_id, chat_id: int):
        rows = await self.db.backfills.find(
            {"org_id": org_id, "source_chat_id": chat_id, "kind": {"$ne": "engine_backup"}}) \
            .sort("created_at", -1).limit(1).to_list()
        return rows[0] if rows else None

    async def backfill(self, bf_id):
        return await self.db.backfills.find_one({"_id": bf_id})

    async def running_backfills(self) -> list:
        return await self.db.backfills.find({"status": "running", "kind": {"$ne": "engine_backup"}}).to_list()

    async def set_backfill(self, bf_id, **fields) -> None:
        await self.db.backfills.update_one({"_id": bf_id}, {"$set": fields})

    async def bump_backfill(self, bf_id, inc: dict, **fields) -> None:
        await self.db.backfills.update_one({"_id": bf_id}, {"$inc": inc, "$set": fields})

    async def open_jobs(self, bf_id) -> int:
        return await self.db.conv_jobs.count_documents(
            {"backfill_id": bf_id, "status": {"$in": ["pending", "sending"]}})

    async def direct_backlog(self, bf_id) -> int:
        """Smart (no converter): posts of this old-posts run that still wait for their destination times."""
        return await self.db.queue.count_documents({"backfill_id": bf_id, "status": "pending"})

    async def _drop_direct(self, match: dict) -> None:
        """Smart: delete queued, not yet reserved posts of a cancelled run, so a later run can pick them up again."""
        query = {**match, "status": "pending", "payload.direct": True, "assigned.0": {"$exists": False}}
        for item in await self.db.queue.find(query).to_list():
            await self.release_hashes(item["org_id"], item.get("keys", []))
        await self.db.queue.delete_many(query)

    async def cancel_backfill(self, bf: dict) -> None:
        await self.db.backfills.delete_one({"_id": bf["_id"]})
        await self._drop_pending({"backfill_id": bf["_id"]})
        await self._drop_direct({"backfill_id": bf["_id"]})

    async def _drop_pending(self, match: dict) -> None:
        """Delete (not skip) unsent jobs, so a later run can pick those posts up again."""
        query = {**match, "status": "pending"}
        for j in await self.db.conv_jobs.find(query).to_list():
            await self.release_hashes(j["org_id"], j.get("keys", []))
        await self.db.conv_jobs.delete_many(query)

    async def forget_source(self, org_id, source_id) -> None:
        """Before a source is removed: stop its old-post runs and drop its waiting conversions."""
        src = next((s for s in await self.sources(org_id) if s["_id"] == source_id), None)
        if not src:
            return
        match = {"org_id": org_id, "source_chat_id": src["chat_id"]}
        await self.db.backfills.delete_many({**match, "kind": {"$ne": "engine_backup"}})
        await self._drop_pending(match)
        await self._drop_direct({**match, "backfill_id": {"$exists": True}})
