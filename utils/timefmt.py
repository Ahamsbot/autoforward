"""All user-facing time is IST, 12-hour. The DB stores aware UTC datetimes."""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fmt_dt(dt) -> str:
    return dt.astimezone(IST).strftime("%d %b %Y, %I:%M %p IST") if dt else "—"


def today_key() -> str:
    return now_utc().astimezone(IST).strftime("%Y-%m-%d")


def next_occurrence(minutes: list, after: datetime):
    """Next run for daily times given as minutes after IST midnight."""
    local = after.astimezone(IST)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    options = [midnight + timedelta(days=d, minutes=m) for d in (0, 1) for m in minutes if 0 <= m < 1440]
    future = [t for t in options if t > local]
    return min(future).astimezone(timezone.utc) if future else None
