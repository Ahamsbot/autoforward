"""ADVANCE STEP 1: Source -> Converter bot (hop screen + converter bot settings)."""
import asyncio
import html
import re

from converter.gateway import ConverterError
from converter.service import conv_opts
from converter.sessions import NoSession
from pipeline import Post
from shared.common import _hop_tail, conv_tag_of, current
from shared.home import home
from utils.card import tree
from utils.status import mark
from utils.ui import btn, kb, nav


async def s2c(ctx, note=""):
    """Advance hop 1: Source ➜ Converter bot."""
    await ctx.repo.clear_state(ctx.uid)
    org, opts = await current(ctx)
    if org["kind"] != "advance":
        return await home(ctx)
    sources = await ctx.repo.sources(org["_id"])
    conv = (org.get("options") or {}).get("conv_bot")
    jobs = await ctx.repo.job_counts(org_id=org["_id"])
    live, ctag = bool(org["enabled"]), conv_tag_of(org)
    lines = [f"{mark(live)} Source ➜ Converter bot: {'ON' if live else 'OFF'}",
             f"📡 Sources: {len(sources)}", f"🤖 Converter: {html.escape(conv) if conv else 'Not set'}",
             f"🔁 Converting: {jobs['pending'] + jobs['sending']} waiting • {jobs['failed']} failed",
             f"🏷 Forward tag: {mark(ctag)} {'ON (posts reach the converter as forwards)' if ctag else 'OFF (plain copies)'}"]
    rows = [[btn(f"{mark(live)} Source ➜ Converter {'ON' if live else 'OFF'}", "sf:power")],
            [btn("📡 Sources", "sf:src"), btn("🤖 Converter", "ao:cv")],
            _hop_tail(),
            [btn(f"{mark(ctag)} Forward Tag {'ON' if ctag else 'OFF'}", "sf:ctag")],
            [btn("⚙️ Organisation", "ao:cfg")]]
    await ctx.show("Source ➜ Converter bot", (f"{note}\n" if note else "") + tree(lines), kb(*rows, nav("sf")))


_tasks = set()


PRESETS = {"t": ("conv_timeout", "⏱ Timeout", (60, 120, 300), "s"),
           "r": ("conv_retries", "🔁 Retries", (1, 3, 5), ""),
           "s": ("conv_settle", "⌛ Settle", (2, 3, 6), "s")}


# ---------- converter ----------
async def converter_screen(ctx, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org = await ctx.org()
    o, c = org.get("options") or {}, conv_opts(org)
    jobs = await ctx.repo.job_counts(org_id=org["_id"])
    has = bool(await ctx.repo.session_of(ctx.uid))
    body = (f"{note}\n🤖 Bot: {html.escape(o['conv_bot']) if o.get('conv_bot') else 'Not set'}\n"
            f"🔑 Session: {mark(has)}\n⏱ Timeout {c['conv_timeout']}s • 🔁 Retries {c['conv_retries']} • "
            f"⌛ Settle {c['conv_settle']}s\n📥 Waiting {jobs['pending'] + jobs['sending']} • done {jobs['done']} • "
            f"skipped {jobs['skipped']} • failed {jobs['failed']}")
    rows = [[btn("✏️ Set converter bot", "ao:ask:cvbot"), btn("🧪 Test", "ao:cvtest")]]
    for key, (_, label, values, unit) in PRESETS.items():
        rows.append([btn(f"{label} {v}{unit}", f"ao:p:{key}:{v}") for v in values])
    rows.append([btn(f"{mark(c['conv_tag'])} Forward tag {'ON' if c['conv_tag'] else 'OFF'}", "ao:tag")])
    if jobs["failed"]:
        rows.append([btn(f"🔄 Retry failed ({jobs['failed']})", "ao:retry")])
    await ctx.show("Converter", body, kb(*rows, nav("sf:s2c")))


async def test_converter(ctx):
    org = await ctx.org()
    key = (org.get("options") or {}).get("conv_key")
    if not key:
        return await ctx.alert("Set the converter bot first.")
    await ctx.query.answer("Testing… this can take a minute.")
    await converter_screen(ctx, "🧪 Testing… the result arrives as a new message.")
    ctx.query = None  # the result is sent, not edited over whatever is open by then
    task = asyncio.create_task(run_test(ctx, org, key))  # never occupy an update worker for minutes
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


async def run_test(ctx, org, key):
    try:
        lane = await ctx.router.converter.gateway.lane(ctx.uid, key)
        post = Post(0, "text", "https://example.com/test-link")
        c = conv_opts(org)
        reply = await ctx.router.converter.gateway.ask(lane, [post], False, c["conv_timeout"], c["conv_settle"])
        text = reply[0].text or reply[0].caption or "(media)"
        note = f"🧪 Reply: {html.escape(str(text)[:300])}"
    except (NoSession, ConverterError) as e:
        note = f"🧪 ❌ {html.escape(str(e))}"
    except Exception as e:
        note = f"🧪 ❌ {type(e).__name__}"
    await ctx.show("Converter Test", note, kb(nav("sf:s2c")))


async def save_converter(ctx, org) -> str:
    raw = re.sub(r"^(https?://)?t\.me/", "", str(ctx.message.text or "").strip()).lstrip("@")
    if not re.fullmatch(r"[A-Za-z]\w{3,31}", raw):
        return "Send the bot @username."
    try:
        client = await ctx.router.converter.sessions.get(ctx.uid)
        user = await client.get_users(raw)
    except NoSession as e:
        return f"{e}. Add your account session first."
    except Exception:
        return "Cannot find that user."
    if not user.is_bot:
        return "That is not a bot."
    key = raw.lower()
    await ctx.repo.set_option(org["_id"], "conv_bot", f"@{user.username or raw}")
    await ctx.repo.set_option(org["_id"], "conv_key", key)
    try:
        await client.send_message(user.id, "/start")
    except Exception:
        pass
    return ""
