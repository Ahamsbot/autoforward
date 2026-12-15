"""
AMFBot - Advance Auto Message Forwarder Bot
============================================
main.py = EVERY feature / command / text lives here. Future updates: edit ONLY this file.
Stable plumbing (config, DB, RAM cache, loop guard, entity engine, rate limiter, health
server) lives in core/ and does not need to change when you add or modify features.
"""
import asyncio
import copy
import html
import io
import json
import logging
import re
import signal
import time
import uuid
from datetime import datetime, timedelta, timezone

try:
    import uvloop

    uvloop.install()
except Exception:  # uvloop missing / Windows
    pass

from pyrogram import Client, enums, filters, raw, types
from pyrogram import utils as pyro_utils
from pyrogram.errors import (
    FloodWait,
    MessageNotModified,
    PasswordHashInvalid,
    PhoneCodeExpired,
    PhoneCodeInvalid,
    PhoneNumberInvalid,
    RPCError,
    SessionPasswordNeeded,
    Unauthorized,
    UserNotParticipant,
)
from pyrogram.handlers import DeletedMessagesHandler, EditedMessageHandler, MessageHandler
from pyrogram.types import (
    BotCommand,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Kb,
    InputMediaAudio,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
)

from core import config, database as db, entities as E, loop_guard as LG
from core.cache import RAM
from core.health import self_ping, start_health
from core.ratelimit import SendLimiter, TTLCache, call_with_retry, fingerprint

# ============================================================================
# 1. EDITABLE SETTINGS (plans, limits, texts)
# ============================================================================
PLANS = {
    "free": {"name": "Free", "rules": 1, "sources": 1, "destinations": 1, "daily": 100,
             "transforms": False, "old": False, "sync": False},
    "premium": {"name": "Premium", "rules": 10, "sources": 10, "destinations": 10, "daily": 0,
                "transforms": True, "old": True, "sync": False},
    "enterprise": {"name": "Enterprise", "rules": 50, "sources": 50, "destinations": 50, "daily": 0,
                   "transforms": True, "old": True, "sync": True},
}
# daily = 0 means unlimited.  transforms = replace_link / convert_channellink / replace_text /
# trim_text / mono_text / header / footer.   old = /forward_old.   sync = /msg_sync.
FLAG_NAMES = {"transforms": "advanced text/link transforms", "old": "/forward_old", "sync": "/msg_sync"}

RESET_TZ_OFFSET_MIN = 330   # daily counter resets at local midnight (330 = IST)
DEFAULT_TZ_OFFSET_MIN = 330  # default timezone for /quiet_hours
DEDUP_TTL = 3600             # seconds a fingerprint is remembered (duplicate deduplicator)
MAX_LIST_ITEMS = 300         # max keywords / replacements per rule
PAGE = 8                     # rows per page in lists

RULE_DEFAULTS = {
    "mode": "all", "delay": 0, "url_preview": True, "blacklist": [], "whitelist": [],
    "case_sensitive": False, "remove_links": False, "remove_username": False,
    "replace_links": [], "convert_channel": "", "replace_pairs": [], "replace_all": None,
    "trim": [], "mono": False, "only_mono": False, "header": None, "footer": None,
    "msg_sync": False, "dedup": False, "quiet": None,
}

# (field, label, plan flag) -> toggle buttons on /config
TOGGLES = [
    ("url_preview", "🔗 URL preview", None), ("remove_links", "🚫 Remove links", None),
    ("remove_username", "🚫 Remove @username", None), ("mono", "🔤 Mono text", "transforms"),
    ("only_mono", "🔤 Only mono", "transforms"), ("dedup", "♻️ Dedup", None),
    ("msg_sync", "🔁 Msg sync", "sync"), ("case_sensitive", "Aa Case-sensitive", None),
]

BOT_COMMAND_LIST = [
    ("start", "Welcome & quick start"), ("help", "Help & support"), ("login", "Login your account"),
    ("logout", "Logout & remove data"), ("status", "Your status"), ("add_rule", "Create a rule"),
    ("rules", "List rules"), ("set_rule", "Select current rule"), ("edit_rule", "Rename a rule"),
    ("toggle_rule", "Turn a rule ON/OFF"), ("delete_rule", "Delete a rule"),
    ("current_rule", "Current rule"), ("config", "Config dashboard"), ("source", "Add sources"),
    ("destination", "Add destinations"), ("remove_source", "Remove sources"),
    ("remove_destination", "Remove destinations"), ("start_forwarding", "Start forwarding"),
    ("stop_forwarding", "Stop forwarding"), ("set_options", "Media / text / all"),
    ("delay", "Forward delay"), ("url_preview", "Toggle link preview"),
    ("forward_old", "Copy old messages"), ("msg_sync", "Edit/delete sync"),
    ("blacklist_keywords", "Blocked words"), ("whitelist_keywords", "Allowed words"),
    ("remove_links", "Remove links"), ("replace_link", "Replace links"),
    ("convert_channellink", "Convert channel links"), ("remove_username", "Remove @usernames"),
    ("replace_text", "Replace text"), ("trim_text", "Trim words/phrases"), ("mono_text", "Monospace tokens"),
    ("header", "Header text"), ("footer", "Footer text"), ("quiet_hours", "Quiet hours / active window"),
    ("dedup", "Duplicate filter"), ("case_sensitive", "Case-sensitive match"),
    ("subscription", "Your plan"), ("usage", "Usage stats"), ("fix_limits", "Fix plan limits"),
    ("check_compliance", "Check plan compliance"), ("promo_code", "Redeem promo code"),
    ("export_config", "Backup rules"), ("import_config", "Restore rules"),
    ("more_settings", "More settings"), ("reset_settings", "Reset settings"),
    ("check_join", "Verify channel join"), ("channel_status", "Channel status"),
    ("debug_forwarding", "Forwarding diagnostics"), ("debug_sources", "Check sources"),
    ("debug_destinations", "Check destinations"), ("test_chats", "List your chats"),
]

# ============================================================================
# 2. GLOBALS
# ============================================================================
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("pyrogram").setLevel(logging.WARNING)
log = logging.getLogger("amfbot")

bot = Client(
    "amfbot", api_id=config.API_ID, api_hash=config.API_HASH, bot_token=config.BOT_TOKEN,
    in_memory=True, parse_mode=enums.ParseMode.HTML, workers=16, sleep_threshold=30,
)
limiter = SendLimiter(min_interval=0.7)
dedupe = TTLCache(20000)
HAS_LPO = hasattr(types, "LinkPreviewOptions")
NOPREV = {"link_preview_options": types.LinkPreviewOptions(is_disabled=True)} if HAS_LPO else {"disable_web_page_preview": True}
ICON = {"channel": "📢", "supergroup": "👥", "group": "👥", "private": "👤", "bot": "🤖"}
MEDIA_ATTRS = ("photo", "video", "document", "audio", "voice", "animation", "sticker", "video_note")
esc = html.escape


# ============================================================================
# 3. SMALL HELPERS
# ============================================================================
def now_ts() -> int:
    return int(time.time())


def today_key() -> str:
    return (datetime.now(timezone.utc) + timedelta(minutes=RESET_TZ_OFFSET_MIN)).strftime("%Y-%m-%d")


async def _safe(coro):
    try:
        await coro
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("task failed")


def spawn(coro) -> asyncio.Task:
    t = asyncio.get_event_loop().create_task(_safe(coro))
    RAM.tasks.add(t)
    t.add_done_callback(RAM.tasks.discard)
    return t


async def say(m, text, kb=None, **kw):
    return await m.reply_text(text, reply_markup=kb, **NOPREV, **kw)


async def edit(msg, text, kb=None):
    if msg is None:
        return
    try:
        await msg.edit_text(text, reply_markup=kb, **NOPREV)
    except MessageNotModified:
        pass
    except Exception as e:
        log.debug("edit failed: %s", e)


def args_of(m) -> str:
    parts = (m.text or "").split(None, 1)
    return parts[1].strip() if len(parts) > 1 else ""


def kb(*rows):
    rows = [list(r) for r in rows if r]
    return Kb(rows) if rows else None


def yn(v) -> str:
    return "✅" if v else "❌"


def chat_line(c: dict) -> str:
    return f"{ICON.get(c['type'], '💬')} {esc(c['title'])} <code>{c['id']}</code>"


def rss_mb() -> str:
    try:
        with open("/proc/self/status") as f:
            for line in f:
                if line.startswith("VmRSS"):
                    return f"{int(line.split()[1]) // 1024} MB"
    except Exception:
        pass
    return "n/a"


# ============================================================================
# 4. USERS, PLANS, RULES
# ============================================================================
def persist_user(uid: int) -> None:
    if uid in RAM.users:
        db.save_doc("users", RAM.users[uid])


async def ensure_user(tg_user) -> dict:
    uid = tg_user.id
    u = RAM.users.get(uid)
    if not u:
        u = {"_id": uid, "name": tg_user.first_name or "", "username": tg_user.username or "", "plan": "free",
             "plan_expiry": 0, "session": "", "phone": "", "current_rule": "", "forwarding": False,
             "created": now_ts(), "daily": {"d": "", "n": 0}}
        RAM.users[uid] = u
        persist_user(uid)
    return u


def plan_of(uid: int) -> str:
    if uid in config.OWNER_IDS:
        return "enterprise"
    u = RAM.users.get(uid) or {}
    p, exp = u.get("plan", "free"), u.get("plan_expiry", 0)
    if p != "free" and exp and exp < now_ts():
        u["plan"], u["plan_expiry"] = "free", 0
        persist_user(uid)
        return "free"
    return p if p in PLANS else "free"


def plan_cfg(uid: int) -> dict:
    return PLANS[plan_of(uid)]


def locked_text(uid: int, flag: str) -> str:
    return (f"🔒 <b>{FLAG_NAMES.get(flag, flag)}</b> needs a paid plan (you are on "
            f"<b>{plan_cfg(uid)['name']}</b>).\nSee /subscription or contact {config.SUPPORT_LINK}")


def used_today(uid: int) -> int:
    d = RAM.users[uid].setdefault("daily", {"d": "", "n": 0})
    if d["d"] != today_key():
        d["d"], d["n"] = today_key(), 0
    return d["n"]


def bump_daily(uid: int) -> None:
    used_today(uid)
    RAM.users[uid]["daily"]["n"] += 1
    RAM.dirty.add(uid)


def quota_ok(uid: int) -> bool:
    lim = plan_cfg(uid)["daily"]
    return lim == 0 or used_today(uid) < lim


def rules_sorted(uid: int) -> list:
    return sorted(RAM.rules_of(uid).values(), key=lambda r: r["created"])


def new_rule(uid: int, name: str) -> dict:
    rid = uuid.uuid4().hex[:6]
    r = {"_id": rid, "user_id": uid, "name": name.strip()[:40] or "Rule", "active": True,
         "sources": [], "destinations": [], "created": now_ts(), **copy.deepcopy(RULE_DEFAULTS)}
    RAM.rules_of(uid)[rid] = r
    RAM.users[uid]["current_rule"] = rid
    save_rule(r)
    persist_user(uid)
    return r


def save_rule(rule: dict) -> None:
    RAM.compiled.pop(rule["_id"], None)
    RAM.rebuild_index(rule["user_id"])
    db.save_doc("rules", rule)


def cur_rule(uid: int):
    rules = RAM.rules_of(uid)
    r = rules.get(RAM.users.get(uid, {}).get("current_rule", ""))
    if r:
        return r
    lst = rules_sorted(uid)
    return lst[0] if lst else None


async def need_rule(m, uid: int):
    r = cur_rule(uid)
    if not r:
        await say(m, "⚠️ No rule yet. Create one with /add_rule")
    return r


def rule_summary(r: dict) -> str:
    q = r.get("quiet")
    return (
        f"<b>{esc(r['name'])}</b> <code>{r['_id']}</code> {'🟢 ON' if r['active'] else '🔴 OFF'}\n"
        f"📥 Sources: {len(r['sources'])} | 📤 Destinations: {len(r['destinations'])}\n"
        f"Mode: <code>{r['mode']}</code> | Delay: {r['delay']}s | Preview: {yn(r['url_preview'])}\n"
        f"Blacklist: {len(r['blacklist'])} | Whitelist: {len(r['whitelist'])} | Case: {yn(r['case_sensitive'])}\n"
        f"Remove links: {yn(r['remove_links'])} | Remove @user: {yn(r['remove_username'])}\n"
        f"Replace links: {len(r['replace_links'])} | Replace text: {len(r['replace_pairs'])}"
        f"{' +ALL' if r['replace_all'] else ''} | Trim: {len(r['trim'])}\n"
        f"Convert channel: <code>{esc(r['convert_channel']) or '-'}</code>\n"
        f"Mono: {yn(r['mono'])} | Only mono: {yn(r['only_mono'])} | Header: {yn(r['header'])} | Footer: {yn(r['footer'])}\n"
        f"Msg sync: {yn(r['msg_sync'])} | Dedup: {yn(r['dedup'])} | "
        f"Quiet: {yn(q)}{' ' + q['mode'] if q else ''}"
    )


def compliance(uid: int) -> list:
    cfg, issues = plan_cfg(uid), []
    rules = rules_sorted(uid)
    if len(rules) > cfg["rules"]:
        issues.append(f"Rules: {len(rules)} / {cfg['rules']}")
    for r in rules:
        if len(r["sources"]) > cfg["sources"]:
            issues.append(f"'{r['name']}': sources {len(r['sources'])} / {cfg['sources']}")
        if len(r["destinations"]) > cfg["destinations"]:
            issues.append(f"'{r['name']}': destinations {len(r['destinations'])} / {cfg['destinations']}")
        if r["msg_sync"] and not cfg["sync"]:
            issues.append(f"'{r['name']}': msg_sync not allowed on your plan")
    cyc = LG.find_cycle(rules)
    if cyc:
        issues.append("Forwarding loop: " + " -> ".join(map(str, cyc)))
    return issues


# ============================================================================
# 5. FILTERS + TRANSFORMS (all from RAM, no DB)
# ============================================================================
def _expand(m, n):
    try:
        return m.expand(n)
    except Exception:
        return n


