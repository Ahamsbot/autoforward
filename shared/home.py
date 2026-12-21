"""Home of one organisation: sends to the Smart or the Advance home screen."""
import asyncio

from advance.organisations import advance_home
from shared.common import current
from smart.smart_forwarding import smart_home


async def home(ctx, note=""):
    """Home of one organisation: Smart (smart/smart_forwarding.py) or Advance (advance/organisations.py)."""
    _, (org, opts) = await asyncio.gather(ctx.repo.clear_state(ctx.uid), current(ctx))
    if org["kind"] == "advance":
        return await advance_home(ctx, org, opts, note)
    await smart_home(ctx, org, opts, note)
