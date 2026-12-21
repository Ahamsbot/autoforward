"""Media FX: blur, cover, watermark and their settings."""
import asyncio
import html
import io
import logging
import re

from forwarding.adapter import to_post
from media.errors import MediaError
from media.image import crop_rect
from media.settings import active, BLUR_KEYS, fx_of
from pipeline.text import EMOJI
from utils.status import mark
from utils.timefmt import now_utc
from utils.ui import btn, kb, nav, send


log = logging.getLogger("media_fx")


BLURS = {"blur_face": "Face Blur", "blur_private": "Private Parts Blur", "blur_body": "Full Body Blur"}


MODES = {"off": "Off", "inpaint": "Inpaint", "blur": "Blur box", "crop": "Crop"}


REGIONS = {"br": ("Bottom right", [70, 88, 30, 12]), "bl": ("Bottom left", [0, 88, 30, 12]),
           "tr": ("Top right", [70, 0, 30, 12]), "tl": ("Top left", [0, 0, 30, 12]),
           "bottom": ("Bottom strip", [0, 90, 100, 10])}


COLORS = {"FFFFFF": "⚪ White", "FFD700": "🟡 Gold", "FF3B30": "🔴 Red", "00E5FF": "🔵 Cyan", "000000": "⚫ Black"}


_tasks = set()


async def current(ctx):
    org = await ctx.org()
    return org, fx_of(org.get("options"))


def summary(fx) -> str:
    blur = " ".join(f"{mark(fx[k])}{v}" for k, v in BLURS.items())
    text = html.escape(fx["wm_text"][:80]) if fx["wm_text"] else "Not set"
    return (f"📷 Photos only: videos & GIFs stay untouched\n🫥 {blur}\n🩹 Old watermark: {MODES[fx['cover_mode']]} {fx['cover_region']}\n"
            f"💧 Watermark: {mark(fx['wm_on'])} • text: {text} • image: {mark(fx['wm_image'])}\n"
            f"🎨 {fx['wm_color']} • opacity {fx['wm_opacity']}% • size {fx['wm_size']}%")


async def screen(ctx, title, rows, note="", back="fx"):
    _, fx = await current(ctx)
    await ctx.show(title, f"{note}\n{summary(fx)}", kb(*rows, nav(back)))


