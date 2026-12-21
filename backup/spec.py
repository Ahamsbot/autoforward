"""What a backup contains. One source of truth for the caption, the menu and the file header."""

INCLUDED = (
    "organisations (Smart + Advance) and their settings",
    "sources, engine channels",
    "destinations and their order",
    "schedules (times, post counts)",
    "filters, whitelist/blacklist, link rules",
    "headers and footers",
    "watermark / blur / Media FX settings (+ logo)",
    "queue state, batches, converter jobs, old-post runs",
    "duplicate memory and daily counters",
    "users, plans, premium data and requests",
    "batch-message settings (prompt, model, stickers)",
)
EXCLUDED = (
    "OCR keys",
    "Gemini API keys",
    "account session strings",
    "bot token, API ID / API hash, MongoDB URI (.env)",
    "converter API secrets",
)
# collections written to a backup / replaced by a restore (sessions, states, logs are never touched)
COLLECTIONS = ("users", "plans", "organisations", "sources", "engines", "destinations", "schedules", "batches",
               "queue", "settings", "filters", "processed", "backup_queue", "stats", "payments",
               "conv_jobs", "backfills")
FORBIDDEN = ("sessions", "states", "logs")
# settings keys that may be saved; everything else (e.g. the backup channel itself) stays local
SETTING_KEYS = ("closer", "wm_image")
SECRET_FIELDS = {"closer": ("keys",)}   # removed from a setting value before saving
ORG_CHILDREN = ("sources", "engines", "destinations", "schedules", "batches", "queue", "filters",
                "processed", "backup_queue", "stats", "conv_jobs", "backfills")
LINKS = {"schedules": ("destination_id", "destinations"), "batches": ("destination_id", "destinations")}
FORMAT, VERSION = "tgfwd-backup", 1
CAPTION_LIMIT = 1024


def lines(items) -> str:
    return "\n".join(f"• {x}" for x in items)


def menu_text() -> str:
    return f"✅ Included:\n{lines(INCLUDED)}\n\n🚫 Not included (re-enter after restore):\n{lines(EXCLUDED)}"


def caption(when: str, size: str, counts: dict) -> str:
    """Telegram allows 1024 characters in a caption, so the lists are short here."""
    head = (f"💾 Forwarder backup • {when}\n📦 {size} • {counts.get('organisations', 0)} organisations • "
            f"{counts.get('users', 0)} users • {counts.get('destinations', 0)} destinations\n\n")
    inc = ("✅ INCLUDED: organisations, sources, engines, destinations + order, schedules, filters, headers/footers, "
           "watermark/blur settings, queue state, users & premium data, batch-message settings.\n\n")
    exc = f"🚫 NOT INCLUDED (re-enter after restore): {', '.join(EXCLUDED)}.\n\n"
    tail = "Restore: Admin > Backup > Restore, then send this file."
    return (head + inc + exc + tail)[:CAPTION_LIMIT]
