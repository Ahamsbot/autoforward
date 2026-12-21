"""Queries for destinations, schedules, batches and delivery state.

queue docs gain: assigned [dest_id] (reserved or handled), delivered [dest_id], failed_for [dest_id].
"""
from datetime import timedelta

from utils.timefmt import next_occurrence, now_utc, today_key

SAME, BATCH = "same", "batch"


def mode_of(org) -> str:
    return (org.get("options") or {}).get("dest_mode", SAME)


def dest_live(org) -> bool:
    """Is the part that sends to the destinations switched on?
    Smart: the one switch. Advance: the Converter -> Destination switch (the other part has its own)."""
    if org.get("kind") == "advance":
        return bool(org.get("dest_on"))
    return bool(org.get("enabled"))


class DispatchRepo:
    # ---- destinations (priority 0 = top) ----
    async def destinations(self, org_id) -> list:
        return await self.db.destinations.find({"org_id": org_id}).sort("priority", 1).to_list()

    async def destination(self, dest_id):
        return await self.db.destinations.find_one({"_id": dest_id})

    async def is_destination(self, chat_id: int) -> bool:
        return bool(await self.db.destinations.count_documents({"chat_id": chat_id}))

    async def add_destination(self, org, chat_id: int, title: str, engine_chat_id=None) -> bool:
        """engine_chat_id: the engine this destination is served from (it gets only that engine's posts)."""
        have = await self.destinations(org["_id"])
        if any(d["chat_id"] == chat_id for d in have):
            return False
        priority = have[-1]["priority"] + 1 if have else 0
        if engine_chat_id is None and org.get("kind") != "smart":  # Smart has no engine channel
            default = await self.engine(org["_id"])
            engine_chat_id = default["chat_id"] if default else None
        await self.db.destinations.insert_one({
            "owner_id": org["owner_id"], "org_id": org["_id"], "chat_id": chat_id, "title": title,
            "engine_chat_id": engine_chat_id, "priority": priority, "order": priority, "enabled": True})
        return True

    async def dest_engine_chat(self, dest: dict):
        """Chat id of the engine that feeds this destination (old destinations use the default engine)."""
        engine = await self.engine_of(dest["org_id"], dest.get("engine_chat_id"))
        return engine["chat_id"] if engine else None

    async def destinations_of_engine(self, org_id, engine_chat_id: int) -> list:
        out = []
        for d in await self.destinations(org_id):
            if await self.dest_engine_chat(d) == engine_chat_id:
                out.append(d)
        return out

    async def move_destination(self, org_id, dest_id, step: int) -> None:
        rows = await self.destinations(org_id)
        i = next((n for n, d in enumerate(rows) if d["_id"] == dest_id), None)
        if i is None or not 0 <= i + step < len(rows):
            return
        rows[i], rows[i + step] = rows[i + step], rows[i]
        for n, d in enumerate(rows):
            await self.db.destinations.update_one({"_id": d["_id"]}, {"$set": {"priority": n, "order": n}})

    async def remove_destination(self, org_id, dest_id) -> None:
        await self.cancel_batches({"org_id": org_id, "destination_id": dest_id})
        await self.db.schedules.delete_many({"org_id": org_id, "destination_id": dest_id})
        await self.db.destinations.delete_one({"_id": dest_id, "org_id": org_id})
        for item in await self.db.queue.find({"org_id": org_id, "status": "pending"}).to_list():
            await self.settle(item["_id"])

    # ---- schedules: one document per destination time ----
    async def times_of(self, dest_id) -> list:
        return await self.db.schedules.find({"destination_id": dest_id}).sort("minute", 1).to_list()

    async def all_times(self) -> list:
        return await self.db.schedules.find({"job": "dispatch"}).to_list()

    async def add_time(self, dest, minute: int, count: int) -> None:
        await self.db.schedules.insert_one({
            "owner_id": dest["owner_id"], "org_id": dest["org_id"], "destination_id": dest["_id"],
            "job": "dispatch", "times": [minute], "minute": minute, "count": count, "enabled": True,
            "next_run_at": next_occurrence([minute], now_utc()), "last_run_at": None})

    async def remove_time(self, dest_id, schedule_id) -> None:
        await self.db.schedules.delete_one({"_id": schedule_id, "destination_id": dest_id})

    async def next_slot(self, owner_id: int, orgs: list = None):
        """Nearest upcoming slot of a switched-on pipeline: (schedule, destination) or None."""
        live = {o["_id"] for o in (orgs if orgs is not None else await self.orgs(owner_id)) if dest_live(o)}
        rows = await self.db.schedules.find(
            {"owner_id": owner_id, "job": "dispatch", "enabled": True}).sort("next_run_at", 1).to_list()
        for s in rows:
            if s["org_id"] in live:
                dest = await self.destination(s["destination_id"])
                if dest:
                    return s, dest
        return None

    # ---- batches ----
    async def _reserved_above(self, org_id, dest, ignore_engine: bool = False) -> int:
        """Mode B: posts kept aside for the next slot of every higher-priority destination (same engine only;
        Smart has no engine, so all its destinations count)."""
        total = 0
        mine = None if ignore_engine else await self.dest_engine_chat(dest)
        for other in await self.destinations(org_id):
            if other["priority"] >= dest["priority"]:
                break
            if not ignore_engine and await self.dest_engine_chat(other) != mine:
                continue
            upcoming = await self.db.schedules.find(
                {"destination_id": other["_id"], "enabled": True}).sort("next_run_at", 1).limit(1).to_list()
            waiting = await self.db.batches.count_documents(
                {"destination_id": other["_id"], "status": {"$in": ["pending", "running"]}})
            if upcoming and not waiting:
                total += upcoming[0]["count"]
        return total

    async def open_batch(self, dest_id) -> bool:
        return bool(await self.db.batches.count_documents(
            {"destination_id": dest_id, "status": {"$in": ["pending", "running"]}}))

    async def plan_batch(self, org, dest, count: int, slot_at=None, live: bool = False) -> int:
        """Reserve posts for one slot and store them, so a restart keeps the same batch.
        live=True: instant batch of a destination without times (no batch notice, no batch message)."""
        direct = org.get("kind") == "smart"  # Smart: no engine channel, every destination gets every post
        query = {"org_id": org["_id"], "status": "pending"}
        engine_chat = None if direct else await self.dest_engine_chat(dest)
        if engine_chat:  # a destination only gets the posts of ITS engine channel
            query["payload.engine_chat_id"] = engine_chat
        skip = 0
        if mode_of(org) == BATCH:
            query["assigned.0"] = {"$exists": False}
            skip = await self._reserved_above(org["_id"], dest, ignore_engine=direct)
        else:
            query["assigned"] = {"$ne": dest["_id"]}
        # live posts (priority 0) go before posts of an old-posts run (priority 1)
        rows = await self.db.queue.find(query).sort([("priority", 1), ("scheduled_at", 1), ("source_msg_id", 1)]) \
            .skip(skip).limit(count).to_list()
        if not rows:
            return 0
        ids = [r["_id"] for r in rows]
        await self.db.batches.insert_one({  # batch first: a crash here is repaired by resume_batches
            "owner_id": org["owner_id"], "org_id": org["_id"], "destination_id": dest["_id"],
            "queue_ids": ids, "done_ids": [], "sent": 0, "status": "pending", "attempts": 0,
            "total": len(ids), "slot_at": slot_at, "pre_sent": False, "live": bool(live),
            "retry_at": now_utc(), "created_at": now_utc()})
        await self.db.queue.update_many({"_id": {"$in": ids}}, {"$addToSet": {"assigned": dest["_id"]}})
        return len(ids)

    async def resume_batches(self) -> None:
        await self.db.batches.update_many({"status": "running"}, {"$set": {"status": "pending"}})
        for b in await self.db.batches.find({"status": "pending"}).to_list():
            await self.db.queue.update_many({"_id": {"$in": b["queue_ids"]}},
                                            {"$addToSet": {"assigned": b["destination_id"]}})

    async def claim_batch(self, busy=()):
        """Oldest ready batch of an organisation that is not already sending (each org runs on its own)."""
        rows = await self.db.batches.find({"status": "pending", "retry_at": {"$lte": now_utc()}}) \
            .sort("created_at", 1).to_list()
        for b in rows:
            if b["org_id"] in busy:
                continue
            org = await self.org(b["org_id"])
            if not org:  # organisation was deleted
                await self.db.batches.update_one({"_id": b["_id"]}, {"$set": {"status": "cancelled"}})
            elif dest_live(org):  # OFF pipelines keep their batches waiting
                claimed = await self.db.batches.find_one_and_update(  # it may have been cancelled just now
                    {"_id": b["_id"], "status": "pending"}, {"$set": {"status": "running"}})
                if claimed:
                    return {**claimed, "status": "running"}
        return None

    async def batch(self, batch_id):
        return await self.db.batches.find_one({"_id": batch_id})

    async def queue_item(self, item_id):
        return await self.db.queue.find_one({"_id": item_id})

    async def mark_delivered(self, batch, item) -> None:
        await self.db.queue.update_one({"_id": item["_id"]},
                                       {"$addToSet": {"delivered": batch["destination_id"]}})
        await self.db.batches.update_one(
            {"_id": batch["_id"]},
            {"$addToSet": {"done_ids": item["_id"]}, "$inc": {"sent": 1}, "$set": {"attempts": 0}})
        await self.db.stats.update_one(
            {"owner_id": batch["owner_id"], "org_id": batch["org_id"], "day": today_key()},
            {"$inc": {"forwarded": 1}}, upsert=True)
        await self.settle(item["_id"])

    async def skip_in_batch(self, batch, item_id) -> None:
        await self.db.batches.update_one({"_id": batch["_id"]}, {"$addToSet": {"done_ids": item_id}})
        await self.settle(item_id)

    async def give_up(self, batch, item_id) -> None:
        """Skip one post for this destination."""
        await self.db.queue.update_one({"_id": item_id},
                                       {"$addToSet": {"failed_for": batch["destination_id"]}})
        await self.db.batches.update_one({"_id": batch["_id"]}, {"$addToSet": {"done_ids": item_id}})
        await self.settle(item_id)

    async def settle(self, item_id) -> None:
        """Close a queue item once nothing more will be sent from it."""
        item = await self.queue_item(item_id)
        if not item or item["status"] != "pending":
            return
        sent, failed = set(item.get("delivered", [])), set(item.get("failed_for", []))
        org = await self.org(item["org_id"])
        if not org:
            return
        if mode_of(org) == BATCH:
            finished = bool(sent or failed)
        elif org.get("kind") == "smart":  # no engine: every destination of the organisation
            wanted = {d["_id"] for d in await self.destinations(item["org_id"])}
            finished = bool(wanted) and wanted <= (sent | failed)
        else:
            wanted = {d["_id"] for d in await self.destinations_of_engine(
                item["org_id"], item["payload"]["engine_chat_id"])}
            finished = bool(wanted) and wanted <= (sent | failed)
        if finished:
            await self.db.queue.update_one({"_id": item_id}, {"$set": {"status": "done" if sent else "failed"}})

    async def retry_batch(self, batch, attempts: int, seconds: int) -> None:
        await self.db.batches.update_one({"_id": batch["_id"], "status": "running"}, {"$set": {
            "status": "pending", "attempts": attempts, "retry_at": now_utc() + timedelta(seconds=seconds)}})

    async def finish_batch(self, batch_id) -> None:
        await self.db.batches.update_one({"_id": batch_id, "status": "running"}, {"$set": {"status": "done"}})

    async def cancel_batches(self, query: dict) -> None:
        """Stop unfinished batches and return their unsent posts to the queue."""
        rows = await self.db.batches.find({**query, "status": {"$in": ["pending", "running"]}}).to_list()
        for b in rows:
            await self.db.batches.update_one({"_id": b["_id"]}, {"$set": {"status": "cancelled"}})
            left = [i for i in b["queue_ids"] if i not in b["done_ids"]]
            await self.db.queue.update_many({"_id": {"$in": left}},
                                            {"$pull": {"assigned": b["destination_id"]}})

    async def set_mode(self, org_id, mode: str) -> None:
        await self.cancel_batches({"org_id": org_id})
        await self.set_option(org_id, "dest_mode", mode)
        if mode == BATCH:  # already posted somewhere: never repeat it in another destination
            await self.db.queue.update_many(
                {"org_id": org_id, "status": "pending", "delivered.0": {"$exists": True}},
                {"$set": {"status": "done"}})

    async def start_from(self, org, engine_chat_id: int, start_id: int, units: list) -> None:
        """Queue becomes exactly the engine posts from start_id on. units: [(msg_ids, kinds)] in order."""
        org_id = org["_id"]
        for d in await self.destinations_of_engine(org_id, engine_chat_id):  # other engines keep sending
            await self.cancel_batches({"org_id": org_id, "destination_id": d["_id"]})
        have = {}
        for item in await self.db.queue.find({"org_id": org_id}).to_list():
            payload = item["payload"]
            if payload["engine_chat_id"] != engine_chat_id:
                continue
            first = min(payload["engine_msg_ids"])
            have[first] = item["_id"]
            if first < start_id and item["status"] == "pending":
                await self.db.queue.update_one({"_id": item["_id"]}, {"$set": {"status": "skipped"}})
        base = now_utc() - timedelta(milliseconds=len(units) + 1)  # keeps order; new live posts come after
        for n, (ids, kinds) in enumerate(units):
            fresh = {"status": "pending", "scheduled_at": base + timedelta(milliseconds=n),
                     "assigned": [], "delivered": [], "failed_for": []}
            if ids[0] in have:
                await self.db.queue.update_one({"_id": have[ids[0]]}, {"$set": fresh})
            else:
                await self.db.queue.insert_one({
                    "owner_id": org["owner_id"], "org_id": org_id, "source_chat_id": engine_chat_id,
                    "source_msg_id": ids[0], "destination_id": None, "priority": 0, "attempts": 0,
                    "claimed_at": None, **fresh,
                    "payload": {"engine_chat_id": engine_chat_id, "engine_msg_ids": ids,
                                "source_msg_ids": ids, "kinds": kinds}})

    async def today_count(self, owner_id: int) -> int:
        rows = await self.db.stats.find({"owner_id": owner_id, "day": today_key()}).to_list()
        planned = await self.db.batches.find(
            {"owner_id": owner_id, "status": {"$in": ["pending", "running"]}}).to_list()
        return sum(r.get("forwarded", 0) for r in rows) + sum(
            len(b["queue_ids"]) - len(b["done_ids"]) for b in planned)
