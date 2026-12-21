"""Secrets and deployment settings, read only from environment / .env."""
import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Config:
    api_id: int
    api_hash: str
    bot_token: str
    mongo_uri: str
    db_name: str
    admin_ids: frozenset
    port: int
    log_level: str
    premium_price: str
    premium_days: int
    media_max_mb: int = 50
    media_timeout: int = 600
    media_workers: int = 2
    send_gap: tuple = (4, 10)       # seconds between sends
    start_jitter: tuple = (3, 40)   # seconds before a batch starts
    gemini_keys: tuple = ()


def load() -> Config:
    load_dotenv(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env"), override=True)
    missing = [k for k in ("API_ID", "API_HASH", "BOT_TOKEN", "MONGO_URI", "ADMIN_IDS") if not os.getenv(k)]
    if missing:
        raise SystemExit("Missing in .env: " + ", ".join(missing))
    try:
        admins = frozenset(int(x) for x in os.environ["ADMIN_IDS"].replace(" ", "").split(",") if x)
        return Config(
            api_id=int(os.environ["API_ID"]), api_hash=os.environ["API_HASH"],
            bot_token=os.environ["BOT_TOKEN"], mongo_uri=os.environ["MONGO_URI"],
            db_name=os.getenv("DB_NAME", "forwarder"), admin_ids=admins,
            port=int(os.getenv("PORT") or 0), log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            premium_price=os.getenv("PREMIUM_PRICE", "Contact admin"),
            premium_days=int(os.getenv("PREMIUM_DAYS") or 30),
            send_gap=(float(os.getenv("SEND_DELAY_MIN") or 4), float(os.getenv("SEND_DELAY_MAX") or 10)),
            gemini_keys=tuple(k.strip() for k in os.getenv("GEMINI_API_KEYS", "").split(",") if k.strip()),
            **{k: max(1, int(os.getenv(k.upper()) or getattr(Config, k))) for k in (
                "media_max_mb", "media_timeout", "media_workers")},
        )
    except ValueError as e:
        raise SystemExit(f"Invalid number in .env: {e}")
