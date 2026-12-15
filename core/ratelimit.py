"""core/ratelimit.py  -  CORE FILE (do not edit for feature work).

* SendLimiter  : per-destination pacing + FloodWait penalty that propagates to every
                 parallel rule of the same user / destination.
* TTLCache     : tiny bounded TTL cache for the duplicate-message deduplicator.
* call_with_retry : runs a Telegram call through the limiter with FloodWait backoff.
"""
import asyncio
import hashlib
import time
from collections import OrderedDict
from typing import Callable, Dict, Tuple

from pyrogram.errors import FloodWait


class SendLimiter:
    def __init__(self, min_interval: float = 0.7):
        self.min_interval = min_interval
        self._next: Dict[Tuple[int, int], float] = {}
        self._locks: Dict[Tuple[int, int], asyncio.Lock] = {}
        self._chat_block: Dict[Tuple[int, int], float] = {}
        self._user_block: Dict[int, float] = {}

    def penalize(self, uid: int, chat_id: int, seconds: float) -> None:
        until = time.monotonic() + seconds
        self._user_block[uid] = max(self._user_block.get(uid, 0), until)
        key = (uid, chat_id)
        self._chat_block[key] = max(self._chat_block.get(key, 0), until)

    async def acquire(self, uid: int, chat_id: int) -> None:
        key = (uid, chat_id)
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:  # FIFO -> keeps message order per destination
            now = time.monotonic()
            ready = max(
                self._next.get(key, 0),
                self._chat_block.get(key, 0),
                self._user_block.get(uid, 0),
            )
            if ready > now:
                await asyncio.sleep(ready - now)
            self._next[key] = time.monotonic() + self.min_interval
        if len(self._locks) > 5000:
            self._prune()

    def _prune(self) -> None:
        now = time.monotonic()
        for key in [k for k, v in self._next.items() if v < now - 60]:
            self._next.pop(key, None)
            self._chat_block.pop(key, None)
            lk = self._locks.get(key)
            if lk and not lk.locked():
                self._locks.pop(key, None)


class TTLCache:
    def __init__(self, maxsize: int = 20000):
        self.maxsize = maxsize
        self._d: "OrderedDict[str, float]" = OrderedDict()

    def seen(self, key: str, ttl: int) -> bool:
        """True if key was seen within ttl seconds (and refreshes it); else records it."""
        now = time.monotonic()
        exp = self._d.get(key)
        hit = exp is not None and exp > now
        self._d[key] = now + ttl
        self._d.move_to_end(key)
        while len(self._d) > self.maxsize or (self._d and next(iter(self._d.values())) < now):
            self._d.popitem(last=False)
        return hit


def fingerprint(*parts) -> str:
    h = hashlib.sha256()
    for p in parts:
        h.update(str(p).encode("utf-8", "ignore"))
        h.update(b"\x00")
    return h.hexdigest()


async def call_with_retry(limiter: SendLimiter, uid: int, chat_id: int, func: Callable, *a, retries: int = 6, **kw):
    last = None
    for attempt in range(retries):
        await limiter.acquire(uid, chat_id)
        try:
            return await func(*a, **kw)
        except FloodWait as e:
            secs = int(getattr(e, "value", None) or getattr(e, "x", 0) or 5)
            limiter.penalize(uid, chat_id, secs + 1)
            last = e
        except (asyncio.TimeoutError, ConnectionError, OSError) as e:
            last = e
            await asyncio.sleep(min(2 ** attempt, 20))
    raise RuntimeError(f"retries exhausted: {last!r}")
