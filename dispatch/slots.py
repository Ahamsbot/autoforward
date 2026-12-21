"""Pure time rules. Minutes are counted from IST midnight."""
import re

DAY = 1440
MIN_GAP = 5
_TIME = re.compile(r"\s*(\d{1,2})(?:[:.](\d{2}))?\s*([ap])\.?m\.?\s*(?:ist)?\s*", re.I)


def parse_time(text: str):
    """'9:30 PM', '9pm', '12.05 am' -> minute of day, or None."""
    m = _TIME.fullmatch(text or "")
    if not m:
        return None
    hour, minute = int(m[1]), int(m[2] or 0)
    if not 1 <= hour <= 12 or minute > 59:
        return None
    return (hour % 12 + (12 if m[3].lower() == "p" else 0)) * 60 + minute


def fmt_minute(value: int) -> str:
    hour, minute = divmod(value, 60)
    return f"{hour % 12 or 12:02d}:{minute:02d} {'AM' if hour < 12 else 'PM'}"


def gap(a: int, b: int) -> int:
    d = abs(a - b) % DAY
    return min(d, DAY - d)  # 11:58 PM and 12:01 AM are 3 minutes apart


def conflict(minute: int, taken: list):
    close = [t for t in taken if gap(minute, t) < MIN_GAP]
    return min(close, key=lambda t: gap(minute, t)) if close else None


def nearest_free(minute: int, taken: list):
    for d in range(1, DAY // 2 + 1):
        for candidate in ((minute + d) % DAY, (minute - d) % DAY):
            if conflict(candidate, taken) is None:
                return candidate
    return None