async def home(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    await screen(ctx, "Media FX", [[btn("🫥 Blur", "fx:blur"), btn("🩹 Old Watermark", "fx:cover")],
                                   [btn("💧 My Watermark", "fx:wm")], [btn("🧪 Test on Sample", "fx:ask:sample")]],
                 note, "sf:c2e" if ctx.org_seq else "sf")


async def blur(ctx, note=""):
    _, fx = await current(ctx)
    await screen(ctx, "Blur", [[btn(f"{mark(fx[k])} {v}", f"fx:t:{k}")] for k, v in BLURS.items()], note)


async def cover(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    _, fx = await current(ctx)
    modes = [btn(f"{mark(fx['cover_mode'] == k)} {v}", f"fx:mode:{k}") for k, v in MODES.items()]
    regions = [btn(f"{mark(fx['cover_region'] == r)} {n}", f"fx:reg:{k}") for k, (n, r) in REGIONS.items()]
    await screen(ctx, "Old Watermark", [modes[:2], modes[2:], regions[:2], regions[2:4], regions[4:],
                                        [btn("✏️ Custom Region", "fx:ask:region")]], note)


async def watermark(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    _, fx = await current(ctx)
    colors = [btn(n, f"fx:color:{k}") for k, n in COLORS.items()]
    await screen(ctx, "My Watermark", [
        [btn(f"{mark(fx['wm_on'])} Watermark", "fx:t:wm_on")],
        [btn("✏️ Text", "fx:ask:text"), btn("🖼 Image", "fx:ask:image")],
        [btn("🗑 Text", "fx:clear:text"), btn("🗑 Image", "fx:clear:image")],
        colors[:3], colors[3:] + [btn("🎨 Hex", "fx:ask:color")],
        [btn(f"Opacity {v}%", f"fx:op:{v}") for v in (50, 75, 100)],
        [btn(f"Size {v}%", f"fx:size:{v}") for v in (20, 30, 45)],
        [btn("✏️ Custom opacity", "fx:ask:opacity"), btn("✏️ Custom size", "fx:ask:size")]], note)


PROMPTS = {
    "sample": "Send a photo. Current media settings will be applied.",
    "text": "Send the watermark text (max 60 characters, up to 2 lines, no emoji).",
    "image": "Send the logo. Send a PNG as a <b>file</b> to keep transparency (max 1 MB).",
    "color": "Send a hex colour, e.g. <code>#FF8800</code>.",
    "opacity": "Send opacity, 10 to 100.", "size": "Send size, 5 to 90 (% of media width).",
    "region": "Send <code>x y width height</code> in percent, e.g. <code>70 88 30 12</code>.",
}


async def ask(ctx, field):
    await ctx.set_state(300, kind="fx", field=field)
    where = {"sample": "fx", "region": "fx:cover"}.get(field, "fx:wm")
    await ctx.show("Input Needed", PROMPTS[field], kb([btn("❌ Cancel", where)], nav("fx")))


async def put(ctx, key, value):
    org, _ = await current(ctx)
    await ctx.repo.set_option(org["_id"], f"fx.{key}", value)


async def run_sample(ctx, fx, logo, loader=None):
    msg = ctx.message
    try:
        post = to_post(msg)
        async with ctx.router.media.processed({post.id: msg}, [post], fx, logo) as ready:
            await ctx.client.send_photo(msg.chat.id, ready[0].path, caption="🧪 Result")
    except MediaError as e:
        await send(ctx.client, msg.chat.id, f"❌ {html.escape(str(e))}")
    except Exception:
        log.exception("sample failed")
        await send(ctx.client, msg.chat.id, "❌ Could not process that sample.")
    finally:
        if loader is not None:
            try:
                await loader.delete()
            except Exception:
                pass


async def on_input(ctx):
    state = await ctx.repo.db.states.find_one({"_id": ctx.uid, "kind": "fx"})
    if not state:
        return
    if state["expires_at"] <= now_utc():
        return await home(ctx, "⌛ Input timed out.")
    field, msg = state["field"], ctx.message
    raw = str(msg.text or "").strip()
    org, fx = await current(ctx)
    error = None
    if field == "sample":
        doc = msg.document
        if not (msg.photo or (doc and (doc.mime_type or "").startswith("image/") and doc.mime_type != "image/gif")):
            error = "Send a photo or an image file."
        elif not active(fx):
            error = "Turn on at least one media setting first."
        else:
            await ctx.repo.clear_state(ctx.uid)
            logo = await ctx.repo.get_setting(ctx.uid, org["_id"], "wm_image")
            loader = await send(ctx.client, msg.chat.id, "⏳ Processing…")
            task = asyncio.create_task(run_sample(ctx, fx, logo, loader))  # keeps the bot responsive
            _tasks.add(task)
            task.add_done_callback(_tasks.discard)
            return
    elif field == "text":
        if not raw or len(raw) > 60 or raw.count("\n") > 1 or EMOJI.search(raw):
            error = "Invalid text."
        else:
            await put(ctx, "wm_text", raw)
            await put(ctx, "wm_on", True)
    elif field == "image":
        media = msg.photo or msg.document
        if not media or (media.file_size or 0) > 1024 * 1024:
            error = "Send an image up to 1 MB."
        else:
            try:
                from PIL import Image
            except ImportError:
                error = "Logo upload requires 'pillow' (PIL) to be installed."
            else:
                try:
                    dl = await ctx.client.download_media(msg, in_memory=True)
                    if not dl:
                        raise ValueError("download failed")
                    data = dl.getvalue()
                    im = Image.open(io.BytesIO(data))
                    if im.width * im.height > 4_000_000:
                        raise ValueError("too large")
                    im.verify()
                except Exception:
                    error = "That is not a usable image (max 4 megapixels)."
                else:
                    await ctx.repo.set_setting(ctx.uid, org["_id"], "wm_image", data)
                    await put(ctx, "wm_image", True)
                    await put(ctx, "wm_on", True)
    elif field == "color":
        if not re.fullmatch(r"#?[0-9a-fA-F]{6}", raw):
            error = "Invalid hex colour."
        else:
            await put(ctx, "wm_color", "#" + raw.lstrip("#").upper())
    elif field in ("opacity", "size"):
        low, high = (10, 100) if field == "opacity" else (5, 90)
        if not (raw.isdecimal() and low <= int(raw) <= high):
            error = f"Send a number from {low} to {high}."
        else:
            await put(ctx, f"wm_{field}", int(raw))
    elif field == "region":
        parts = raw.split()
        ok = len(parts) == 4 and all(p.isdecimal() for p in parts)
        if ok:
            x, y, w, h = map(int, parts)
            ok = 1 <= w and 1 <= h and x + w <= 100 and y + h <= 100 and w * h <= 5000
        if not ok:
            error = "Invalid region (must fit inside 100% and cover at most half)."
        else:
            await put(ctx, "cover_region", [x, y, w, h])
            if fx["cover_mode"] == "crop":
                await put(ctx, "cover_mode", "off")  # choose crop again so it is re-checked
    if error:
        return await ctx.show("Try Again", f"❌ {error}\n\n{PROMPTS[field]}", kb([btn("❌ Cancel", "fx")], nav("fx")))
    await (cover if field == "region" else watermark)(ctx, "✅ Saved.")


async def route(ctx):
    action, *args = ctx.args or ("home",)
    arg = args[0] if args else ""
    screens = {"home": home, "blur": blur, "cover": cover, "wm": watermark}
    if action in screens:
        return await screens[action](ctx)
    _, fx = await current(ctx)
    if action == "ask" and arg in PROMPTS:
        return await ask(ctx, arg)
    if action == "t" and arg in (*BLUR_KEYS, "wm_on"):
        turning_on = not fx[arg]
        if turning_on and arg in BLUR_KEYS:
            await ctx.query.answer("Loading detector…")
            try:  # fail now, not at the first post
                await asyncio.to_thread(ctx.router.media.detectors.load, {**fx, arg: True})
            except MediaError as e:
                return await blur(ctx, f"❌ {html.escape(str(e)[:200])}")
        await put(ctx, arg, turning_on)
        return await (watermark if arg == "wm_on" else blur)(ctx)
    if action == "mode" and arg in MODES:
        if arg == "crop":
            try:
                crop_rect(fx["cover_region"], 1000, 1000)
            except MediaError as e:
                return await ctx.alert(str(e))
        await put(ctx, "cover_mode", arg)
        return await cover(ctx)
    if action == "reg" and arg in REGIONS:
        await put(ctx, "cover_region", REGIONS[arg][1])
        return await cover(ctx)
    if action == "color" and arg in COLORS:
        await put(ctx, "wm_color", "#" + arg)
        return await watermark(ctx)
    if action in ("op", "size") and arg.isdecimal() and 5 <= int(arg) <= 100:
        await put(ctx, "wm_opacity" if action == "op" else "wm_size", int(arg))
        return await watermark(ctx)
    if action == "clear" and arg in ("text", "image"):
        await put(ctx, f"wm_{arg}", "" if arg == "text" else False)
        if arg == "image":
            org, _ = await current(ctx)
            await ctx.repo.set_setting(ctx.uid, org["_id"], "wm_image", None)
        return await watermark(ctx, "🗑 Cleared.")
    await ctx.alert("Old button. Open the menu again.")


def register(router, _scheduler):
    router.callback("fx", route)
    router.inputs["fx"] = on_input