def comp(rule: dict) -> dict:
    c = RAM.compiled.get(rule["_id"])
    if c is not None:
        return c
    fl = 0 if rule.get("case_sensitive") else re.IGNORECASE

    def kw(s):
        try:
            return re.compile(s[3:] if s.startswith("re:") else re.escape(s), fl)
        except re.error:
            return None

    def rep(pair):
        old, new = pair
        try:
            if old.startswith("re:"):
                return re.compile(old[3:], fl), (lambda m, n=new: _expand(m, n))
            return re.compile(re.escape(old), fl), new
        except re.error:
            return None

    def trim(item):
        kind, _, val = item.partition(":")
        val = val.strip()
        if not val:
            return None
        body = re.escape(val)
        if kind == "word":
            body = r"(?<!\w)" + body + r"(?!\w)"
        return re.compile(body, fl)

    c = {
        "bl": [p for p in map(kw, rule["blacklist"]) if p],
        "wl": [p for p in map(kw, rule["whitelist"]) if p],
        "repl": [x for x in map(rep, rule["replace_pairs"]) if x],
        "trim": [p for p in map(trim, rule["trim"]) if p],
        "links": [tuple(p) for p in rule["replace_links"]],
    }
    RAM.compiled[rule["_id"]] = c
    return c


def passes_filters(rule: dict, rt: E.RichText, adv: bool) -> bool:
    c, text = comp(rule), rt.text
    if any(p.search(text) for p in c["bl"]):          # 1) blacklist first
        return False
    if c["wl"] and not any(p.search(text) for p in c["wl"]):  # 2) whitelist second
        return False
    if adv and rule["only_mono"] and not E.has_mono(rt):
        return False
    return True


def transform(rule: dict, rt: E.RichText, adv: bool) -> E.RichText:
    c = comp(rule)
    removed = False
    if adv and c["links"]:
        rt = E.replace_links(rt, c["links"])
    if adv and rule["convert_channel"]:
        rt = E.convert_channel(rt, rule["convert_channel"])
    if rule["remove_links"]:
        rt, removed = E.remove_links(rt), True
    if rule["remove_username"]:
        rt, removed = E.remove_usernames(rt), True
    if adv:
        for pat, rep in c["repl"]:
            rt = E.sub(rt, pat, rep)
        for pat in c["trim"]:
            rt, removed = E.sub(rt, pat, ""), True
    if removed:
        rt = E.tidy(rt)
    if adv and rule["replace_all"]:
        ra = rule["replace_all"]
        rt = E.RichText(ra["text"], E.deserialize(ra["ents"]))
    if adv and rule["mono"]:
        rt = E.mono_tokens(rt)
    if adv and rule["header"]:
        rt = E.prepend(rt, rule["header"]["text"], E.deserialize(rule["header"]["ents"]))
    if adv and rule["footer"]:
        rt = E.append(rt, rule["footer"]["text"], E.deserialize(rule["footer"]["ents"]))
    return rt


def in_quiet(rule: dict) -> bool:
    q = rule.get("quiet")
    if not q:
        return False
    t = datetime.now(timezone.utc) + timedelta(minutes=q["tz"])
    cur, s, e = t.hour * 60 + t.minute, q["start"], q["end"]
    inside = (s <= cur < e) if s < e else (cur >= s or cur < e)
    return inside if q["mode"] == "quiet" else not inside


# ============================================================================
# 6. USERBOT MANAGER (sessions are started lazily to protect 512MB RAM)
# ============================================================================
async def get_client(uid: int):
    u = RAM.users.get(uid)
    if not u or not u.get("session"):
        return None
    c = RAM.clients.get(uid)
    if c is not None and c.is_connected:
        RAM.last_active[uid] = time.time()
        return c
    lock = RAM.locks.setdefault(uid, asyncio.Lock())
    async with lock:
        c = RAM.clients.get(uid)
        if c is not None and c.is_connected:
            return c
        if c is not None:
            RAM.clients.pop(uid, None)
            try:
                await c.stop()
            except Exception:
                pass
        if len(RAM.clients) >= config.MAX_ACTIVE_CLIENTS:
            await evict_idle(force=True)
        if len(RAM.clients) >= config.MAX_ACTIVE_CLIENTS:
            raise RuntimeError("Server is at its active-session limit. Try again in a few minutes.")
        c = Client(
            f"ub{uid}", api_id=config.API_ID, api_hash=config.API_HASH, session_string=u["session"],
            in_memory=True, workers=4, sleep_threshold=15, parse_mode=enums.ParseMode.DISABLED,
        )
        c.amf_uid = uid
        c.add_handler(MessageHandler(ub_on_message))
        c.add_handler(EditedMessageHandler(ub_on_edit))
        c.add_handler(DeletedMessagesHandler(ub_on_delete))
        try:
            await c.start()
        except Unauthorized:
            u["session"], u["forwarding"] = "", False
            RAM.forwarding.discard(uid)
            persist_user(uid)
            spawn(notify(uid, "⚠️ Your Telegram session expired or was revoked. Please /login again."))
            raise RuntimeError("Session is no longer valid. Please /login again.")
        try:
            c.amf_premium = bool((await c.get_me()).is_premium)
        except Exception:
            c.amf_premium = False
        RAM.clients[uid] = c
        RAM.last_active[uid] = time.time()
        return c


async def stop_client(uid: int, logout: bool = False) -> None:
    c = RAM.clients.pop(uid, None)
    if not c:
        return
    try:
        if logout:
            await c.log_out()
        else:
            await c.stop()
    except Exception:
        try:
            await c.stop()
        except Exception:
            pass


async def evict_idle(force: bool = False) -> None:
    now = time.time()
    limit = 0 if force else config.CLIENT_IDLE_SECONDS
    for uid in list(RAM.clients):
        if uid in RAM.forwarding or uid in RAM.old_jobs:
            continue
        if now - RAM.last_active.get(uid, 0) >= limit:
            await stop_client(uid)
            if force and len(RAM.clients) < config.MAX_ACTIVE_CLIENTS:
                return


async def notify(uid: int, text: str) -> None:
    try:
        await bot.send_message(uid, text)
    except Exception:
        pass


# ============================================================================
# 7. FORWARDING CORE
# ============================================================================
def file_id_of(m):
    for a in MEDIA_ATTRS:
        o = getattr(m, a, None)
        if o:
            return o.file_id, a
    return None, None


def is_media(m) -> bool:
    return bool(m.media) and getattr(m.media, "name", "") not in ("WEB_PAGE", "WEB_PAGE_PREVIEW")


async def ub_on_message(client, m):
    uid = client.amf_uid
    if uid not in RAM.forwarding or not m.chat or getattr(m, "service", None):
        return
    rids = RAM.src_index.get(uid, {}).get(m.chat.id)
    if rids:
        spawn(route_new(client, uid, m, list(rids)))


async def route_new(client, uid, m, rids):
    msgs = [m]
    if m.media_group_id:
        key = (uid, m.chat.id, m.media_group_id)
        if key in RAM.album_pending:
            return
        RAM.album_pending.add(key)
        asyncio.get_event_loop().call_later(45, RAM.album_pending.discard, key)
        await asyncio.sleep(1.5)  # let the whole album arrive
        try:
            msgs = await client.get_media_group(m.chat.id, m.id)
        except Exception:
            msgs = [m]
    for rid in rids:
        rule = RAM.rules_of(uid).get(rid)
        if rule and rule["active"]:
            spawn(process(client, uid, rule, msgs))


async def process(client, uid, rule, msgs, old: bool = False) -> str:
    try:
        return await _process(client, uid, rule, msgs, old)
    except Exception as e:
        RAM.bump(uid, "failed")
        RAM.last_error[uid] = f"{type(e).__name__}: {e}"[:300]
        log.warning("process failed uid=%s: %s", uid, e)
        return "error"


async def _process(client, uid, rule, msgs, old):
    first = msgs[0]
    adv = plan_cfg(uid)["transforms"]
    if not old and in_quiet(rule):
        return "quiet"
    media = is_media(first)
    if (rule["mode"] == "media" and not media) or (rule["mode"] == "text" and media):
        RAM.bump(uid, "filtered")
        return "filtered"
    rt = E.RichText.from_messages(msgs)
    if not passes_filters(rule, rt, adv):
        RAM.bump(uid, "filtered")
        return "filtered"
    if getattr(first, "has_protected_content", False) or getattr(first.chat, "has_protected_content", False):
        RAM.last_error[uid] = "Skipped a message from a chat with protected content (forwarding disabled there)."
        RAM.bump(uid, "filtered")
        return "protected"
    if rule["dedup"]:
        fids = ",".join(str(file_id_of(x)[0] and getattr(getattr(x, file_id_of(x)[1]), "file_unique_id", "")) for x in msgs)
        if dedupe.seen(fingerprint(rule["_id"], rt.text, fids), DEDUP_TTL):
            RAM.bump(uid, "filtered")
            return "duplicate"
    if not quota_ok(uid):
        today = today_key()
        if RAM.notified.get(uid) != today:
            RAM.notified[uid] = today
            spawn(notify(uid, "⏸ Daily forward limit reached. Forwarding resumes automatically after the reset. See /subscription."))
        return "limit"
    rt2 = transform(rule, rt, adv)
    if not is_media(first) and not rt2.text.strip():
        RAM.bump(uid, "filtered")
        return "empty"
    if rule["delay"] and not old:
        await asyncio.sleep(rule["delay"])
        if uid not in RAM.forwarding or not rule["active"]:
            return "stopped"
    ok_any = False
    for dest in list(rule["destinations"]):
        did = dest["id"]
        if did == first.chat.id:
            continue  # belt-and-braces loop protection
        try:
            sent = await send_to_dest(client, uid, rule, did, msgs, rt2)
            ok_any = True
            if rule["msg_sync"] and plan_cfg(uid)["sync"]:
                remember(uid, rule, msgs, did, sent)
        except Exception as e:
            RAM.bump(uid, "failed")
            RAM.last_error[uid] = f"→ {did}: {type(e).__name__}: {e}"[:300]
            log.warning("send failed uid=%s dest=%s: %s", uid, did, e)
    if ok_any:
        bump_daily(uid)
        RAM.bump(uid, "sent")
        return "sent"
    return "error"


async def _send_text(client, chat, rt: E.RichText, preview: bool):
    kw = {"link_preview_options": types.LinkPreviewOptions(is_disabled=not preview)} if HAS_LPO else {"disable_web_page_preview": not preview}
    return await client.send_message(chat, rt.text, entities=rt.entities or None, **kw)


async def send_to_dest(client, uid, rule, did, msgs, rt):
    first = msgs[0]
    cap_limit = 4096 if getattr(client, "amf_premium", False) else 1024
    if len(msgs) > 1:
        rt = E.truncate(rt, cap_limit)
        media, cap_i = [], next((i for i, x in enumerate(msgs) if x.caption), 0)
        for i, x in enumerate(msgs):
            fid, kind = file_id_of(x)
            if not fid:
                continue
            cls = {"photo": InputMediaPhoto, "video": InputMediaVideo, "audio": InputMediaAudio}.get(kind, InputMediaDocument)
            has = i == cap_i and rt.text
            media.append(cls(fid, caption=rt.text if has else "", caption_entities=(rt.entities or None) if has else None))
        return await call_with_retry(limiter, uid, did, client.send_media_group, did, media)
    fid, kind = file_id_of(first)
    if fid:
        rt = E.truncate(rt, cap_limit)
        cap = "" if kind in ("sticker", "video_note") else rt.text
        return [await call_with_retry(limiter, uid, did, client.send_cached_media, did, fid,
                                      caption=cap, caption_entities=(rt.entities or None) if cap else None)]
    if first.text is not None:
        rt = E.truncate(rt, 4096)
        return [await call_with_retry(limiter, uid, did, _send_text, client, did, rt, rule["url_preview"])]
    return [await call_with_retry(limiter, uid, did, first.copy, did)]  # poll / contact / location ...


# ---------------------------------------------------------------- msg_sync
def remember(uid, rule, msgs, did, sent) -> None:
    src_chat = msgs[0].chat.id
    srcs = [x for x in msgs if file_id_of(x)[0]] if len(msgs) > 1 else msgs
    for s, d in zip(srcs, sent if isinstance(sent, list) else [sent]):
        RAM.map_add(uid, src_chat, s.id, rule["_id"], did, d.id)
        db.bg(db.col("msg_map").update_one(
            {"user_id": uid, "src_chat": src_chat, "src_msg": s.id, "rule": rule["_id"]},
            {"$addToSet": {"dests": [did, d.id]}, "$setOnInsert": {"created": datetime.now(timezone.utc)}},
            upsert=True))


async def map_lookup(uid, chat_id, msg_id, rid=None):
    found = RAM.map_get(uid, chat_id, msg_id, rid)
    if found or not any(r["msg_sync"] for r in RAM.rules_of(uid).values()):
        return found
    q = {"user_id": uid, "src_msg": msg_id}
    if chat_id is not None:
        q["src_chat"] = chat_id
    if rid:
        q["rule"] = rid
    out = []
    async for d in db.col("msg_map").find(q):
        out.append((d["rule"], [tuple(x) for x in d["dests"]]))
        for dest, dm in d["dests"]:
            RAM.map_add(uid, d["src_chat"], msg_id, d["rule"], dest, dm)
    return out


async def ub_on_edit(client, m):
    uid = client.amf_uid
    if uid not in RAM.forwarding or not m.chat or not plan_cfg(uid)["sync"]:
        return
    for rid in list(RAM.src_index.get(uid, {}).get(m.chat.id, [])):
        rule = RAM.rules_of(uid).get(rid)
        if rule and rule["msg_sync"]:
            spawn(sync_edit(client, uid, rule, m))


async def sync_edit(client, uid, rule, m):
    maps = await map_lookup(uid, m.chat.id, m.id, rule["_id"])
    if not maps:
        return
    adv = plan_cfg(uid)["transforms"]
    rt = E.RichText.from_message(m)
    if not passes_filters(rule, rt, adv):
        return
    rt2 = transform(rule, rt, adv)  # re-apply configured transformations
    for _rid, dests in maps:
        for dest, dmid in dests:
            try:
                if m.text is not None:
                    kw = {"link_preview_options": types.LinkPreviewOptions(is_disabled=not rule["url_preview"])} if HAS_LPO else {"disable_web_page_preview": not rule["url_preview"]}
                    await call_with_retry(limiter, uid, dest, client.edit_message_text, dest, dmid,
                                          E.truncate(rt2, 4096).text, entities=E.truncate(rt2, 4096).entities or None, **kw)
                elif m.caption is not None or rt2.text:
                    t = E.truncate(rt2, 4096 if getattr(client, "amf_premium", False) else 1024)
                    await call_with_retry(limiter, uid, dest, client.edit_message_caption, dest, dmid,
                                          t.text, caption_entities=t.entities or None)
            except MessageNotModified:
                pass
            except Exception as e:
                RAM.last_error[uid] = f"edit-sync → {dest}: {e}"[:300]


