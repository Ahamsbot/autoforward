"""Small helpers used everywhere: back button, current organisation, numbers, ids, notification mode."""
import re

from bson import ObjectId
from bson.errors import InvalidId

from pipeline.process import options
from utils.ui import btn, nav


def back(to="sf"):
    return nav(to)


async def current(ctx):
    org = await ctx.org()
    return org, options(org.get("options"))


NOTIFY = {"off": ("🔕", "Silent"), "last": ("🔔", "Last post only"), "all": ("🔔", "All posts")}


def notify_label(opts) -> str:
    icon, text = NOTIFY.get(opts.get("dest_notify", "off"), NOTIFY["off"])
    return f"{icon} Notification: {text}"


def notify_btn(opts, action: str):
    return btn(notify_label(opts), action)


async def cycle_notify(ctx, org) -> None:
    """Silent -> notify only the LAST post of a batch -> notify every post. With 'Last post only' Telegram sees ONE
    notification while the batch notice still tells how many posts come."""
    order = ["off", "last", "all"]
    now = (org.get("options") or {}).get("dest_notify", "off")
    await ctx.repo.set_option(org["_id"], "dest_notify", order[(order.index(now) + 1) % 3 if now in order else 1])


def _hop_tail(opts_note: str = ""):
    return [btn("🗂 Old Posts", "ao:old"), btn("🕒 Old Post Schedule", "os")]


def number(value: str) -> int:
    return int(value) if value.lstrip("-").isdigit() else 0


def conv_tag_of(org) -> bool:
    return (org.get("options") or {}).get("conv_tag", True)


def oid(value):
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        return None


# ---------- old posts ----------
def parse_ref(text: str):
    """(chat reference or None, message id) from a link or a plain number."""
    text = text.strip()
    if text.isdecimal():
        return None, int(text)
    m = re.search(r"t\.me/c/(\d+)/(?:\d+/)?(\d+)", text)
    if m:
        return int(f"-100{m[1]}"), int(m[2])
    m = re.search(r"t\.me/([A-Za-z]\w{3,31})/(?:\d+/)?(\d+)", text)
    return (m[1], int(m[2])) if m else (None, 0)
