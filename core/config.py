"""core/config.py  -  CORE FILE (do not edit for feature work).

Reads every secret / deployment setting from environment variables.
Feature-level settings (plans, limits, texts) live at the top of main.py.
"""
import os

try:  # optional: local .env support
    from dotenv import load_dotenv

    load_dotenv()
except Exception:  # pragma: no cover
    pass


def _int(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, default))
    except (TypeError, ValueError):
        return default


API_ID = _int("API_ID")
API_HASH = os.getenv("API_HASH", "").strip()
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
DB_NAME = os.getenv("DB_NAME", "amfbot").strip()

OWNER_IDS = {
    int(x)
    for x in os.getenv("OWNER_IDS", "").replace(" ", "").split(",")
    if x.lstrip("-").isdigit()
}

# Force-join channel. "@username" or "-100123..." ; empty = disabled
REQUIRED_CHANNEL = os.getenv("REQUIRED_CHANNEL", "").strip()
REQUIRED_CHANNEL_LINK = os.getenv("REQUIRED_CHANNEL_LINK", "").strip()
SUPPORT_LINK = os.getenv("SUPPORT_LINK", "https://t.me/telegram").strip()

PORT = _int("PORT", 8080)  # Render injects PORT automatically
SELF_URL = (os.getenv("RENDER_EXTERNAL_URL") or os.getenv("SELF_URL") or "").strip()

# Memory protection for 512MB hosts
MAX_ACTIVE_CLIENTS = _int("MAX_ACTIVE_CLIENTS", 8)     # simultaneous userbot sessions
CLIENT_IDLE_SECONDS = _int("CLIENT_IDLE_SECONDS", 600)  # stop idle non-forwarding sessions


def validate() -> None:
    missing = [
        n
        for n, v in (
            ("API_ID", API_ID),
            ("API_HASH", API_HASH),
            ("BOT_TOKEN", BOT_TOKEN),
            ("MONGO_URI", MONGO_URI),
        )
        if not v
    ]
    if missing:
        raise SystemExit("Missing environment variables: " + ", ".join(missing))
