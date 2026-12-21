"""Keyboard builders and safe send/edit."""
import asyncio

import re

from pyrogram import enums
from pyrogram.errors import FloodWait, MessageIdInvalid, MessageNotModified
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from utils import cleanup
from utils.fonts import sc

# Telegram has only 3 button colours: PRIMARY (blue), SUCCESS (green), DANGER (red). No style = grey.
_NEUTRAL = re.compile(r"\b(back|home|cancel|close|skip|no)\b", re.I)
_RED = re.compile(r"\b(logout|delete|remove|stop|disable|clear|reset|wipe|revoke|disconnect)\b", re.I)
_GREEN = re.compile(r"\b(login|save|confirm|yes|start|add|new|done|enable|resume|unlock|retry|connect)\b", re.I)


def auto_color(text: str):
    """Pick a colour name from the label: red = stop/delete, green = go/save, blue = normal, None = grey."""
    if text.startswith("\u274c"):
        return "DANGER"
    if text.startswith("\u2705"):
        return "SUCCESS"
    if _NEUTRAL.search(text):
        return None
    if _RED.search(text):
        return "DANGER"
    if _GREEN.search(text):
        return "SUCCESS"
    return "PRIMARY"


def btn(text: str, data: str, color: str = "auto", plain: bool = False) -> InlineKeyboardButton:
    """Inline button. color: 'auto' (from label), PRIMARY / SUCCESS / DANGER, or None for grey.
    The label gets the small-caps style; plain=True keeps it exactly as given (channel names)."""
    if color == "auto":
        color = auto_color(text)
    label = text if plain else sc(text)
    if color:
        try:  # colours need kurigram; other libraries get a plain button
            return InlineKeyboardButton(label, callback_data=data, style=getattr(enums.ButtonStyle, color))
        except (AttributeError, TypeError):
            pass
    return InlineKeyboardButton(label, callback_data=data)


def kb(*rows) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([list(r) for r in rows])


def nav(back: str = "home") -> list:
    return [btn("⬅️ Back", back), btn("🏠 Home", "home")]


async def _retry(call):
    try:
        return await call()
    except FloodWait as e:
        await asyncio.sleep(e.value + 1)
        return await call()
    except (MessageNotModified, MessageIdInvalid):  # unchanged, or already erased by auto cleanup
        return None


async def edit(message, text: str, markup=None):
    text = sc(text)
    out = await _retry(lambda: message.edit_text(text, reply_markup=markup))
    if isinstance(markup, InlineKeyboardMarkup):
        await cleanup.track(message)  # in use: restart the timer (also adopts older panels)
    else:
        await cleanup.touch(message)
    return out


async def send(client, chat_id: int, text: str, markup=None, track=None):
    """track=None: remember only private messages with inline buttons; True/False forces it."""
    text = sc(text)
    out = await _retry(lambda: client.send_message(chat_id, text, reply_markup=markup))
    if out is not None and (track or (track is None and chat_id > 0 and isinstance(markup, InlineKeyboardMarkup))):
        await cleanup.track(out)
    return out