async def ub_on_delete(client, messages):
    uid = client.amf_uid
    if uid not in RAM.forwarding or not plan_cfg(uid)["sync"]:
        return
    for m in messages:
        chat_id = m.chat.id if getattr(m, "chat", None) else None
        if chat_id is not None and chat_id not in RAM.src_index.get(uid, {}):
            continue
        for rid, dests in await map_lookup(uid, chat_id, m.id):
            rule = RAM.rules_of(uid).get(rid)
            if not rule or not rule["msg_sync"]:
                continue
            for dest, dmid in dests:
                try:
                    await call_with_retry(limiter, uid, dest, client.delete_messages, dest, dmid)
                except Exception as e:
                    RAM.last_error[uid] = f"delete-sync → {dest}: {e}"[:300]
            if chat_id is not None:
                RAM.map_drop(uid, chat_id, m.id, rid)
                db.bg(db.col("msg_map").delete_one({"user_id": uid, "src_chat": chat_id, "src_msg": m.id, "rule": rid}))


# ============================================================================
# 8. DECORATORS, STATE MACHINE, JOIN CHECK
# ============================================================================
CB: dict = {}
STATE_HANDLERS: dict = {}


def command(names, login=False, join=True, flag=None, owner=False):
    names = [names] if isinstance(names, str) else list(names)

    def deco(fn):
        async def wrapper(client, m):
            if not m.from_user:
                return
            uid = m.from_user.id
            try:
                if owner and uid not in config.OWNER_IDS:
                    return
                await drop_state(uid)
                u = await ensure_user(m.from_user)
                if join and not await joined(uid):
                    return await send_join_prompt(m)
                if login and not u.get("session"):
                    return await say(m, "⚠️ Please /login first.")
                if flag and not plan_cfg(uid).get(flag):
                    return await say(m, locked_text(uid, flag))
                RAM.last_active[uid] = time.time()
                await fn(m, u)
            except FloodWait as e:
                await asyncio.sleep(e.value)
            except Exception as e:
                log.exception("command %s failed", names[0])
                try:
                    await say(m, f"⚠️ Error: <code>{esc(str(e)[:200])}</code>")
                except Exception:
                    pass

        bot.add_handler(MessageHandler(wrapper, filters.command(names) & filters.private))
        return fn

    return deco


def cb(prefix):
    def deco(fn):
        CB[prefix] = fn
        return fn

    return deco


def state(kind):
    def deco(fn):
        STATE_HANDLERS[kind] = fn
        return fn

    return deco


@bot.on_callback_query()
async def _cb_router(client, q):
    await q.answer()  # ZERO-LAG: always the very first statement
    uid = q.from_user.id
    parts = (q.data or "").split(":")
    fn = CB.get(parts[0])
    if not fn:
        return
    try:
        if parts[0] != "cj":
            await ensure_user(q.from_user)
        await fn(client, q, uid, parts)
    except FloodWait as e:
        await asyncio.sleep(e.value)
    except Exception as e:
        log.exception("callback %s failed", q.data)
        await edit(q.message, f"⚠️ Error: <code>{esc(str(e)[:200])}</code>")


async def _not_cmd(_, __, m):
    return not ((m.text or m.caption or "").startswith("/"))


not_cmd = filters.create(_not_cmd)


@bot.on_message(filters.private & not_cmd & (filters.text | filters.document), group=1)
async def _state_router(client, m):
    if not m.from_user:
        return
    uid = m.from_user.id
    st = RAM.states.get(uid)
    fn = st and STATE_HANDLERS.get(st["kind"])
    if not fn:
        return
    try:
        await fn(m, uid, st)
    except FloodWait as e:
        await asyncio.sleep(e.value)
    except Exception as e:
        log.exception("state %s failed", st["kind"])
        await say(m, f"⚠️ Error: <code>{esc(str(e)[:200])}</code>")


def set_state(uid: int, kind: str, **kw) -> dict:
    RAM.states[uid] = {"kind": kind, "t": time.time(), **kw}
    return RAM.states[uid]


async def drop_state(uid: int) -> None:
    st = RAM.states.pop(uid, None)
    if st and st.get("tmp"):
        try:
            await st["tmp"].disconnect()
        except Exception:
            pass


# ---------------------------------------------------------------- join gate
def _channel_ref():
    ch = config.REQUIRED_CHANNEL
    return int(ch) if ch.lstrip("-").isdigit() else ch


def join_link() -> str:
    if config.REQUIRED_CHANNEL_LINK:
        return config.REQUIRED_CHANNEL_LINK
    ch = config.REQUIRED_CHANNEL
    return "" if (not ch or ch.lstrip("-").isdigit()) else f"https://t.me/{ch.lstrip('@')}"


async def joined(uid: int) -> bool:
    if not config.REQUIRED_CHANNEL or uid in config.OWNER_IDS:
        return True
    if RAM.join_ok.get(uid, 0) > time.time():
        return True
    try:
        mem = await bot.get_chat_member(_channel_ref(), uid)
        ok = mem.status not in (enums.ChatMemberStatus.LEFT, enums.ChatMemberStatus.BANNED)
    except UserNotParticipant:
        ok = False
    except RPCError as e:  # bot cannot verify (not admin?) -> fail open, but log it
        log.warning("join check failed: %s", e)
        return True
    if ok:
        RAM.join_ok[uid] = time.time() + 300
    return ok


async def send_join_prompt(m):
    rows = []
    if join_link():
        rows.append([Btn("📢 Join Channel", url=join_link())])
    rows.append([Btn("✅ I have joined", callback_data="cj")])
    await say(m, "🔒 Please join our channel first to use this bot, then tap <b>I have joined</b>.", Kb(rows))


@cb("cj")
async def cb_join(client, q, uid, parts):
    RAM.join_ok.pop(uid, None)
    if await joined(uid):
        await edit(q.message, "✅ Verified! Send /start to continue.")
    else:
        rows = [[Btn("📢 Join Channel", url=join_link())]] if join_link() else []
        rows.append([Btn("✅ I have joined", callback_data="cj")])
        await edit(q.message, "❌ You have not joined yet. Join and tap the button again.", Kb(rows))


# ============================================================================
# 9. A) ONBOARDING / UTILITY COMMANDS
# ============================================================================
START_TEXT = (
    "👋 <b>Welcome to Advance Auto Message Forwarder!</b>\n\n"
    "Forward messages automatically from any channel / group / chat to others — with filters, "
    "text &amp; link transformations, delay, old-message copy and edit/delete sync.\n\n"
    "<b>Quick start</b>\n1️⃣ /login\n2️⃣ /add_rule\n3️⃣ /source &amp; /destination\n4️⃣ /start_forwarding\n\n"
    "Need commands? /help   •   Dashboard: /config\nSupport: {support}"
)

HELP_TEXT = (
    "📖 <b>Command guide</b>\n\n"
    "<b>Account</b>: /login /logout /status\n"
    "<b>Rules</b>: /add_rule /rules /set_rule /edit_rule /toggle_rule /delete_rule /current_rule /config\n"
    "<b>Chats</b>: /source /destination /remove_source /remove_destination\n"
    "<b>Run</b>: /start_forwarding /stop_forwarding /set_options /delay /url_preview /forward_old /msg_sync\n"
    "<b>Filters</b>: /blacklist_keywords /whitelist_keywords /case_sensitive /dedup /quiet_hours\n"
    "<b>Transforms</b>: /remove_links /replace_link /convert_channellink /remove_username /replace_text "
    "/trim_text /mono_text /header /footer\n"
    "<b>Plan</b>: /subscription /usage /fix_limits /check_compliance /promo_code\n"
    "<b>Backup</b>: /export_config /import_config\n"
    "<b>Debug</b>: /debug_forwarding /debug_sources /debug_destinations /test_chats\n"
    "<b>Other</b>: /more_settings /reset_settings /check_join /channel_status\n\n"
    "💡 Login code tip: send the OTP with spaces (e.g. <code>1 2 3 4 5</code>) so Telegram does not expire it.\n"
    "Support: {support}"
)


@command("start", join=False)
async def cmd_start(m, u):
    await say(m, START_TEXT.format(support=config.SUPPORT_LINK),
              kb([Btn("🆘 Support", url=config.SUPPORT_LINK)] if config.SUPPORT_LINK.startswith("http") else []))


@command("help", join=False)
async def cmd_help(m, u):
    await say(m, HELP_TEXT.format(support=config.SUPPORT_LINK))


@command("more_settings")
async def cmd_more_settings(m, u):
    r = cur_rule(u["_id"])
    await say(m, "⚙️ <b>Advanced settings</b>\n\n/set_options • /delay • /url_preview • /case_sensitive • /dedup • "
                 "/quiet_hours • /msg_sync • /forward_old\n/remove_links • /replace_link • /convert_channellink • "
                 "/remove_username • /replace_text • /trim_text • /mono_text • /header • /footer\n"
                 "/export_config • /import_config • /fix_limits • /reset_settings",
              kb([Btn("📊 Open config dashboard", callback_data=f"cfg:{r['_id']}:home")] if r else []))


@command("reset_settings")
async def cmd_reset(m, u):
    await say(m, "⚠️ <b>Reset settings</b>\nChoose what to reset:",
              kb([Btn("♻️ Current rule settings (keep chats)", callback_data="rs:cur")],
                 [Btn("🗑 EVERYTHING (delete all rules)", callback_data="rs:all")],
                 [Btn("✖ Cancel", callback_data="rs:no")]))


@cb("rs")
async def cb_reset(client, q, uid, parts):
    act = parts[1]
    if act == "no":
        return await edit(q.message, "Cancelled.")
    if act == "cur":
        r = cur_rule(uid)
        if not r:
            return await edit(q.message, "No rule to reset.")
        r.update(copy.deepcopy(RULE_DEFAULTS))
        save_rule(r)
        return await edit(q.message, f"✅ Settings of <b>{esc(r['name'])}</b> reset (sources/destinations kept).")
    for rid in list(RAM.rules_of(uid)):
        db.delete_doc("rules", rid)
    RAM.rules[uid] = {}
    RAM.rebuild_index(uid)
    RAM.users[uid]["current_rule"] = ""
    RAM.forwarding.discard(uid)
    RAM.users[uid]["forwarding"] = False
    persist_user(uid)
    db.bg(db.col("msg_map").delete_many({"user_id": uid}))
    await edit(q.message, "✅ All rules deleted and forwarding stopped.")


@command("check_join", join=False)
async def cmd_check_join(m, u):
    RAM.join_ok.pop(u["_id"], None)
    if await joined(u["_id"]):
        await say(m, "✅ You have joined the required channel. You can use the bot.")
    else:
        await send_join_prompt(m)


@command("channel_status", join=False)
async def cmd_channel_status(m, u):
    if not config.REQUIRED_CHANNEL:
        return await say(m, "ℹ️ No channel is required right now.")
    ok = await joined(u["_id"])
    try:
        chat = await bot.get_chat(_channel_ref())
        me = await bot.get_chat_member(chat.id, "me")
        bot_ok = "✅ admin" if me.status == enums.ChatMemberStatus.ADMINISTRATOR else "⚠️ not admin (join check may fail)"
        title = esc(chat.title or str(chat.id))
    except Exception as e:
        title, bot_ok = esc(config.REQUIRED_CHANNEL), f"❌ {esc(str(e)[:80])}"
    await say(m, f"📢 <b>Required channel</b>: {title}\nYour status: {'✅ joined' if ok else '❌ not joined'}\nBot status: {bot_ok}",
              kb([Btn("📢 Open channel", url=join_link())] if join_link() else []))


# ============================================================================
# 9. B) LOGIN / LOGOUT / STATUS
# ============================================================================
@command("login")
async def cmd_login(m, u):
    if u.get("session"):
        return await say(m, "✅ You are already logged in. Use /logout first to switch accounts.")
    set_state(m.from_user.id, "login_phone")
    await say(m, "📱 Send your phone number with country code:\n"
                 "<code>+919876543210</code>  <code>+1234567890</code>  <code>+441234567890</code>\n"
                 "<code>+61412345678</code>  <code>+4915112345678</code>\n\nSend /start to cancel.")


@state("login_phone")
async def st_login_phone(m, uid, st):
    phone = (m.text or "").strip().replace(" ", "").replace("-", "")
    if not re.fullmatch(r"\+\d{7,15}", phone):
        return await say(m, "❌ Invalid format. Example: <code>+919876543210</code>")
    tmp = Client(f"login{uid}", api_id=config.API_ID, api_hash=config.API_HASH, in_memory=True)
    await tmp.connect()
    try:
        sent = await tmp.send_code(phone)
    except PhoneNumberInvalid:
        await tmp.disconnect()
        return await say(m, "❌ Telegram says this phone number is invalid.")
    except FloodWait as e:
        await tmp.disconnect()
        return await say(m, f"⏳ Too many attempts. Try again in {e.value}s.")
    except Exception as e:
        await tmp.disconnect()
        return await say(m, f"❌ Could not send code: <code>{esc(str(e)[:150])}</code>")
    set_state(uid, "login_otp", tmp=tmp, phone=phone, hash=sent.phone_code_hash)
    await say(m, "📩 OTP sent to your Telegram app.\nSend it <b>with spaces</b>, e.g. <code>1 2 3 4 5</code> "
                 "(plain digits can make Telegram expire the code).")


async def _login_done(m, uid, st):
    tmp = st["tmp"]
    try:
        sess = await tmp.export_session_string()
    finally:
        try:
            await tmp.disconnect()
        except Exception:
            pass
    RAM.states.pop(uid, None)
    ph = st["phone"]
    u = RAM.users[uid]
    u["session"], u["phone"] = sess, ph[:3] + "*" * max(len(ph) - 5, 2) + ph[-2:]
    persist_user(uid)
    try:
        await get_client(uid)
    except Exception as e:
        return await say(m, f"⚠️ Logged in but could not start session: <code>{esc(str(e)[:150])}</code>")
    await say(m, "✅ <b>Login successful!</b> Your session is stored securely (no password is ever saved).\n"
                 "Next: /add_rule → /source → /destination → /start_forwarding")


