"""core/database.py  -  CORE FILE (do not edit for feature work).

Async MongoDB (Motor) helpers.

Collections
-----------
users    : _id=user_id, session, plan, plan_expiry, current_rule, forwarding, daily{d,n}, ...
rules    : _id=rule_id, user_id, name, active, sources[], destinations[], filters/transform fields
msg_map  : user_id, src_chat, src_msg, rule, dests[[chat,msg]], created (TTL 30 days)  -> /msg_sync
promos   : _id=CODE, tier, days, max, used[]
"""
import asyncio
import logging
from typing import Any, Coroutine

from motor.motor_asyncio import AsyncIOMotorClient

from . import config

log = logging.getLogger("db")

_client = None
db = None
_tasks: set = set()


def init():
    global _client, db
    _client = AsyncIOMotorClient(
        config.MONGO_URI, maxPoolSize=10, serverSelectionTimeoutMS=20000
    )
    db = _client[config.DB_NAME]
    return db


def col(name: str):
    return db[name]


async def ensure_indexes() -> None:
    await db.rules.create_index("user_id")
    await db.msg_map.create_index(
        [("user_id", 1), ("src_chat", 1), ("src_msg", 1), ("rule", 1)]
    )
    await db.msg_map.create_index([("user_id", 1), ("src_msg", 1)])
    await db.msg_map.create_index("created", expireAfterSeconds=30 * 86400)


async def _guard(coro: Coroutine) -> None:
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("background DB task failed")


def bg(coro: Coroutine) -> asyncio.Task:
    """Fire-and-forget write (write-through cache pattern)."""
    task = asyncio.get_event_loop().create_task(_guard(coro))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return task


def save_doc(collection: str, doc: dict) -> None:
    bg(col(collection).replace_one({"_id": doc["_id"]}, doc, upsert=True))


def delete_doc(collection: str, _id: Any) -> None:
    bg(col(collection).delete_one({"_id": _id}))


async def flush() -> None:
    """Wait for pending background writes (graceful shutdown)."""
    if _tasks:
        await asyncio.gather(*list(_tasks), return_exceptions=True)


def close() -> None:
    if _client:
        _client.close()
