"""Small Persian-facing formatting helpers shared by the bot and the monitor."""

from __future__ import annotations

import html
from datetime import datetime, timezone

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
DEFAULT_TZ = "Asia/Tehran"


def fa(value) -> str:
    """Telegram-facing numbers read better in Persian digits."""
    return str(value).translate(_FA_DIGITS)


def esc(text) -> str:
    return html.escape(str(text or ""), quote=False)


def md(text) -> str:
    """Escape for Telegram HTML, keeping Claude's `code` and **bold**."""
    import re

    safe = esc(text)
    safe = re.sub(r"`([^`\n]{1,300})`", r"<code>\1</code>", safe)
    return re.sub(r"\*\*([^*\n]{1,300})\*\*", r"<b>\1</b>", safe)


def clip(text, limit: int) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def one_line(text, limit: int) -> str:
    return clip(" ".join(str(text or "").split()), limit)


def duration(seconds: float | None) -> str:
    if seconds is None or seconds < 0:
        return "—"
    seconds = int(seconds)
    if seconds < 60:
        return f"{fa(seconds)} ثانیه"
    minutes, seconds = divmod(seconds, 60)
    if minutes < 60:
        return f"{fa(minutes)} دقیقه" + (f" و {fa(seconds)} ثانیه" if seconds else "")
    hours, minutes = divmod(minutes, 60)
    return f"{fa(hours)} ساعت" + (f" و {fa(minutes)} دقیقه" if minutes else "")


def clock(seconds: float | None) -> str:
    """mm:ss or h:mm:ss, for a running timer."""
    seconds = max(0, int(seconds or 0))
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    text = f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes:02d}:{seconds:02d}"
    return fa(text)


def tokens(count: int | None) -> str:
    count = int(count or 0)
    if count >= 1000:
        return fa(f"{count / 1000:.0f}k")
    return fa(count)


def local_time(when: datetime | float | None = None, tz_name: str = DEFAULT_TZ,
               pattern: str = "%H:%M") -> str:
    if when is None:
        when = datetime.now(timezone.utc)
    elif isinstance(when, (int, float)):
        when = datetime.fromtimestamp(when, timezone.utc)
    if ZoneInfo:
        try:
            when = when.astimezone(ZoneInfo(tz_name))
        except Exception:
            pass
    return fa(when.strftime(pattern))


def model_label(model: str) -> str:
    model = (model or "").lower()
    for name in ("opus", "sonnet", "haiku", "fable"):
        if name in model:
            version = model.split(name, 1)[1].strip("-").replace("-", ".")
            return f"{name.capitalize()} {version}".strip()
    return model or "—"