@state("login_otp")
async def st_login_otp(m, uid, st):
    code = re.sub(r"\D", "", m.text or "")
    try:
        await m.delete()
    except Exception:
        pass
    if not code:
        return await say(m, "❌ Send the digits of the code, e.g. <code>1 2 3 4 5</code>")
    tmp = st["tmp"]
    try:
        await tmp.sign_in(st["phone"], st["hash"], code)
    except SessionPasswordNeeded:
        st["kind"] = "login_pw"
        return await say(m, "🔐 Two-step verification is on. Send your <b>cloud password</b> "
                            "(message is deleted right after).")
    except PhoneCodeInvalid:
        return await say(m, "❌ Wrong code. Try again.")
    except PhoneCodeExpired:
        await drop_state(uid)
        return await say(m, "⌛ Code expired. Start again with /login")
    except FloodWait as e:
        return await say(m, f"⏳ Wait {e.value}s and retry.")
    await _login_done(m, uid, st)


@state("login_pw")
async def st_login_pw(m, uid, st):
    pw = m.text or ""
    try:
        await m.delete()
    except Exception:
        pass
    try:
        await st["tmp"].check_password(pw)
    except PasswordHashInvalid:
        return await say(m, "❌ Wrong password. Try again.")
    await _login_done(m, uid, st)


@command("logout", login=True)
async def cmd_logout(m, u):
    await say(m, "⚠️ <b>Logout</b> disconnects your account, stops forwarding and deletes your rules, "
                 "settings and message mappings. Continue?",
              kb([Btn("✅ Yes, logout", callback_data="lo:y"), Btn("✖ No", callback_data="lo:n")]))


@cb("lo")
async def cb_logout(client, q, uid, parts):
    if parts[1] != "y":
        return await edit(q.message, "Cancelled.")
    RAM.forwarding.discard(uid)
    job = RAM.old_jobs.get(uid)
    if job:
        job["stop"].set()
    await stop_client(uid, logout=True)
    for rid in list(RAM.rules_of(uid)):
        db.delete_doc("rules", rid)
    RAM.rules[uid] = {}
    RAM.rebuild_index(uid)
    db.bg(db.col("msg_map").delete_many({"user_id": uid}))
    u = RAM.users[uid]
    u.update({"session": "", "phone": "", "current_rule": "", "forwarding": False})
    persist_user(uid)
    await edit(q.message, "✅ Logged out. Session and all your rules were removed. /login to start again.")


@command("status")
async def cmd_status(m, u):
    uid = u["_id"]
    rules = list(RAM.rules_of(uid).values())
    lim = plan_cfg(uid)["daily"]
    await say(m, (
        f"📊 <b>Status</b>\n"
        f"Login: {'✅ ' + esc(u.get('phone', '')) if u.get('session') else '❌ not logged in'}\n"
        f"Rules: {sum(1 for r in rules if r['active'])} active / {len(rules)} total\n"
        f"Sources: {sum(len(r['sources']) for r in rules)} | Destinations: {sum(len(r['destinations']) for r in rules)}\n"
        f"Plan: <b>{plan_cfg(uid)['name']}</b>\n"
        f"Today: {used_today(uid)} / {lim if lim else '∞'} forwards\n"
        f"Forwarding: {'▶️ RUNNING' if uid in RAM.forwarding else '⏹ STOPPED'}"))


# ============================================================================
# 9. C) RULES MANAGEMENT
# ============================================================================
async def create_rule_flow(m, uid: int, name: str):
    if len(RAM.rules_of(uid)) >= plan_cfg(uid)["rules"]:
        return await say(m, f"🔒 Rule limit reached for your plan ({plan_cfg(uid)['rules']}). See /subscription")
    r = new_rule(uid, name)
    await say(m, f"✅ Rule <b>{esc(r['name'])}</b> created and selected.\nNow add chats: /source and /destination",
              kb([Btn("⚙️ Open config", callback_data=f"cfg:{r['_id']}:home")]))


@command("add_rule")
async def cmd_add_rule(m, u):
    name = args_of(m)
    if name:
        return await create_rule_flow(m, u["_id"], name)
    set_state(u["_id"], "rule_name")
    await say(m, "📝 Send a name for the new rule, e.g. <code>Tech News</code> or <code>Crypto Updates</code>")


@state("rule_name")
async def st_rule_name(m, uid, st):
    RAM.states.pop(uid, None)
    await create_rule_flow(m, uid, m.text or "Rule")


@command("rules")
async def cmd_rules(m, u):
    uid, cur = u["_id"], cur_rule(u["_id"])
    lst = rules_sorted(uid)
    if not lst:
        return await say(m, "No rules yet. Create one with /add_rule")
    lines = [f"{'🟢' if r['active'] else '🔴'} {'⭐ ' if cur and r['_id'] == cur['_id'] else ''}<b>{esc(r['name'])}</b> "
             f"<code>{r['_id']}</code> — 📥{len(r['sources'])} 📤{len(r['destinations'])} • {r['mode']} • delay {r['delay']}s"
             for r in lst]
    await say(m, "📜 <b>Your rules</b>\n\n" + "\n".join(lines) + "\n\n⭐ = current rule",
              kb([Btn("⚙️ Config dashboard", callback_data=f"cfg:{(cur or lst[0])['_id']}:home")]))


def rule_picker_kb(uid: int, action: str):
    cur = cur_rule(uid)
    rows = [[Btn(f"{'🟢' if r['active'] else '🔴'} {'⭐ ' if cur and r['_id'] == cur['_id'] else ''}{r['name']}",
                 callback_data=f"pick:{action}:{r['_id']}")] for r in rules_sorted(uid)]
    return Kb(rows)


async def show_rule_picker(m, uid: int, action: str, title: str):
    if not RAM.rules_of(uid):
        return await say(m, "No rules yet. Create one with /add_rule")
    await say(m, title, rule_picker_kb(uid, action))


@command("set_rule")
async def cmd_set_rule(m, u):
    await show_rule_picker(m, u["_id"], "set", "🎯 Select the rule to configure:")


@command("edit_rule")
async def cmd_edit_rule(m, u):
    await show_rule_picker(m, u["_id"], "edit", "✏️ Which rule do you want to rename?")


@command("toggle_rule")
async def cmd_toggle_rule(m, u):
    await show_rule_picker(m, u["_id"], "toggle", "🔀 Tap a rule to turn it ON/OFF:")


@command("delete_rule")
async def cmd_delete_rule(m, u):
    await show_rule_picker(m, u["_id"], "delete", "🗑 Which rule do you want to delete?")


def set_rule_active(uid: int, rule: dict, on: bool):
    if on:
        test = [dict(r, active=True) if r is rule else r for r in RAM.rules_of(uid).values()]
        cyc = LG.find_cycle(test)
        if cyc:
            return False, "Cannot turn ON: forwarding loop " + " -> ".join(map(str, cyc))
    rule["active"] = on
    save_rule(rule)
    return True, ""


@cb("pick")
async def cb_pick(client, q, uid, parts):
    action, rid = parts[1], parts[2]
    rule = RAM.rules_of(uid).get(rid)
    if not rule:
        return await edit(q.message, "Rule not found.")
    if action == "setmenu":
        return await edit(q.message, "🎯 Select the rule to configure:", rule_picker_kb(uid, "set"))
    if action == "set":
        RAM.users[uid]["current_rule"] = rid
        persist_user(uid)
        return await edit(q.message, f"⭐ Current rule: <b>{esc(rule['name'])}</b>",
                          kb([Btn("⚙️ Config", callback_data=f"cfg:{rid}:home")]))
    if action == "edit":
        set_state(uid, "rule_rename", rid=rid)
        return await edit(q.message, f"✏️ Send the new name for <b>{esc(rule['name'])}</b>:")
    if action == "toggle":
        ok, why = set_rule_active(uid, rule, not rule["active"])
        if not ok:
            return await edit(q.message, "⚠️ " + esc(why), rule_picker_kb(uid, "toggle"))
        return await edit(q.message, f"🔀 <b>{esc(rule['name'])}</b> is now {'🟢 ON' if rule['active'] else '🔴 OFF'}\nTap another rule to toggle:",
                          rule_picker_kb(uid, "toggle"))
    if action == "delete":
        return await edit(q.message, f"⚠️ Delete <b>{esc(rule['name'])}</b> and all its settings &amp; mappings?",
                          kb([Btn("🗑 Delete", callback_data=f"rd:{rid}:y"), Btn("✖ Cancel", callback_data=f"rd:{rid}:n")]))


@state("rule_rename")
async def st_rule_rename(m, uid, st):
    rule = RAM.rules_of(uid).get(st["rid"])
    RAM.states.pop(uid, None)
    if not rule:
        return await say(m, "Rule not found.")
    rule["name"] = (m.text or "").strip()[:40] or rule["name"]
    save_rule(rule)
    await say(m, f"✅ Renamed to <b>{esc(rule['name'])}</b>")


@cb("rd")
async def cb_rule_delete(client, q, uid, parts):
    rid, ans = parts[1], parts[2]
    rule = RAM.rules_of(uid).get(rid)
    if ans != "y" or not rule:
        return await edit(q.message, "Cancelled.")
    RAM.rules_of(uid).pop(rid, None)
    RAM.compiled.pop(rid, None)
    RAM.rebuild_index(uid)
    db.delete_doc("rules", rid)
    db.bg(db.col("msg_map").delete_many({"user_id": uid, "rule": rid}))
    if RAM.users[uid].get("current_rule") == rid:
        nxt = rules_sorted(uid)
        RAM.users[uid]["current_rule"] = nxt[0]["_id"] if nxt else ""
        persist_user(uid)
    await edit(q.message, f"🗑 Rule <b>{esc(rule['name'])}</b> deleted.")


