"""'Batch complete' message (Gemini, with fallbacks) followed by one sticker / GIF / emoji."""
import asyncio
import copy
import logging
import random

import aiohttp

from utils.timefmt import fmt_dt, now_utc

log = logging.getLogger("closer")
URL = "https://generativelanguage.googleapis.com/v1beta/models/{}:generateContent"
DEFAULTS = {"on": False, "prompt": "Friendly, short, in Hinglish.", "model": "gemini-flash-latest",
            "keys": [], "items": [], "next": 0, "last": -1, "pre": True}
FALLBACKS = (
    "✅ {n} posts done for now. Hope you liked them!",
    "That's {n} posts. Enjoy, and see you in the next batch 👋",
    "Aaj ke is batch mein {n} posts. Pasand aaye honge 😊",
    "Batch complete: {n} posts. Stay tuned!",
)


def scope(org):
    """Every organisation (Smart and Advance) has its own message. No organisation = the old global one."""
    if not org:
        return 0, None
    return org["owner_id"], org["_id"]


async def load(repo, org=None) -> dict:
    # deepcopy: the default lists must never be shared between organisations
    return {**copy.deepcopy(DEFAULTS), **(await repo.get_setting(*scope(org), "closer") or {})}


async def save(repo, data: dict, org=None) -> None:
    await repo.set_setting(*scope(org), "closer", data)


async def ask_gemini(key: str, model: str, prompt: str, count: int) -> str:
    body = {"contents": [{"role": "user", "parts": [{"text": (
        f"Write one short 'batch complete' message for a Telegram channel. {count} posts were just shared. "
        f"Tone and language: {prompt}\nMax 2 lines. Reply with the message only. "
        f"Variation seed: {random.randint(1, 10**6)}")}]}]}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=25)) as http:
        async with http.post(URL.format(model), json=body, headers={"x-goog-api-key": key}) as r:
            if r.status != 200:
                raise RuntimeError(f"Gemini HTTP {r.status}")
            data = await r.json()
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()


async def make_text(data: dict, env_keys: tuple, count: int) -> tuple:
    """Return (text, used_gemini). Tries every key before falling back."""
    keys = list(dict.fromkeys([*data["keys"], *env_keys]))
    random.shuffle(keys)
    for key in keys:
        try:
            text = await ask_gemini(key, data["model"], data["prompt"], count)
            if 0 < len(text) <= 500:
                return text, True
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError, KeyError, IndexError, ValueError) as e:
            log.warning("Gemini failed: %s", type(e).__name__ if not isinstance(e, RuntimeError) else e)
    return random.choice(FALLBACKS).format(n=count), False


def take_item(data: dict):
    """One random sticker/GIF/emoji per batch (never the same one twice in a row when there are 2+)."""
    items = data["items"]
    if not items:
        return None
    pool = [i for i in range(len(items)) if i != data.get("last", -1)] or [0]
    i = random.choice(pool)
    data["last"] = i
    return items[i]


def pre_text(count: int, slot_at=None) -> str:
    """Notice that goes out (with notification) just before a batch of posts."""
    return (f"🎬 New Video Uploading..\n🎥 Total video : {count}\n"
            f"🔰 Uploading Date & Time : {fmt_dt(slot_at or now_utc())}")


async def send_item(client, chat_id: int, item: dict, bot, silent: bool = False) -> None:
    quiet = {"disable_notification": True} if silent else {}
    if item["type"] in ("sticker", "gif"):  # a bot's file_id is useless to the account: re-upload
        data = await bot.download_media(item["value"], in_memory=True)
        head = data.getvalue()[:4]
        if item["type"] == "gif":
            data.name = "a.mp4"
            await client.send_animation(chat_id, data, **quiet)
        else:
            data.name = "s.tgs" if head[:2] == b"\x1f\x8b" else "s.webm" if head == b"\x1aE\xdf\xa3" else "s.webp"
            await client.send_sticker(chat_id, data, **quiet)
    else:
        await client.send_message(chat_id, item["value"], **quiet)
