"""Features screens: header / footer / replace / whitelist / blacklist / dup / text / emoji / media types."""
import html

from pipeline.process import MEDIA_TYPES
from pipeline.rules import URL
from pipeline.text import TOP_LINES
from shared.common import back, current
from utils.status import mark
from utils.ui import btn, kb, nav


WAIT = 300


PAGE = 8


TOGGLES = {  # screen: (option, title, explanation)
    "header": ("header_on", "Header", "Added above every post."),
    "footer": ("footer_on", "Footer", "Added below every post."),
    "replace": ("replace_on", "Link Replace", "Changes links found in the source post."),
    "wl": ("whitelist_on", "Whitelist", "Only posts with an allowed word or link pass. Empty lists allow all."),
    "bl": ("blacklist_on", "Blacklist", "Posts with a blocked word or link are dropped."),
    "dup": ("dup_on", "Duplicate Skip", "Same file or same text is posted only once."),
    "text": ("text_on", "Text", "OFF removes the source caption/text."),
    "emoji": ("emoji_on", "Emoji", "OFF strips emojis from the source text."),
    "top3": ("top3_on", f"Top {TOP_LINES} Lines",
             f"ON keeps the first {TOP_LINES} ordinary source lines (even if Text is OFF). Lines that match your "
             "Whitelist (words / links, e.g. the converter link) always pass and do not use up these lines."),
}


LISTS = {"wl_word": ("wl", "Allowed words"), "wl_link": ("wl", "Allowed links"),
         "bl_word": ("bl", "Blocked words"), "bl_link": ("bl", "Blocked links"),
         "replace": ("replace", "Link rules")}


MEDIA_NAMES = {"photo": "Photo", "video": "Video", "animation": "GIF", "document": "Document",
               "text": "Text only"}


def is_link(value: str) -> bool:
    return bool(URL.fullmatch(value)) and len(value) <= 300


async def features(ctx):
    await ctx.repo.clear_state(ctx.uid)
    org, opts = await current(ctx)
    buttons = [btn(f"{mark(opts[k])} {t}", f"sf:f:{name}") for name, (k, t, _) in TOGGLES.items()]
    rows = [buttons[i:i + 2] for i in range(0, len(buttons), 2)]
    await ctx.show("Features", "Tap a feature to open its settings.",
                   kb(*rows, [btn("🎞 Media Types", "sf:media")], back("sf:c2e" if org["kind"] == "advance" else "sf")))


async def feature(ctx, name: str, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org, opts = await current(ctx)
    key, title, info = TOGGLES[name]
    rows = [[btn(f"{mark(opts[key])} {title}", f"sf:t:{name}")]]
    body = [note, info, f"Status: {mark(opts[key])} {'ON' if opts[key] else 'OFF'}"]
    if name in ("header", "footer"):
        saved = opts[name]
        body.append(f"Current: {html.escape(saved['text'][:300]) if saved else 'Not set'}")
        rows.append([btn("✏️ Set text", f"sf:ask:{name}"), btn("🗑 Clear", f"sf:clear:{name}")])
    if name == "replace":
        link = opts["replace_all_link"]
        body.append(f"Replace all with: {html.escape(link) if link else 'Not set'}")
        rows.append([btn(f"{mark(opts['replace_all_on'])} Replace ALL links", "sf:all")])
        rows.append([btn("✏️ Set ALL-link", "sf:ask:allink")])
    for kind, (screen, label) in LISTS.items():
        if screen == name:
            count = len(await ctx.repo.items(org["_id"], kind))
            rows.append([btn(f"📋 {label} ({count})", f"sf:list:{kind}:0")])
    await ctx.show(title, "\n".join(x for x in body if x), kb(*rows, back("sf:features")))


async def list_screen(ctx, kind: str, page: int = 0, note=""):
    await ctx.repo.clear_state(ctx.uid)
    org, _ = await current(ctx)
    screen, label = LISTS[kind]
    items = await ctx.repo.items(org["_id"], kind)
    page = max(0, min(page, (len(items) - 1) // PAGE))
    shown = items[page * PAGE:(page + 1) * PAGE]

    def show(v):
        return " → ".join(v) if kind == "replace" else v

    body = note + "\n" + ("\n".join(f"• {html.escape(show(i['value'])[:200])}" for i in shown) or "List is empty.")
    rows = [[btn(f"🗑 {show(i['value'])[:40]}", f"sf:rm:{kind}:{i['_id']}")] for i in shown]
    pager = []
    if page:
        pager.append(btn("◀️ Prev", f"sf:list:{kind}:{page - 1}"))
    if (page + 1) * PAGE < len(items):
        pager.append(btn("Next ▶️", f"sf:list:{kind}:{page + 1}"))
    if pager:
        rows.append(pager)
    await ctx.show(label, body, kb(*rows, [btn("➕ Add", f"sf:ask:{kind}")], back(f"sf:f:{screen}")))


async def media_screen(ctx):
    await ctx.repo.clear_state(ctx.uid)
    _, opts = await current(ctx)
    rows = [[btn(f"{mark(opts['media'][k])} {MEDIA_NAMES[k]}", f"sf:m:{k}")] for k in MEDIA_TYPES]
    await ctx.show("Media Types", "Only ✅ types pass. Audio, stickers, polls etc. are always skipped.",
                   kb(*rows, back("sf:features")))


PROMPTS = {
    "source": "Send the channel/group @username or ID, or forward a channel post.\nYour account must have joined it.",
    "engine": "Send the channel @username or ID, or forward a post from it.\nYour account must be able to post there.\n"
              "You can add more than one engine.",
    "header": "Send the header text (formatting is kept, max 500 characters).",
    "footer": "Send the footer text (formatting is kept, max 500 characters).",
    "allink": "Send the one link that replaces all links.",
    "replace": "One rule per line:\n<code>old-domain-or-link => new-link</code>",
    "wl_word": "Send words or phrases, one per line.", "bl_word": "Send words or phrases, one per line.",
    "wl_link": "Send domains or links, one per line.", "bl_link": "Send domains or links, one per line.",
}


async def ask(ctx, field: str):
    await ctx.set_state(WAIT, kind="smart", field=field)
    where = {"source": "sf:src", "engine": "sf:eng", "allink": "sf:f:replace"}.get(field) or (
        f"sf:list:{field}:0" if field in LISTS else f"sf:f:{field}")
    await ctx.show("Input Needed", PROMPTS[field], kb([btn("❌ Cancel", where)], nav()))
