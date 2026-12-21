"""Batch Message: the 'batch complete' message, Gemini keys, sticker / GIF / emoji list."""
import html
import re

from dispatch import closer
from utils.status import mark
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav


WAIT = 300


ASK = {"prompt": "Send your tone/language instruction (max 500 characters).",
       "key": "Send a Gemini API key. I will delete your message after reading it.",
       "model": "Send the model name, for example <code>gemini-flash-latest</code>.",
       "item": "Send one sticker, GIF or emoji."}


def env_keys(ctx) -> tuple:
    """Server-wide keys: admins only."""
    return ctx.cfg.gemini_keys if ctx.is_admin else ()


async def scope(ctx):
    """The message of the organisation this menu works on (Smart or Advance)."""
    return await ctx.org()


def back(ctx) -> list:
    return nav("sf:c2d" if ctx.org_seq else "sf")  # Advance: the Converter -> Destination part


async def home(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    d = await closer.load(ctx.repo, await scope(ctx))
    keys = len(set(d["keys"]) | set(env_keys(ctx)))
    body = (f"{note}\nStatus: {mark(d['on'])} {'ON' if d['on'] else 'OFF'}\n"
            f"📝 {html.escape(d['prompt'])}\n🤖 {html.escape(d['model'])}\n"
            f"🔑 Keys: {keys}\n🎭 Sticker/GIF/emoji: {len(d['items'])}\n"
            f"📣 Pre-post notice + silent pin: {mark(d['pre'])} {'ON' if d['pre'] else 'OFF'}")
    await ctx.show("Batch Message", body, kb(
        [btn(f"{mark(d['on'])} Batch Message", "cl:toggle")],
        [btn("📝 Prompt", "cl:ask:prompt"), btn("🤖 Model", "cl:ask:model")],
        [btn("➕ Key", "cl:ask:key"), btn("🗑 Keys", "cl:clear:keys")],
        [btn("➕ Sticker/GIF/Emoji", "cl:ask:item"), btn("🗑 List", "cl:clear:items")],
        [btn(f"{mark(d['pre'])} 📣 Pre-post Notice", "cl:pre")],
        [btn("🧪 Preview", "cl:test")], back(ctx)))


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    org = await scope(ctx)
    data = await closer.load(ctx.repo, org)
    if action == "toggle":
        data["on"] = not data["on"]
        await closer.save(ctx.repo, data, org)
    elif action == "pre":
        data["pre"] = not data["pre"]
        await closer.save(ctx.repo, data, org)
    elif action == "clear" and arg in ("keys", "items"):
        data[arg] = []
        await closer.save(ctx.repo, data, org)
    elif action == "ask" and arg in ASK:
        await ctx.set_state(WAIT, kind="closer", field=arg)
        return await ctx.show("Input Needed", ASK[arg], kb([btn("❌ Cancel", "cl")], back(ctx)))
    elif action == "test":
        await ctx.query.answer("Generating…")
        text, ai = await closer.make_text(data, env_keys(ctx), 20)
        return await home(ctx, f"{'🤖 Gemini' if ai else '📋 Fallback'}: {html.escape(text)}")
    await home(ctx)


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "closer"})
    if not state or state["expires_at"] <= now_utc():
        return await ctx.repo.clear_state(ctx.uid)
    field, m = state["field"], ctx.message
    text = str(m.text or "").strip()
    org = await scope(ctx)
    data = await closer.load(ctx.repo, org)
    error = None
    if field == "item":
        if getattr(m, "sticker", None):
            data["items"].append({"type": "sticker", "value": m.sticker.file_id})
        elif getattr(m, "animation", None):
            data["items"].append({"type": "gif", "value": m.animation.file_id})
        elif 0 < len(text) <= 16:
            data["items"].append({"type": "emoji", "value": text})
        else:
            error = "Send a sticker, a GIF or an emoji."
    elif field == "key":
        try:
            await m.delete()
        except Exception:
            pass
        if re.fullmatch(r"[\w\-.]{20,200}", text):
            data["keys"] = list(dict.fromkeys([*data["keys"], text]))
        else:
            error = "That does not look like an API key."
    elif field == "model":
        if re.fullmatch(r"gemini-[a-z0-9.\-]{1,60}", text):
            data["model"] = text
        else:
            error = "Model names start with gemini-."
    elif 0 < len(text) <= 500:
        data["prompt"] = text
    else:
        error = "Send 1 to 500 characters."
    if error:
        return await ctx.show("Try Again", f"❌ {error}", kb([btn("❌ Cancel", "cl")], back(ctx)))
    await closer.save(ctx.repo, data, org)
    await home(ctx, "✅ Saved.")


def register(router, _scheduler):
    router.callback("cl", route)
    router.inputs["closer"] = on_input