@command("current_rule")
async def cmd_current_rule(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    rid = r["_id"]
    await say(m, "⭐ <b>Current rule</b>\n\n" + rule_summary(r),
              kb([Btn("🔁 Switch", callback_data="pick:setmenu:" + rid), Btn("🔀 ON/OFF", callback_data=f"pick:toggle:{rid}")],
                 [Btn("✏️ Rename", callback_data=f"pick:edit:{rid}"), Btn("🗑 Delete", callback_data=f"pick:delete:{rid}")],
                 [Btn("⚙️ Config", callback_data=f"cfg:{rid}:home")]))


# ============================================================================
# 9. C) /config DASHBOARD
# ============================================================================
async def render_cfg(msg, uid: int, rule: dict, view: str, note: str = ""):
    lst = rules_sorted(uid)
    ids = [r["_id"] for r in lst]
    i = ids.index(rule["_id"])
    prv, nxt, rid = lst[i - 1]["_id"], lst[(i + 1) % len(lst)]["_id"], rule["_id"]
    nav = [Btn("◀", callback_data=f"cfg:{prv}:home"), Btn(f"{i + 1}/{len(lst)} • {rule['name'][:14]}", callback_data=f"cfg:{rid}:home"),
           Btn("▶", callback_data=f"cfg:{nxt}:home")]
    back = [Btn("⬅️ Back", callback_data=f"cfg:{rid}:home")]
    pre = (note + "\n\n") if note else ""
    if view == "home":
        running = uid in RAM.forwarding
        text = f"{pre}⚙️ <b>Config dashboard</b>\n\n{rule_summary(rule)}\n\nForwarding: {'▶️ RUNNING' if running else '⏹ STOPPED'}"
        rows = [nav,
                [Btn("📥 Sources", callback_data=f"cfg:{rid}:src"), Btn("📤 Destinations", callback_data=f"cfg:{rid}:dst")],
                [Btn("🔎 Filters", callback_data=f"cfg:{rid}:flt"), Btn("✏️ Transforms", callback_data=f"cfg:{rid}:trf")],
                [Btn("🎛 Toggles", callback_data=f"cfg:{rid}:tg"), Btn("🔴 Rule OFF" if rule["active"] else "🟢 Rule ON", callback_data=f"cfg:{rid}:onoff")],
                [Btn("⏹ Stop forwarding" if running else "▶️ Start forwarding", callback_data=f"cfg:{rid}:fwd")],
                [Btn("🔄 Refresh", callback_data=f"cfg:{rid}:home")]]
    elif view in ("src", "dst"):
        key, nm = ("sources", "src") if view == "src" else ("destinations", "dst")
        items = rule[key]
        body = "\n".join(chat_line(c) for c in items[:40]) or "<i>none yet</i>"
        text = f"{pre}{'📥 Sources' if view == 'src' else '📤 Destinations'} of <b>{esc(rule['name'])}</b> ({len(items)}/{plan_cfg(uid)[key]})\n\n{body}"
        rows = [[Btn("➕ Add", callback_data=f"cfg:{rid}:add{nm}"), Btn("➖ Remove", callback_data=f"cfg:{rid}:rm{nm}")], back]
    elif view == "flt":
        text = (f"{pre}🔎 <b>Filters</b> — <b>{esc(rule['name'])}</b>\n\n"
                f"⛔ Blacklist ({len(rule['blacklist'])}): <code>{esc(', '.join(rule['blacklist'][:20])) or '-'}</code>\n"
                f"✅ Whitelist ({len(rule['whitelist'])}): <code>{esc(', '.join(rule['whitelist'][:20])) or '-'}</code>\n"
                f"Mode: <code>{rule['mode']}</code>\n\nChange with /blacklist_keywords /whitelist_keywords /set_options")
        rows = [back]
    elif view == "trf":
        text = (f"{pre}✏️ <b>Transforms</b> — <b>{esc(rule['name'])}</b>\n\n"
                f"Remove links {yn(rule['remove_links'])} • Remove @username {yn(rule['remove_username'])}\n"
                f"Replace links: {len(rule['replace_links'])} • Replace text: {len(rule['replace_pairs'])} • Trim: {len(rule['trim'])}\n"
                f"Replace-all: {yn(rule['replace_all'])} • Convert channel: <code>{esc(rule['convert_channel']) or '-'}</code>\n"
                f"Mono {yn(rule['mono'])} • Header {yn(rule['header'])} • Footer {yn(rule['footer'])}\n\n"
                "/remove_links /replace_link /convert_channellink /remove_username\n/replace_text /trim_text /mono_text /header /footer")
        rows = [back]
    else:  # toggles
        text = f"{pre}🎛 <b>Toggles</b> — <b>{esc(rule['name'])}</b>\nTap to switch."
        btns = [Btn(f"{yn(rule[f])} {label}", callback_data=f"cfg:{rid}:t:{f}") for f, label, _fl in TOGGLES]
        rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
        rows.append([Btn(f"📨 Mode: {rule['mode']}", callback_data=f"cfg:{rid}:mode")])
        rows.append(back)
    await edit(msg, text, Kb(rows))


@cb("cfg")
async def cb_cfg(client, q, uid, parts):
    rid, view = parts[1], parts[2]
    rule = RAM.rules_of(uid).get(rid)
    if not rule:
        return await edit(q.message, "Rule not found. Use /rules")
    if RAM.users[uid].get("current_rule") != rid:
        RAM.users[uid]["current_rule"] = rid
        persist_user(uid)
    note = ""
    if view == "t":
        field = parts[3]
        flag = next((fl for f, _l, fl in TOGGLES if f == field), None)
        if flag and not plan_cfg(uid).get(flag):
            note = locked_text(uid, flag)
        else:
            rule[field] = not rule[field]
            save_rule(rule)
        view = "tg"
    elif view == "mode":
        order = ["all", "media", "text"]
        rule["mode"] = order[(order.index(rule["mode"]) + 1) % 3]
        save_rule(rule)
        view = "tg"
    elif view == "onoff":
        ok, why = set_rule_active(uid, rule, not rule["active"])
        note = "" if ok else "⚠️ " + esc(why)
        view = "home"
    elif view == "fwd":
        if uid in RAM.forwarding:
            note = await stop_forwarding_core(uid)
        else:
            note = await start_forwarding_core(uid)
        view = "home"
    elif view in ("addsrc", "adddst", "rmsrc", "rmdst"):
        role = {"addsrc": "source", "adddst": "destination", "rmsrc": "rm_source", "rmdst": "rm_destination"}[view]
        return await open_picker(q.message, uid, role, rid, edit_msg=True)
    await render_cfg(q.message, uid, rule, view, note)


@command("config")
async def cmd_config(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    sent = await say(m, "⚙️ Loading…")
    await render_cfg(sent, u["_id"], r, "home")


# ============================================================================
# 9. D) SOURCES & DESTINATIONS (interactive picker, pinned chats first)
# ============================================================================
async def list_dialogs(client, limit: int = 250) -> list:
    pinned = []
    try:
        r = await client.invoke(raw.functions.messages.GetPinnedDialogs(folder_id=0))
        pinned = [pyro_utils.get_peer_id(d.peer) for d in r.dialogs]
    except Exception as e:
        log.debug("pinned dialogs failed: %s", e)
    seen = {}
    async for d in client.get_dialogs(limit=limit):
        c = d.chat
        if c.type == enums.ChatType.BOT:
            continue
        title = c.title or " ".join(x for x in (c.first_name, c.last_name) if x) or str(c.id)
        seen[c.id] = {"id": c.id, "title": title[:40], "type": c.type.name.lower(), "pinned": c.id in pinned}
    return [seen[i] for i in pinned if i in seen] + [v for k, v in seen.items() if k not in pinned]


def render_picker(st: dict):
    items, page, sel = st["items"], st["page"], st["sel"]
    pages = max(1, (len(items) + PAGE - 1) // PAGE)
    rows = []
    for i in range(page * PAGE, min(len(items), (page + 1) * PAGE)):
        c = items[i]
        mark = "✅" if i in sel else "⬜"
        rows.append([Btn(f"{mark} {'📌' if c.get('pinned') else ICON.get(c['type'], '💬')} {c['title']}", callback_data=f"pk:t:{i}")])
    nav = []
    if page > 0:
        nav.append(Btn("◀", callback_data=f"pk:p:{page - 1}"))
    nav.append(Btn(f"{page + 1}/{pages}", callback_data=f"pk:p:{page}"))
    if page < pages - 1:
        nav.append(Btn("▶", callback_data=f"pk:p:{page + 1}"))
    rows.append(nav)
    rows.append([Btn(f"✔ Done ({len(sel)})", callback_data="pk:d"), Btn("✖ Cancel", callback_data="pk:c")])
    title = {"source": "📥 Select <b>sources</b>", "destination": "📤 Select <b>destinations</b>",
             "rm_source": "➖ Select sources to <b>remove</b>", "rm_destination": "➖ Select destinations to <b>remove</b>"}[st["role"]]
    hint = "\n📌 pinned chats first • you can also send <code>@username</code>, a t.me link or a chat ID to add it manually" if not st["role"].startswith("rm_") else ""
    return f"{title}\nTap to select, then press Done.{hint}", Kb(rows)


async def open_picker(msg, uid: int, role: str, rid: str, edit_msg: bool = False):
    rule = RAM.rules_of(uid).get(rid)
    if not rule:
        return await edit(msg, "Rule not found.")
    if role.startswith("rm_"):
        items = [dict(x, pinned=False) for x in rule["sources" if role == "rm_source" else "destinations"]]
        if not items:
            return await edit(msg, "Nothing to remove.") if edit_msg else await say(msg, "Nothing to remove.")
    else:
        client = await get_client(uid)
        if not client:
            return await say(msg, "⚠️ Please /login first.")
        items = await list_dialogs(client)
    st = set_state(uid, "pick", role=role, rid=rid, items=items, sel=set(), page=0)
    text, markup = render_picker(st)
    if edit_msg:
        await edit(msg, text, markup)
        st["msg"] = msg
    else:
        st["msg"] = await say(msg, text, markup)


@cb("pk")
async def cb_pick_chat(client, q, uid, parts):
    st = RAM.states.get(uid)
    if not st or st["kind"] != "pick":
        return await edit(q.message, "⌛ Selection expired. Run the command again.")
    st["msg"], st["t"] = q.message, time.time()
    act = parts[1]
    if act == "t":
        i = int(parts[2])
        st["sel"].symmetric_difference_update({i})
    elif act == "p":
        st["page"] = int(parts[2])
    elif act == "c":
        RAM.states.pop(uid, None)
        return await edit(q.message, "Cancelled.")
    elif act == "d":
        RAM.states.pop(uid, None)
        return await edit(q.message, await picker_done(uid, st))
    text, markup = render_picker(st)
    await edit(q.message, text, markup)


async def picker_done(uid: int, st: dict) -> str:
    rule = RAM.rules_of(uid).get(st["rid"])
    if not rule:
        return "Rule not found."
    chosen = [st["items"][i] for i in sorted(st["sel"])]
    if not chosen:
        return "Nothing selected."
    role = st["role"]
    if role.startswith("rm_"):
        key = "sources" if role == "rm_source" else "destinations"
        ids = {c["id"] for c in chosen}
        before = len(rule[key])
        rule[key] = [x for x in rule[key] if x["id"] not in ids]
        save_rule(rule)
        return f"🗑 Removed {before - len(rule[key])} {key} from <b>{esc(rule['name'])}</b>."
    key = "sources" if role == "source" else "destinations"
    limit = plan_cfg(uid)[key]
    have = {x["id"] for x in rule[key]}
    added, notes = [], []
    for c in chosen:
        if c["id"] in have:
            continue
        if len(rule[key]) >= limit:
            notes.append(f"🔒 {esc(c['title'])}: plan limit {limit} reached")
            continue
        if role == "source":
            edges = [(c["id"], d["id"]) for d in rule["destinations"]]
        else:
            edges = [(s["id"], c["id"]) for s in rule["sources"]]
        ok, why = LG.check_new_edges(RAM.rules_of(uid).values(), edges) if edges else (True, "")
        if not ok:
            notes.append(f"🔁 {esc(c['title'])}: {esc(why)}")
            continue
        rule[key].append({"id": c["id"], "title": c["title"], "type": c["type"]})
        added.append(c)
    save_rule(rule)
    out = f"✅ Added {len(added)} {key} to <b>{esc(rule['name'])}</b>:\n" + "\n".join(chat_line(c) for c in added) if added else "ℹ️ Nothing new was added."
    if notes:
        out += "\n\n" + "\n".join(notes)
    return out


@state("pick")
async def st_pick_manual(m, uid, st):
    if st["role"].startswith("rm_"):
        return
    ref = (m.text or "").strip()
    mm = re.search(r"(?:t\.me/|telegram\.me/)(?:c/)?(\+?[A-Za-z0-9_\-]+)", ref)
    ref = mm.group(1) if mm else ref.lstrip("@")
    if re.fullmatch(r"-?\d+", ref):
        ref = int(ref)
        if ref > 0 and mm and mm.group(0).startswith(("t.me/c/", "telegram.me/c/")):
            ref = int("-100" + str(ref))
    client = await get_client(uid)
    try:
        c = await client.get_chat(ref)
    except Exception as e:
        return await say(m, f"❌ Cannot access that chat: <code>{esc(str(e)[:120])}</code>")
    title = c.title or " ".join(x for x in (c.first_name, c.last_name) if x) or str(c.id)
    item = {"id": c.id, "title": title[:40], "type": c.type.name.lower(), "pinned": False}
    ids = [x["id"] for x in st["items"]]
    if c.id in ids:
        idx = ids.index(c.id)
    else:
        st["items"].insert(0, item)
        st["sel"] = {i + 1 for i in st["sel"]}
        idx = 0
    st["sel"].add(idx)
    st["page"] = 0
    text, markup = render_picker(st)
    await edit(st.get("msg"), text, markup)
    await say(m, f"➕ Selected <b>{esc(title)}</b>. Press ✔ Done when ready.")


@command("source", login=True)
async def cmd_source(m, u):
    r = await need_rule(m, u["_id"])
    if r:
        await open_picker(m, u["_id"], "source", r["_id"])


@command("destination", login=True)
async def cmd_destination(m, u):
    r = await need_rule(m, u["_id"])
    if r:
        await open_picker(m, u["_id"], "destination", r["_id"])


@command("remove_source")
async def cmd_remove_source(m, u):
    r = await need_rule(m, u["_id"])
    if r:
        await open_picker(m, u["_id"], "rm_source", r["_id"])


@command("remove_destination")
async def cmd_remove_destination(m, u):
    r = await need_rule(m, u["_id"])
    if r:
        await open_picker(m, u["_id"], "rm_destination", r["_id"])


# ============================================================================
# 9. E) FORWARDING EXECUTION, MODES, DELAY, OLD MESSAGES, SYNC
# ============================================================================
async def validate_start(uid: int) -> list:
    u, problems = RAM.users[uid], []
    if not u.get("session"):
        problems.append("Not logged in → /login")
    if not await joined(uid):
        problems.append("Required channel not joined → /check_join")
    rules = rules_sorted(uid)
    active = [r for r in rules if r["active"]]
    if not active:
        problems.append("No active rule → /add_rule or /toggle_rule")
    elif not any(r["sources"] and r["destinations"] for r in active):
        problems.append("Active rules need at least 1 source and 1 destination")
    problems += ["Plan limit: " + x for x in compliance(uid)]
    if problems and any(x.startswith("Plan limit") for x in problems):
        problems.append("Run /fix_limits to auto-fix plan limits")
    return problems


async def start_forwarding_core(uid: int) -> str:
    problems = await validate_start(uid)
    if problems:
        return "❌ <b>Cannot start forwarding</b>\n" + "\n".join("• " + esc(p) for p in problems)
    try:
        await get_client(uid)
    except Exception as e:
        return f"❌ Could not start your session: {esc(str(e)[:150])}"
    RAM.forwarding.add(uid)
    RAM.users[uid]["forwarding"] = True
    persist_user(uid)
    return "▶️ <b>Forwarding started.</b> New messages from your sources are now forwarded in real time."


async def stop_forwarding_core(uid: int) -> str:
    RAM.forwarding.discard(uid)
    RAM.users[uid]["forwarding"] = False
    persist_user(uid)
    return "⏹ <b>Forwarding stopped.</b>"


@command("start_forwarding", login=True)
async def cmd_start_forwarding(m, u):
    await say(m, await start_forwarding_core(u["_id"]))


@command("stop_forwarding")
async def cmd_stop_forwarding(m, u):
    await say(m, await stop_forwarding_core(u["_id"]))


@command("set_options")
async def cmd_set_options(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    rid = r["_id"]
    await say(m, f"📨 <b>Forwarding mode</b> for <b>{esc(r['name'])}</b>\nCurrent: <code>{r['mode']}</code>",
              kb([Btn(("✅ " if r["mode"] == "media" else "") + "🖼 Forward media only", callback_data=f"opt:{rid}:media")],
                 [Btn(("✅ " if r["mode"] == "text" else "") + "📝 Forward text only", callback_data=f"opt:{rid}:text")],
                 [Btn(("✅ " if r["mode"] == "all" else "") + "📦 Forward all messages", callback_data=f"opt:{rid}:all")]))


@cb("opt")
async def cb_opt(client, q, uid, parts):
    rule = RAM.rules_of(uid).get(parts[1])
    if not rule or parts[2] not in ("media", "text", "all"):
        return
    rule["mode"] = parts[2]
    save_rule(rule)
    await edit(q.message, f"✅ Mode set to <code>{rule['mode']}</code> for <b>{esc(rule['name'])}</b>")


def parse_delay(s: str):
    s = s.strip().lower()
    if s in ("clear", "off", "none"):
        return 0
    mm = re.fullmatch(r"(\d+)\s*([smh]?)", s)
    if not mm:
        return None
    v = int(mm.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[mm.group(2)]
    return v if 0 <= v <= 3600 else None


async def apply_delay(m, rule, text):
    v = parse_delay(text)
    if v is None:
        return await say(m, "❌ Use a number of seconds from 0 to 3600 (or <code>5m</code>, <code>1h</code>, <code>clear</code>).")
    rule["delay"] = v
    save_rule(rule)
    await say(m, f"⏱ Delay for <b>{esc(rule['name'])}</b>: {'cleared (instant)' if v == 0 else str(v) + 's'}")


@command("delay")
async def cmd_delay(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    if args_of(m):
        return await apply_delay(m, r, args_of(m))
    set_state(u["_id"], "delay", rid=r["_id"])
    await say(m, f"⏱ Current delay: <b>{r['delay']}s</b>\nSend seconds <code>0</code>-<code>3600</code>:\n"
                 "<code>0</code> instant • <code>60</code> 1 min • <code>300</code> 5 min • <code>1800</code> 30 min • "
                 "<code>3600</code> 1 hr • <code>clear</code> to remove")


@state("delay")
async def st_delay(m, uid, st):
    rule = RAM.rules_of(uid).get(st["rid"])
    RAM.states.pop(uid, None)
    if rule:
        await apply_delay(m, rule, m.text or "")


def register_toggle(name: str, field: str, label: str, flag=None, note: str = ""):
    @command(name, flag=flag)
    async def _toggle(m, u):
        r = await need_rule(m, u["_id"])
        if not r:
            return
        a = args_of(m).lower()
        val = (a in ("on", "1", "true", "yes")) if a in ("on", "off", "1", "0", "true", "false", "yes", "no") else not r[field]
        r[field] = val
        save_rule(r)
        await say(m, f"{label}: <b>{'ON ✅' if val else 'OFF ❌'}</b> for rule <b>{esc(r['name'])}</b>{note if val else ''}")


register_toggle("url_preview", "url_preview", "🔗 Link preview", note="")
register_toggle("remove_links", "remove_links", "🚫 Remove links",
                note="\nURLs, t.me links and emails are removed; @mentions and formatting are kept.")
register_toggle("remove_username", "remove_username", "🚫 Remove @username")
register_toggle("case_sensitive", "case_sensitive", "Aa Case-sensitive matching",
                note="\nApplies to keyword filters, replace_text and trim_text. Prefix a pattern with <code>re:</code> for regex.")
register_toggle("dedup", "dedup", "♻️ Duplicate filter",
                note="\nIdentical messages re-posted within an hour are skipped.")
register_toggle("msg_sync", "msg_sync", "🔁 Message sync", flag="sync",
                note="\nEdits and deletions in the source are mirrored to destinations (transforms re-applied).")


# ---------------------------------------------------------------- /forward_old
@command("forward_old", login=True, flag="old")
async def cmd_forward_old(m, u):
    uid = u["_id"]
    r = await need_rule(m, uid)
    if not r:
        return
    if not r["sources"] or not r["destinations"]:
        return await say(m, "⚠️ Add at least one source and one destination first.")
    if uid in RAM.old_jobs:
        return await say(m, "⏳ An old-message job is already running.",
                         kb([Btn("🛑 Stop it", callback_data="fo:x:stop")]))
    rid = r["_id"]
    await say(m, f"📦 <b>Forward old messages</b> — rule <b>{esc(r['name'])}</b>\nHow many messages from each source?",
              kb([Btn("Last 10", callback_data=f"fo:{rid}:10"), Btn("Last 50", callback_data=f"fo:{rid}:50"),
                  Btn("Last 100", callback_data=f"fo:{rid}:100")],
                 [Btn("ALL messages", callback_data=f"fo:{rid}:all")],
                 [Btn("🔢 Custom number", callback_data=f"fo:{rid}:custom"), Btn("📐 ID range", callback_data=f"fo:{rid}:range")]))


@cb("fo")
async def cb_forward_old(client, q, uid, parts):
    rid, act = parts[1], parts[2]
    if act == "stop":
        job = RAM.old_jobs.get(uid)
        if job:
            job["stop"].set()
        return await edit(q.message, "🛑 Stopping…")
    rule = RAM.rules_of(uid).get(rid)
    if not rule or not plan_cfg(uid)["old"]:
        return await edit(q.message, locked_text(uid, "old"))
    if act == "custom":
        set_state(uid, "old_custom", rid=rid)
        return await edit(q.message, "🔢 Send how many latest messages to copy (1–10000):")
    if act == "range":
        set_state(uid, "old_range", rid=rid)
        return await edit(q.message, "📐 Send a message ID range like <code>1-1000</code>:")
    if act == "all":
        return await start_old_job(uid, rid, "all", None, q.message)
    await start_old_job(uid, rid, "last", int(act), q.message)


@state("old_custom")
async def st_old_custom(m, uid, st):
    RAM.states.pop(uid, None)
    mm = re.fullmatch(r"\d{1,5}", (m.text or "").strip())
    if not mm or not 1 <= int(mm.group(0)) <= 10000:
        return await say(m, "❌ Send a number between 1 and 10000. Run /forward_old again.")
    await start_old_job(uid, st["rid"], "last", int(mm.group(0)), await say(m, "Starting…"))


@state("old_range")
async def st_old_range(m, uid, st):
    RAM.states.pop(uid, None)
    mm = re.fullmatch(r"(\d+)\s*-\s*(\d+)", (m.text or "").strip())
    if not mm or int(mm.group(1)) > int(mm.group(2)) or int(mm.group(1)) < 1:
        return await say(m, "❌ Use the format <code>1-1000</code>. Run /forward_old again.")
    await start_old_job(uid, st["rid"], "range", (int(mm.group(1)), int(mm.group(2))), await say(m, "Starting…"))


async def start_old_job(uid, rid, mode, arg, status_msg):
    if uid in RAM.old_jobs:
        return await edit(status_msg, "⏳ A job is already running.")
    RAM.old_jobs[uid] = {"stop": asyncio.Event()}
    await edit(status_msg, "🚚 Starting old-message copy…", kb([Btn("🛑 Stop", callback_data="fo:x:stop")]))
    spawn(old_job(uid, rid, mode, arg, status_msg))


async def last_msg_id(client, chat_id) -> int:
    async for x in client.get_chat_history(chat_id, limit=1):
        return x.id
    return 0


async def get_msgs(client, chat_id, ids):
    for _ in range(5):
        try:
            return await client.get_messages(chat_id, ids)
        except FloodWait as e:
            await asyncio.sleep(e.value + 1)
    return []


async def old_job(uid, rid, mode, arg, status):
    stop = RAM.old_jobs[uid]["stop"]
    st = {"scanned": 0, "sent": 0, "skipped": 0}
    last_ui, reason = 0.0, "✅ Finished"
    try:
        client = await get_client(uid)
        rule = RAM.rules_of(uid).get(rid)
        for src in list(rule["sources"]):
            cid = src["id"]
            if mode == "last":
                ids = [x.id async for x in client.get_chat_history(cid, limit=arg)]
                ids.reverse()
                chunks = (ids[i:i + 100] for i in range(0, len(ids), 100))
            else:
                latest = await last_msg_id(client, cid)
                a, b = (1, latest) if mode == "all" else (arg[0], min(arg[1], latest))
                chunks = (list(range(s, min(s + 100, b + 1))) for s in range(a, b + 1, 100))
            groups = set()
            for chunk in chunks:
                if stop.is_set():
                    break
                for mm in await get_msgs(client, cid, chunk):
                    if stop.is_set():
                        break
                    if mm.empty or getattr(mm, "service", None):
                        continue
                    st["scanned"] += 1
                    grp = [mm]
                    if mm.media_group_id:
                        if mm.media_group_id in groups:
                            continue
                        groups.add(mm.media_group_id)
                        try:
                            grp = await client.get_media_group(cid, mm.id)
                        except Exception:
                            grp = [mm]
                    res = await process(client, uid, rule, grp, old=True)
                    st["sent" if res == "sent" else "skipped"] += 1
                    if res == "limit":
                        reason = "⏸ Stopped: daily limit reached"
                        stop.set()
                    if time.time() - last_ui > 6:
                        last_ui = time.time()
                        await edit(status, f"🚚 Copying…\nScanned {st['scanned']} • Sent {st['sent']} • Skipped {st['skipped']}",
                                   kb([Btn("🛑 Stop", callback_data="fo:x:stop")]))
        if stop.is_set() and reason == "✅ Finished":
            reason = "🛑 Stopped"
    except Exception as e:
        reason = f"❌ Failed: {esc(str(e)[:150])}"
    finally:
        RAM.old_jobs.pop(uid, None)
    await edit(status, f"{reason}\nScanned {st['scanned']} • Sent {st['sent']} • Skipped {st['skipped']}")


# ============================================================================
# 9. F) KEYWORD FILTERS  (blacklist evaluated FIRST, whitelist SECOND)
# ============================================================================
def parse_list(text: str) -> list:
    seen, out = set(), []
    for x in re.split(r"[,\n]+", text):
        x = x.strip()
        if x and x.lower() not in seen:
            seen.add(x.lower())
            out.append(x)
    return out[:MAX_LIST_ITEMS]


def register_kw(name: str, field: str, title: str, example: str, note: str):
    async def apply(m, rule, text):
        if text.strip().lower() == "clear":
            rule[field] = []
            save_rule(rule)
            return await say(m, f"🧹 {title} cleared for <b>{esc(rule['name'])}</b>.")
        rule[field] = parse_list(text)
        save_rule(rule)
        await say(m, f"✅ {title} ({len(rule[field])}): <code>{esc(', '.join(rule[field])[:500])}</code>")

    @command(name)
    async def _h(m, u):
        r = await need_rule(m, u["_id"])
        if not r:
            return
        if args_of(m):
            return await apply(m, r, args_of(m))
        set_state(u["_id"], "kw_" + field, rid=r["_id"])
        cur = ", ".join(r[field]) or "-"
        await say(m, f"{title} for <b>{esc(r['name'])}</b>\nCurrent: <code>{esc(cur[:400])}</code>\n\n"
                     f"Send comma-separated keywords/phrases, e.g. <code>{example}</code>\n{note}\n"
                     "Prefix with <code>re:</code> for regex • send <code>clear</code> to remove all.")

    @state("kw_" + field)
    async def _s(m, uid, st):
        rule = RAM.rules_of(uid).get(st["rid"])
        RAM.states.pop(uid, None)
        if rule:
            await apply(m, rule, m.text or "")


register_kw("blacklist_keywords", "blacklist", "⛔ Blacklist", "SPAM, ADVERT, BLOCK",
            "Checked FIRST: a message containing any of these is blocked.")
register_kw("whitelist_keywords", "whitelist", "✅ Whitelist", "HELLO, WORLD, EXAMPLE",
            "Checked SECOND: if set, a message must contain at least one of these.")


# ============================================================================
# 9. G) TEXT & LINK TRANSFORMATIONS
# ============================================================================
LM = {
    "replace_link": {"field": "replace_links", "title": "🔗 Replace links", "kind": "pair",
                     "fmt": "old_link -> new_link", "ex": "t.me/oldchannel -> t.me/mychannel"},
    "replace_text": {"field": "replace_pairs", "title": "🔁 Replace text", "kind": "pair",
                     "fmt": "original -> replacement  (use re: prefix for regex)", "ex": "hello -> hi, world -> earth"},
    "trim_text": {"field": "trim", "title": "✂️ Trim text", "kind": "trim",
                  "fmt": "word:term  or  text:phrase", "ex": "word:spam\ntext:join now"},
}


def lm_ingest(rule: dict, kind: str, text: str) -> str:
    cfg, lst = LM[kind], rule[LM[kind]["field"]]
    added = dup = bad = 0
    if cfg["kind"] == "pair":
        keys = {p[0].lower() for p in lst}
        segs = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                segs += re.split(r",\s*(?=[^,]*->)", line) if line.count("->") > 1 else [line]
        for seg in segs:
            old, sep, new = seg.partition("->")
            old, new = old.strip(), new.strip()
            if not sep or not old or (kind == "replace_link" and not new) or len(lst) >= MAX_LIST_ITEMS:
                bad += 1
            elif old.lower() in keys:
                dup += 1
            else:
                lst.append([old, new])
                keys.add(old.lower())
                added += 1
    else:
        keys = {x.lower() for x in lst}
        for seg in re.split(r"[\n,]+", text):
            seg = seg.strip()
            if not seg:
                continue
            k, _, v = seg.partition(":")
            item = f"{k.strip().lower()}:{v.strip()}"
            if k.strip().lower() not in ("word", "text") or not v.strip() or len(lst) >= MAX_LIST_ITEMS:
                bad += 1
            elif item.lower() in keys:
                dup += 1
            else:
                lst.append(item)
                keys.add(item.lower())
                added += 1
    save_rule(rule)
    return f"✅ Added {added} • duplicates skipped {dup} • invalid {bad}  (total {len(lst)})"


def lm_menu(uid: int, kind: str):
    r, cfg = cur_rule(uid), LM[kind]
    text = (f"{cfg['title']} — rule <b>{esc(r['name'])}</b>\nEntries: {len(r[cfg['field']])}\n"
            f"Format: <code>{esc(cfg['fmt'])}</code>")
    rows = [[Btn("➕ Add", callback_data=f"lm:{kind}:add"), Btn("📄 Bulk / file", callback_data=f"lm:{kind}:bulk")],
            [Btn("📋 List / remove", callback_data=f"lm:{kind}:list:0"), Btn("🧹 Clear all", callback_data=f"lm:{kind}:clear")]]
    if kind == "replace_text":
        text += f"\nReplace-ALL text: {yn(r['replace_all'])}"
        rows.insert(1, [Btn("🔄 Set replace-ALL text", callback_data="lm:replace_text:all"),
                        Btn("❌ Remove replace-ALL", callback_data="lm:replace_text:allclear")])
    return text, Kb(rows)


def register_lm(kind: str):
    @command(kind, flag="transforms")
    async def _h(m, u):
        r = await need_rule(m, u["_id"])
        if not r:
            return
        if args_of(m):
            return await say(m, lm_ingest(r, kind, args_of(m)))
        text, markup = lm_menu(u["_id"], kind)
        await say(m, text, markup)


for _k in LM:
    register_lm(_k)


@cb("lm")
async def cb_lm(client, q, uid, parts):
    kind, act = parts[1], parts[2]
    r, cfg = cur_rule(uid), LM.get(kind)
    if not r or not cfg or not plan_cfg(uid)["transforms"]:
        return await edit(q.message, locked_text(uid, "transforms") if r else "No rule selected.")
    field = cfg["field"]
    if act == "menu":
        t, k = lm_menu(uid, kind)
        return await edit(q.message, t, k)
    if act in ("add", "bulk"):
        set_state(uid, "lm_add", lm=kind, rid=r["_id"])
        extra = "\nYou can send many lines at once, or upload a <b>.txt</b> file." if act == "bulk" else ""
        return await edit(q.message, f"{cfg['title']}\nSend entries in this format:\n<code>{esc(cfg['ex'])}</code>{extra}")
    if act == "clear":
        r[field] = []
        save_rule(r)
        t, k = lm_menu(uid, kind)
        return await edit(q.message, "🧹 Cleared.\n\n" + t, k)
    if act == "all":
        set_state(uid, "replace_all", rid=r["_id"])
        return await edit(q.message, "🔄 Send the fixed text/caption that will REPLACE every message's text (formatting is kept).")
    if act == "allclear":
        r["replace_all"] = None
        save_rule(r)
        t, k = lm_menu(uid, kind)
        return await edit(q.message, "❌ Replace-ALL removed.\n\n" + t, k)
    if act == "del":
        idx, page = int(parts[3]), int(parts[4])
        if 0 <= idx < len(r[field]):
            r[field].pop(idx)
            save_rule(r)
        parts = ["lm", kind, "list", str(page)]
        act = "list"
    if act == "list":
        page, items = int(parts[3]), r[field]
        pages = max(1, (len(items) + PAGE - 1) // PAGE)
        page = min(page, pages - 1)
        rows, lines = [], []
        for i in range(page * PAGE, min(len(items), (page + 1) * PAGE)):
            it = items[i]
            label = f"{it[0]} → {it[1]}" if isinstance(it, list) else it
            lines.append(f"{i + 1}. <code>{esc(label[:80])}</code>")
            rows.append([Btn(f"🗑 {i + 1}. {label[:28]}", callback_data=f"lm:{kind}:del:{i}:{page}")])
        nav = []
        if page > 0:
            nav.append(Btn("◀", callback_data=f"lm:{kind}:list:{page - 1}"))
        nav.append(Btn(f"{page + 1}/{pages}", callback_data=f"lm:{kind}:list:{page}"))
        if page < pages - 1:
            nav.append(Btn("▶", callback_data=f"lm:{kind}:list:{page + 1}"))
        rows += [nav, [Btn("⬅️ Back", callback_data=f"lm:{kind}:menu")]]
        await edit(q.message, f"{cfg['title']} — {len(items)} entries\n\n" + ("\n".join(lines) or "<i>empty</i>"), Kb(rows))


@state("lm_add")
async def st_lm_add(m, uid, st):
    rule = RAM.rules_of(uid).get(st["rid"])
    RAM.states.pop(uid, None)
    if not rule:
        return
    text = m.text or ""
    if m.document:
        if (m.document.file_size or 0) > 200_000:
            return await say(m, "❌ File too large (max 200 KB).")
        f = await m.download(in_memory=True)
        text = f.getvalue().decode("utf-8", "ignore")
    await say(m, lm_ingest(rule, st["lm"], text))


@state("replace_all")
async def st_replace_all(m, uid, st):
    rule = RAM.rules_of(uid).get(st["rid"])
    RAM.states.pop(uid, None)
    if not rule or not m.text:
        return
    rt = E.RichText.from_message(m)
    rule["replace_all"] = {"text": rt.text, "ents": E.serialize(rt.entities)}
    save_rule(rule)
    await say(m, "✅ Replace-ALL text saved. Every forwarded message/caption will use it.")


# ---------------------------------------------------------- convert channel
CONVERT_RE = re.compile(r"^(@?[A-Za-z][A-Za-z0-9_]{3,31}|(?:https?://)?(?:t|telegram)\.me/\S+)$")


async def apply_convert(m, rule, text):
    t = text.strip()
    if t.lower() in ("clear", "off", "none"):
        rule["convert_channel"] = ""
        save_rule(rule)
        return await say(m, "🧹 Channel-link conversion disabled.")
    if not CONVERT_RE.match(t):
        return await say(m, "❌ Send <code>@yourchannel</code> or <code>https://t.me/yourchannel</code>")
    rule["convert_channel"] = t
    save_rule(rule)
    await say(m, f"✅ Other channels' links / @usernames will be converted to <code>{esc(t)}</code>")


@command("convert_channellink", flag="transforms")
async def cmd_convert(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    if args_of(m):
        return await apply_convert(m, r, args_of(m))
    set_state(u["_id"], "convert", rid=r["_id"])
    await say(m, f"🔀 Current: <code>{esc(r['convert_channel']) or 'OFF'}</code>\nSend your channel (<code>@mychannel</code> or "
                 "<code>https://t.me/mychannel</code>) or <code>clear</code> to disable.\n"
                 "Links like <code>t.me/other/123</code>, <code>t.me/competitor</code> and other @usernames become yours (bots are skipped).")


@state("convert")
async def st_convert(m, uid, st):
    rule = RAM.rules_of(uid).get(st["rid"])
    RAM.states.pop(uid, None)
    if rule:
        await apply_convert(m, rule, m.text or "")


# ---------------------------------------------------------------- mono text
def mono_menu(r):
    return (f"🔤 <b>Mono text</b> — <b>{esc(r['name'])}</b>\nWrap long codes/tokens/hashes (e.g. <code>A9F4C1XXXXXXXXXX7B3E902D4F6A</code>) in monospace.",
            kb([Btn(f"{yn(r['mono'])} Auto monospace", callback_data="mn:mono")],
               [Btn(f"{yn(r['only_mono'])} Only mono (forward only messages with code/mono)", callback_data="mn:only_mono")]))


@command("mono_text", flag="transforms")
async def cmd_mono(m, u):
    r = await need_rule(m, u["_id"])
    if r:
        t, k = mono_menu(r)
        await say(m, t, k)


@cb("mn")
async def cb_mono(client, q, uid, parts):
    r = cur_rule(uid)
    if not r or parts[1] not in ("mono", "only_mono") or not plan_cfg(uid)["transforms"]:
        return
    r[parts[1]] = not r[parts[1]]
    save_rule(r)
    t, k = mono_menu(r)
    await edit(q.message, t, k)


# ------------------------------------------------------------ header/footer
def register_hf(name: str, field: str, icon: str):
    async def store(m, rule, rt):
        rule[field] = {"text": rt.text, "ents": E.serialize(rt.entities)}
        save_rule(rule)
        await say(m, f"✅ {name.capitalize()} saved for <b>{esc(rule['name'])}</b> (formatting kept).")

    @command(name, flag="transforms")
    async def _h(m, u):
        r = await need_rule(m, u["_id"])
        if not r:
            return
        parts = (m.text or "").split(None, 1)
        if len(parts) > 1:
            tail = parts[1]
            if tail.strip().lower() in ("remove", "clear", "off"):
                r[field] = None
                save_rule(r)
                return await say(m, f"🧹 {name.capitalize()} removed.")
            rt = E.cut_prefix(E.RichText.from_message(m), len(m.text) - len(tail))
            return await store(m, r, rt)
        cur = r[field]
        await say(m, f"{icon} <b>{name.capitalize()}</b> for <b>{esc(r['name'])}</b>: {'set ✅' if cur else 'not set'}",
                  kb([Btn("✏️ Set / edit", callback_data=f"hf:{field}:set"), Btn("🗑 Remove", callback_data=f"hf:{field}:rm")]))
        if cur:
            try:
                await bot.send_message(u["_id"], cur["text"], entities=E.deserialize(cur["ents"]), parse_mode=enums.ParseMode.DISABLED)
            except Exception:
                pass

    @state("hf_" + field)
    async def _s(m, uid, st):
        rule = RAM.rules_of(uid).get(st["rid"])
        RAM.states.pop(uid, None)
        if rule and m.text:
            await store(m, rule, E.RichText.from_message(m))


register_hf("header", "header", "⬆️")
register_hf("footer", "footer", "⬇️")


@cb("hf")
async def cb_hf(client, q, uid, parts):
    field, act = parts[1], parts[2]
    r = cur_rule(uid)
    if not r or field not in ("header", "footer") or not plan_cfg(uid)["transforms"]:
        return
    if act == "rm":
        r[field] = None
        save_rule(r)
        return await edit(q.message, f"🧹 {field.capitalize()} removed.")
    set_state(uid, "hf_" + field, rid=r["_id"])
    await edit(q.message, f"✏️ Send the {field} text now. Bold/italic/links/custom emojis you apply in Telegram are preserved.")


# -------------------------------------------------------------- quiet hours
def parse_hm(s: str):
    mm = re.fullmatch(r"(\d{1,2}):(\d{2})", s)
    if not mm or int(mm.group(1)) > 23 or int(mm.group(2)) > 59:
        return None
    return int(mm.group(1)) * 60 + int(mm.group(2))


def parse_tz(s: str):
    mm = re.fullmatch(r"([+-])(\d{1,2})(?::?(\d{2}))?", s)
    if not mm:
        return None
    v = int(mm.group(2)) * 60 + int(mm.group(3) or 0)
    return -v if mm.group(1) == "-" else v


@command("quiet_hours")
async def cmd_quiet(m, u):
    r = await need_rule(m, u["_id"])
    if not r:
        return
    a = args_of(m).split()
    if not a:
        q = r["quiet"]
        cur = "OFF" if not q else f"{q['mode']} {q['start'] // 60:02d}:{q['start'] % 60:02d}-{q['end'] // 60:02d}:{q['end'] % 60:02d} (UTC{q['tz'] // 60:+d})"
        return await say(m, f"🌙 Quiet hours: <b>{cur}</b>\n\n<code>/quiet_hours 22:00-06:00</code> pause forwarding in this window\n"
                            "<code>/quiet_hours active 09:00-21:00</code> forward ONLY in this window\n"
                            "Add a timezone: <code>/quiet_hours 22:00-06:00 +05:30</code>\n<code>/quiet_hours off</code>")
    if a[0].lower() in ("off", "clear"):
        r["quiet"] = None
        save_rule(r)
        return await say(m, "🌙 Quiet hours disabled.")
    mode = "quiet"
    if a[0].lower() == "active":
        mode, a = "active", a[1:]
    mm = re.fullmatch(r"(\d{1,2}:\d{2})-(\d{1,2}:\d{2})", a[0]) if a else None
    s, e = (parse_hm(mm.group(1)), parse_hm(mm.group(2))) if mm else (None, None)
    tz = parse_tz(a[1]) if len(a) > 1 else DEFAULT_TZ_OFFSET_MIN
    if s is None or e is None or s == e or tz is None:
        return await say(m, "❌ Format: <code>/quiet_hours 22:00-06:00 [+05:30]</code>")
    r["quiet"] = {"mode": mode, "start": s, "end": e, "tz": tz}
    save_rule(r)
    await say(m, f"🌙 {'Forwarding paused' if mode == 'quiet' else 'Forwarding active only'} {a[0]} (UTC{tz // 60:+d}).")


# ============================================================================
# 9. H) SUBSCRIPTION, USAGE, LIMITS
# ============================================================================
def grant_plan(uid: int, tier: str, days: int) -> None:
    u = RAM.users[uid]
    if tier == "free":
        u["plan"], u["plan_expiry"] = "free", 0
    elif days <= 0:
        u["plan"], u["plan_expiry"] = tier, 0
    else:
        base = u["plan_expiry"] if (u.get("plan") == tier and u.get("plan_expiry", 0) > now_ts()) else now_ts()
        u["plan"], u["plan_expiry"] = tier, base + days * 86400
    persist_user(uid)


@command("subscription")
async def cmd_subscription(m, u):
    uid, p = u["_id"], plan_cfg(u["_id"])
    exp = u.get("plan_expiry", 0)
    state_txt = "lifetime/never" if plan_of(uid) != "free" and not exp else (datetime.fromtimestamp(exp, timezone.utc).strftime("%d %b %Y") if exp else "—")
    ok = lambda f: "✅" if p[f] else "🔒"
    await say(m, (
        f"💎 <b>Your plan: {p['name']}</b>\nExpires: {state_txt}\n\n"
        f"Rules: {len(RAM.rules_of(uid))}/{p['rules']} • Sources/rule: {p['sources']} • Destinations/rule: {p['destinations']}\n"
        f"Daily forwards: {used_today(uid)}/{p['daily'] or '∞'}\n"
        f"Advanced transforms {ok('transforms')} • /forward_old {ok('old')} • /msg_sync {ok('sync')}\n\n"
        f"⬆️ Upgrade: contact {config.SUPPORT_LINK} or redeem a code with /promo_code CODE"))


@command("usage")
async def cmd_usage(m, u):
    uid, p = u["_id"], plan_cfg(u["_id"])
    rules = list(RAM.rules_of(uid).values())
    st = RAM.stats.get(uid, {})
    await say(m, (
        f"📈 <b>Usage</b>\nToday: {used_today(uid)}/{p['daily'] or '∞'} forwards\n"
        f"Rules: {sum(1 for r in rules if r['active'])} active / {len(rules)} (limit {p['rules']})\n"
        f"Sources: {sum(len(r['sources']) for r in rules)} • Destinations: {sum(len(r['destinations']) for r in rules)}\n"
        f"Since last restart — sent: {st.get('sent', 0)} • filtered: {st.get('filtered', 0)} • failed: {st.get('failed', 0)}"))


@command("check_compliance")
async def cmd_compliance(m, u):
    issues = compliance(u["_id"])
    await say(m, "✅ Everything complies with your plan." if not issues else
              "⚠️ <b>Plan issues</b>\n" + "\n".join("• " + esc(x) for x in issues) + "\n\nFix automatically: /fix_limits")


@command("fix_limits")
async def cmd_fix_limits(m, u):
    issues = compliance(u["_id"])
    if not issues:
        return await say(m, "✅ Nothing to fix — you are within your plan limits.")
    await say(m, "🛠 <b>/fix_limits will:</b>\n• delete the newest rules above your rule limit\n• keep the first N sources/destinations per rule\n"
                 "• turn off msg_sync if not allowed\n• switch OFF the newest rules that form a loop\n\nIssues now:\n" + "\n".join("• " + esc(x) for x in issues),
              kb([Btn("✅ Apply fixes", callback_data="fx:y"), Btn("✖ Cancel", callback_data="fx:n")]))


@cb("fx")
async def cb_fix(client, q, uid, parts):
    if parts[1] != "y":
        return await edit(q.message, "Cancelled.")
    cfg, log_ = plan_cfg(uid), []
    lst = rules_sorted(uid)
    for r in lst[cfg["rules"]:]:
        RAM.rules_of(uid).pop(r["_id"], None)
        db.delete_doc("rules", r["_id"])
        log_.append(f"deleted rule '{r['name']}'")
    for r in rules_sorted(uid):
        for key in ("sources", "destinations"):
            if len(r[key]) > cfg[key]:
                r[key] = r[key][:cfg[key]]
                log_.append(f"trimmed {key} of '{r['name']}'")
        if r["msg_sync"] and not cfg["sync"]:
            r["msg_sync"] = False
            log_.append(f"msg_sync off for '{r['name']}'")
        save_rule(r)
    for r in reversed(rules_sorted(uid)):
        if not LG.find_cycle(RAM.rules_of(uid).values()):
            break
        if r["active"]:
            r["active"] = False
            save_rule(r)
            log_.append(f"loop: switched OFF '{r['name']}'")
    if RAM.users[uid].get("current_rule") not in RAM.rules_of(uid):
        nxt = rules_sorted(uid)
        RAM.users[uid]["current_rule"] = nxt[0]["_id"] if nxt else ""
        persist_user(uid)
    RAM.rebuild_index(uid)
    await edit(q.message, "✅ <b>Fixed</b>\n" + ("\n".join("• " + esc(x) for x in log_) or "No changes needed."))


@command("promo_code")
async def cmd_promo(m, u):
    uid, a = u["_id"], args_of(m).split()
    pc = db.col("promos")
    if uid in config.OWNER_IDS and a and a[0].lower() in ("create", "list", "delete"):
        if a[0].lower() == "list":
            rows = [f"<code>{p['_id']}</code> {p['tier']} {p['days']}d {len(p['used'])}/{p['max'] or '∞'}" async for p in pc.find({})]
            return await say(m, "🎟 <b>Promo codes</b>\n" + ("\n".join(rows) or "none"))
        if a[0].lower() == "delete" and len(a) > 1:
            await pc.delete_one({"_id": a[1].upper()})
            return await say(m, "🗑 Deleted.")
        if a[0].lower() == "create" and len(a) >= 4 and a[2].lower() in PLANS and a[3].isdigit():
            await pc.replace_one({"_id": a[1].upper()}, {"_id": a[1].upper(), "tier": a[2].lower(), "days": int(a[3]),
                                                         "max": int(a[4]) if len(a) > 4 and a[4].isdigit() else 1, "used": []}, upsert=True)
            return await say(m, f"🎟 Created <code>{esc(a[1].upper())}</code> → {a[2].lower()} {a[3]}d")
        return await say(m, "Usage: <code>/promo_code create CODE tier days [max_uses]</code> • <code>list</code> • <code>delete CODE</code>")
    if not a:
        return await say(m, "🎟 Send <code>/promo_code YOURCODE</code> to redeem a plan code.")
    code = a[0].upper()
    p = await pc.find_one({"_id": code})
    if not p or uid in p["used"] or (p["max"] and len(p["used"]) >= p["max"]):
        return await say(m, "❌ Invalid, used or expired code.")
    await pc.update_one({"_id": code}, {"$addToSet": {"used": uid}})
    grant_plan(uid, p["tier"], p["days"])
    await say(m, f"🎉 Activated <b>{PLANS[p['tier']]['name']}</b>{' for ' + str(p['days']) + ' days' if p['days'] else ' (lifetime)'}!")


# ============================================================================
# 9. I) DEBUG & DIAGNOSTICS
# ============================================================================
@command("debug_forwarding", login=True)
async def cmd_debug_fwd(m, u):
    uid = u["_id"]
    c = RAM.clients.get(uid)
    rules = [r for r in RAM.rules_of(uid).values() if r["active"]]
    st = RAM.stats.get(uid, {})
    rl = "\n".join(f"• {esc(r['name'])}: 📥{len(r['sources'])} 📤{len(r['destinations'])} delay {r['delay']}s mode {r['mode']}" for r in rules) or "none"
    await say(m, (
        f"🩺 <b>Forwarding diagnostics</b>\n"
        f"Session: {'🟢 connected' if c and c.is_connected else '⚪ not running'} • Logged in: {yn(u.get('session'))}\n"
        f"Forwarding flag: {'▶️ ON' if uid in RAM.forwarding else '⏹ OFF'} • Old-job: {yn(uid in RAM.old_jobs)}\n"
        f"Pending tasks (all users): {len(RAM.tasks)} • Active sessions: {len(RAM.clients)}/{config.MAX_ACTIVE_CLIENTS} • RAM: {rss_mb()}\n"
        f"Daily counter: {used_today(uid)}/{plan_cfg(uid)['daily'] or '∞'}\n"
        f"Sent {st.get('sent', 0)} • filtered {st.get('filtered', 0)} • failed {st.get('failed', 0)}\n"
        f"Active rules:\n{rl}\nLast error: <code>{esc(RAM.last_error.get(uid, 'none'))}</code>"))


async def check_chat(client, chat_id: int, need_send: bool) -> str:
    try:
        c = await client.get_chat(chat_id)
    except Exception as e:
        return f"❌ {esc(type(e).__name__)}"
    if not need_send:
        return "✅ readable"
    if c.type in (enums.ChatType.PRIVATE, enums.ChatType.BOT):
        return "✅ can send"
    try:
        mem = await client.get_chat_member(chat_id, "me")
    except Exception as e:
        return f"⚠️ {esc(type(e).__name__)}"
    S = enums.ChatMemberStatus
    if mem.status == S.OWNER:
        return "✅ owner"
    if mem.status == S.ADMINISTRATOR:
        if c.type == enums.ChatType.CHANNEL and not getattr(getattr(mem, "privileges", None), "can_post_messages", True):
            return "⚠️ admin without post right"
        return "✅ admin"
    if mem.status == S.MEMBER:
        if c.type == enums.ChatType.CHANNEL:
            return "❌ subscriber only"
        perms = getattr(c, "permissions", None)
        return "❌ sending disabled" if perms and perms.can_send_messages is False else "✅ member"
    if mem.status == S.RESTRICTED:
        return "✅ restricted-ok" if getattr(getattr(mem, "permissions", None), "can_send_messages", False) else "❌ restricted"
    return "❌ not a member"


async def debug_chats(m, u, key: str, need_send: bool, title: str):
    uid = u["_id"]
    client = await get_client(uid)
    rules = [cur_rule(uid)] if cur_rule(uid) else []
    rules = list(RAM.rules_of(uid).values()) if len(RAM.rules_of(uid)) <= 3 else rules
    items = [(r, c) for r in rules for c in r[key]][:25]
    if not items:
        return await say(m, "No chats configured.")
    sem = asyncio.Semaphore(3)

    async def one(c):
        async with sem:
            return await check_chat(client, c["id"], need_send)

    res = await asyncio.gather(*[one(c) for _r, c in items])
    await say(m, f"{title}\n\n" + "\n".join(f"<i>{esc(r['name'])}</i> • {ICON.get(c['type'], '💬')} {esc(c['title'])} <code>{c['id']}</code> → {s}"
                                             for (r, c), s in zip(items, res)))


@command("debug_sources", login=True)
async def cmd_debug_sources(m, u):
    await debug_chats(m, u, "sources", False, "🔍 <b>Sources</b>")


@command("debug_destinations", login=True)
async def cmd_debug_dests(m, u):
    await debug_chats(m, u, "destinations", True, "🔍 <b>Destinations</b>")


@command("test_chats", login=True)
async def cmd_test_chats(m, u):
    client = await get_client(u["_id"])
    items = await list_dialogs(client, limit=30)
    await say(m, f"✅ Session healthy — {len(items)} chats loaded (showing up to 30)\n\n" + "\n".join(
        ("📌 " if c["pinned"] else "") + chat_line(c) for c in items))


# ============================================================================
# 10. EXTRA FEATURES: BACKUP / RESTORE, ADMIN TOOLS
# ============================================================================
@command("export_config")
async def cmd_export(m, u):
    uid = u["_id"]
    data = {"version": 1, "exported": now_ts(),
            "rules": [{k: v for k, v in r.items() if k not in ("_id", "user_id")} for r in rules_sorted(uid)]}
    f = io.BytesIO(json.dumps(data, ensure_ascii=False, indent=1).encode())
    f.name = "amfbot_config.json"
    await m.reply_document(f, caption="💾 Your rules backup (no session/password inside). Restore with /import_config")


@command("import_config")
async def cmd_import(m, u):
    set_state(u["_id"], "import_cfg")
    await say(m, "📥 Send your <b>amfbot_config.json</b> backup file now.")


@state("import_cfg")
async def st_import(m, uid, st):
    if not m.document:
        return await say(m, "Please send the .json file.")
    RAM.states.pop(uid, None)
    if (m.document.file_size or 0) > 1_000_000:
        return await say(m, "❌ File too large.")
    try:
        data = json.loads((await m.download(in_memory=True)).getvalue().decode("utf-8"))
        rules_in = data["rules"]
    except Exception:
        return await say(m, "❌ Not a valid AMFBot backup.")
    cfg, made = plan_cfg(uid), 0
    for src in rules_in:
        if len(RAM.rules_of(uid)) >= cfg["rules"]:
            break
        r = new_rule(uid, str(src.get("name", "Imported")))
        for k in RULE_DEFAULTS:
            if k in src and type(src[k]) is type(RULE_DEFAULTS[k]) or (k in src and RULE_DEFAULTS[k] is None):
                r[k] = src[k]
        for key in ("sources", "destinations"):
            r[key] = [{"id": int(x["id"]), "title": str(x.get("title", ""))[:40], "type": str(x.get("type", "channel"))}
                      for x in src.get(key, []) if isinstance(x, dict) and "id" in x][:cfg[key]]
        r["active"] = bool(src.get("active", True))
        r["delay"] = max(0, min(3600, int(r["delay"])))
        r["mode"] = r["mode"] if r["mode"] in ("all", "media", "text") else "all"
        save_rule(r)
        made += 1
    cyc = LG.find_cycle(RAM.rules_of(uid).values())
    if cyc:
        for r in reversed(rules_sorted(uid)):
            if LG.find_cycle(RAM.rules_of(uid).values()) and r["active"]:
                r["active"] = False
                save_rule(r)
    await say(m, f"✅ Imported {made} rule(s) (limited by your plan)." + ("\n⚠️ Some rules were switched OFF to avoid a forwarding loop." if cyc else ""))


@command("set_plan", join=False, owner=True)
async def cmd_set_plan(m, u):
    a = args_of(m).split()
    if len(a) != 3 or not a[0].isdigit() or a[1].lower() not in PLANS or not a[2].isdigit():
        return await say(m, "Usage: <code>/set_plan user_id tier days</code>  (tiers: " + ", ".join(PLANS) + "; days 0 = lifetime)")
    tid = int(a[0])
    if tid not in RAM.users:
        RAM.users[tid] = {"_id": tid, "name": "", "username": "", "plan": "free", "plan_expiry": 0, "session": "", "phone": "",
                          "current_rule": "", "forwarding": False, "created": now_ts(), "daily": {"d": "", "n": 0}}
    grant_plan(tid, a[1].lower(), int(a[2]))
    await say(m, f"✅ User <code>{tid}</code> → <b>{PLANS[a[1].lower()]['name']}</b> ({a[2]} days)")
    spawn(notify(tid, f"🎉 Your plan is now <b>{PLANS[a[1].lower()]['name']}</b>. Check /subscription"))


@command("broadcast", join=False, owner=True)
async def cmd_broadcast(m, u):
    src, text = m.reply_to_message, args_of(m)
    if not src and not text:
        return await say(m, "Reply to a message with /broadcast or use <code>/broadcast your text</code>")
    status = await say(m, "📣 Broadcasting…")

    async def run():
        ok = fail = 0
        for uid in list(RAM.users):
            try:
                await (src.copy(uid) if src else bot.send_message(uid, text))
                ok += 1
            except FloodWait as e:
                await asyncio.sleep(e.value + 1)
            except Exception:
                fail += 1
            await asyncio.sleep(0.05)
        await edit(status, f"📣 Broadcast done: ✅ {ok} • ❌ {fail}")

    spawn(run())


# ============================================================================
# 11. MAINTENANCE, STARTUP, GRACEFUL SHUTDOWN
# ============================================================================
async def maintenance(stop: asyncio.Event):
    tick = 0
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), 20)
        except asyncio.TimeoutError:
            pass
        if stop.is_set():
            break
        tick += 1
        for uid in list(RAM.dirty):
            RAM.dirty.discard(uid)
            persist_user(uid)
        for uid, st in list(RAM.states.items()):
            if time.time() - st["t"] > 600:
                await drop_state(uid)
        for uid in list(RAM.forwarding):  # auto-recovery with exponential backoff
            c = RAM.clients.get(uid)
            if c is not None and c.is_connected:
                RAM.backoff.pop(uid, None)
                continue
            n, nxt = RAM.backoff.get(uid, (0, 0))
            if time.time() < nxt:
                continue
            try:
                await get_client(uid)
                RAM.backoff.pop(uid, None)
                log.info("recovered session uid=%s", uid)
            except Exception as e:
                RAM.backoff[uid] = (n + 1, time.time() + min(2 ** n * 5, 300))
                RAM.last_error[uid] = f"reconnect: {e}"[:200]
        if tick % 3 == 0:
            await evict_idle()


async def restore_forwarding():
    for uid, u in list(RAM.users.items()):
        if u.get("forwarding") and u.get("session"):
            RAM.forwarding.add(uid)
            try:
                await get_client(uid)
            except Exception as e:
                log.warning("restore failed uid=%s: %s", uid, e)
            await asyncio.sleep(1)


async def main():
    config.validate()
    db.init()
    await db.ensure_indexes()
    await RAM.load(db)
    runner = await start_health(config.PORT)
    await bot.start()
    me = await bot.get_me()
    log.info("Bot @%s started • %d users • %d rules loaded", me.username, len(RAM.users), sum(len(v) for v in RAM.rules.values()))
    try:
        await bot.set_bot_commands([BotCommand(c, d) for c, d in BOT_COMMAND_LIST])
    except Exception as e:
        log.warning("set_bot_commands failed: %s", e)
    stop = asyncio.Event()
    loop = asyncio.get_event_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass
    bg_tasks = [spawn(maintenance(stop)), spawn(restore_forwarding())]
    if config.SELF_URL:
        bg_tasks.append(spawn(self_ping(config.SELF_URL)))
    await stop.wait()
    log.info("Shutting down gracefully…")
    for t in bg_tasks:
        t.cancel()
    for uid in list(RAM.dirty):
        persist_user(uid)
    for uid in list(RAM.clients):
        await stop_client(uid)
    await db.flush()
    try:
        await bot.stop()
    except Exception:
        pass
    await runner.cleanup()
    db.close()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
