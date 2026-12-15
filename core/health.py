"""core/health.py  -  CORE FILE (do not edit for feature work).

Tiny aiohttp server (GET /) for Render / Koyeb health checks + uptime monitors,
plus an optional self-ping task that keeps free web services awake.
"""
import asyncio
import logging
import time

from aiohttp import ClientSession, ClientTimeout, web

log = logging.getLogger("health")
_started = time.time()


async def start_health(port: int):
    async def root(_request):
        return web.json_response({"status": "ok", "service": "amfbot", "uptime": int(time.time() - _started)})

    app = web.Application()
    app.router.add_get("/", root)
    app.router.add_get("/health", root)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    log.info("Health server listening on :%s", port)
    return runner


async def self_ping(url: str, interval: int = 600) -> None:
    async with ClientSession(timeout=ClientTimeout(total=20)) as s:
        while True:
            await asyncio.sleep(interval)
            try:
                async with s.get(url) as r:
                    await r.read()
            except Exception as e:  # network blips are fine
                log.warning("self-ping failed: %s", e)
