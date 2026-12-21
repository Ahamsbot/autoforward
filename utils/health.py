"""Tiny HTTP endpoint for hosts (e.g. Render) that require an open port."""
from aiohttp import web


async def start_health(port: int):
    app = web.Application()

    async def ok(_):
        return web.Response(text="OK")

    app.router.add_get("/", ok)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", port).start()
    return runner
