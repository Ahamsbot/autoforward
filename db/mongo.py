"""MongoDB connection (PyMongo's native asyncio client)."""
import logging
import time

from pymongo import AsyncMongoClient

from db.schema import COLLECTIONS, INDEXES


class _Watched:
    """Wraps one collection: every write bumps owner.org_gen, so cached reads of it are dropped at once."""
    _WRITES = frozenset(("insert_one", "insert_many", "update_one", "update_many", "replace_one", "delete_one",
                         "delete_many", "find_one_and_update", "find_one_and_replace", "find_one_and_delete",
                         "bulk_write", "drop"))

    def __init__(self, col, owner):
        self._col, self._owner = col, owner

    def __getattr__(self, name):
        attr = getattr(self._col, name)
        if name not in self._WRITES:
            return attr

        async def write(*args, **kwargs):
            try:
                return await attr(*args, **kwargs)
            finally:
                self._owner.org_gen += 1

        return write


class Database:
    def __init__(self, uri: str, name: str):
        self.client = AsyncMongoClient(uri, tz_aware=True, maxPoolSize=30, minPoolSize=4, serverSelectionTimeoutMS=10000)
        db = self.client[name]
        self.org_gen = 0  # bumped on every write to organisations (see _Watched)
        for col in COLLECTIONS:
            setattr(self, col, db[col])
        self.organisations = _Watched(self.organisations, self)

    async def connect(self) -> None:
        await self.client.admin.command("ping")
        started = time.monotonic()
        await self.client.admin.command("ping")
        logging.getLogger("db").warning("MongoDB round trip: %.0f ms (good: under 30)",
                                        (time.monotonic() - started) * 1000)
        for name, indexes in INDEXES.items():
            for keys, opts in indexes:
                await getattr(self, name).create_index(keys, **opts)

    async def close(self) -> None:
        await self.client.close()
