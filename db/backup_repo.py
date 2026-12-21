"""Queries used by backup and restore."""
from utils.timefmt import next_occurrence, now_utc

CHUNK = 500


class BackupRepo:
    paused = False  # restore in progress: background workers stand still

    async def dump(self, name: str) -> list:
        return await getattr(self.db, name).find({}).to_list()

    async def closer_keys(self) -> dict:
        """Gemini keys now stored here: {(owner_id, org_id): keys}. Kept across a restore."""
        out = {}
        for d in await self.db.settings.find({"key": "closer"}).to_list():
            if (d.get("value") or {}).get("keys"):
                out[(d["owner_id"], d.get("org_id"))] = d["value"]["keys"]
        return out

    async def replace_all(self, data: dict, collections, keep_keys: dict) -> None:
        """Empty each collection and insert the given rows. Local-only settings (the backup channel) stay."""
        for name in collections:
            col = getattr(self.db, name)
            await col.delete_many({"key": {"$nin": ["backup"]}} if name == "settings" else {})
            rows = data.get(name, [])
            for i in range(0, len(rows), CHUNK):
                await col.insert_many(rows[i:i + CHUNK], ordered=True)
        for (owner, org), keys in keep_keys.items():  # secrets are never in the file: put the local ones back
            if org is None or await self.org(org):
                await self.db.settings.update_one({"owner_id": owner, "org_id": org, "key": "closer"},
                                                  {"$set": {"value.keys": keys}}, upsert=True)

    async def after_restore(self) -> dict:
        """Make restored runtime state safe to start: no slot bursts, nothing stuck in 'running'."""
        now = now_utc()
        for s in await self.db.schedules.find({}).to_list():
            await self.db.schedules.update_one(
                {"_id": s["_id"]}, {"$set": {"next_run_at": next_occurrence(s["times"], now)}})
        await self.db.batches.update_many({"status": "running"}, {"$set": {"status": "pending"}})
        await self.db.conv_jobs.update_many({"status": "sending"}, {"$set": {"status": "pending"}})
        await self.db.queue.update_many({"status": "claimed"}, {"$set": {"status": "pending"}})
        await self.db.backup_queue.update_many({"status": "sending"}, {"$set": {"status": "pending"}})
        await self.db.states.delete_many({})
        paused = []
        for o in await self.db.organisations.find(
                {"kind": "advance", "$or": [{"enabled": True}, {"dest_on": True}]}).to_list():
            if not await self.session_of(o["owner_id"]):  # cannot run without the user's account
                await self.db.organisations.update_one({"_id": o["_id"]}, {"$set": {"enabled": False, "dest_on": False}})
                paused.append(o)
        return {"paused": paused}

    async def missing_secrets(self, env_gemini: bool) -> dict:
        """What must be typed in again, found by looking at what is configured but has no secret."""
        no_session = {}
        for o in await self.db.organisations.find({"kind": "advance", "options.conv_key": {"$exists": True}}).to_list():
            if not await self.session_of(o["owner_id"]):
                no_session.setdefault(o["owner_id"], []).append(o["name"])
        no_gemini = []
        for d in await self.db.settings.find({"key": "closer"}).to_list():
            v = d.get("value") or {}
            if v.get("on") and not v.get("keys") and not env_gemini:
                org = await self.org(d["org_id"]) if d.get("org_id") else None
                no_gemini.append(org["name"] if org else "Smart (global)")
        return {"sessions": no_session, "gemini": no_gemini}
