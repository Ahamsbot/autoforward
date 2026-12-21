"""Global send pacing: random gap between sends plus a hard per-minute cap."""
import asyncio
import random
import time
from collections import deque


class RateLimiter:
    def __init__(self, min_gap: float, max_gap: float, per_minute: int = 15):
        self.min_gap, self.max_gap, self.per_minute = min_gap, max(min_gap, max_gap), per_minute
        self._sent = deque()
        self._next = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            while True:
                now = time.monotonic()
                while self._sent and now - self._sent[0] >= 60:
                    self._sent.popleft()
                delay = self._next - now
                if len(self._sent) >= self.per_minute:
                    delay = max(delay, 60 - (now - self._sent[0]))
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
            self._sent.append(now)
            self._next = now + random.uniform(self.min_gap, self.max_gap)
