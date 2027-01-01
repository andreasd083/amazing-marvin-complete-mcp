"""Account settings from ProfileItems, cached (1.9.0).

Two settings change what "today" and the day list mean:

- `dayStartTime` (Day Starts At): the ProfileItems document `dayStartTime`
  with `val` "HH:MM" (verified 2026-12-01; the document is created the first
  time the value is changed in the app, whose choices are Midnight and
  1-6 AM). Before the day start the clock counts as the previous day. Only
  00:00-06:00 is accepted, like the app's menu; other values are ignored.
  That the app counts this way is inferred from the setting, not yet
  verified inside the window.
- `strategies.rollover`: with rollover on, /todayItems returns open items
  with day <= the date, otherwise only the exact day (verified 2026-12-01,
  one measurement per mode).

Both are read with /doc?id=<key> and cached for an hour, also when the
document is missing. A read error gives the default (midnight, rollover
unknown) and is cached for five minutes. Without a Full Access Token no call
is made. The rate limiter's daily counter does NOT follow
the day start (ratelimit._today).
"""

from __future__ import annotations

import logging
import re
import time
from datetime import datetime, timedelta
from typing import Any

from .config import TIMEZONE

logger = logging.getLogger(__name__)

PROFILE_TTL_S = 60 * 60
FAILURE_TTL_S = 5 * 60
DAY_START_MAX_MIN = 6 * 60
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

# key -> (expires monotonic, value, document existed, succeeded)
_cache: dict[str, tuple[float, Any, bool, bool]] = {}
# Number of actual /doc reads (reported in the responses).
fetches = 0


def reset() -> None:
    _cache.clear()


def is_cached(key: str) -> bool:
    hit = _cache.get(key)
    return bool(hit) and hit[0] > time.monotonic()


def now_local() -> datetime:
    """The local clock; a function so tests can inject the time."""
    return datetime.now(TIMEZONE)


async def read_profile_item(key: str) -> tuple[Any, bool, bool]:
    """Returns (val, existed, succeeded). Costs one call per hour and key."""
    from .client import MarvinError
    from .ratelimit import DailyBudgetExceeded, QueueTimeout
    from .server import get_client

    hit = _cache.get(key)
    if hit and hit[0] > time.monotonic():
        return hit[1], hit[2], hit[3]
    client = get_client()
    if not client.has_full_access:
        # /doc needs the Full Access Token: without it no call, the default applies.
        return None, False, False
    global fetches
    fetches += 1
    try:
        # A setting is not worth a minute's wait: on a 429 the default applies.
        doc = await client.get_doc(key, retry_429=False)
    except (MarvinError, DailyBudgetExceeded, QueueTimeout) as exc:
        logger.warning("ProfileItems %s could not be read: %s", key, type(exc).__name__)
        _cache[key] = (time.monotonic() + FAILURE_TTL_S, None, False, False)
        return None, False, False
    exists = isinstance(doc, dict) and bool(doc) and "error" not in doc
    val = doc.get("val") if exists else None
    _cache[key] = (time.monotonic() + PROFILE_TTL_S, val, exists, True)
    return val, exists, True


_real_read_profile_item = read_profile_item


def parse_day_start(val: Any) -> int:
    """Minutes after midnight; 0 for a missing or invalid value (> 06:00 is ignored)."""
    if not isinstance(val, str):
        return 0
    m = _HHMM.match(val.strip())
    if not m:
        return 0
    minutes = int(m.group(1)) * 60 + int(m.group(2))
    return minutes if minutes <= DAY_START_MAX_MIN else 0


async def day_start_minutes() -> int:
    val, _exists, _ok = await read_profile_item("dayStartTime")
    return parse_day_start(val)


def shifted_today(now: datetime, start_min: int) -> str:
    """Today's date with the day start counted in: before it, the previous day."""
    local = now.astimezone(TIMEZONE)
    if start_min and local.hour * 60 + local.minute < start_min:
        local = local - timedelta(days=1)
    return local.strftime("%Y-%m-%d")


def before_day_start(now: datetime, start_min: int) -> bool:
    local = now.astimezone(TIMEZONE)
    return bool(start_min) and local.hour * 60 + local.minute < start_min


def day_start_label(start_min: int) -> str:
    return f"{start_min // 60:02d}:{start_min % 60:02d}"


async def rollover_state() -> str:
    """'on', 'off' (document exists with false), 'not_set' (missing) or 'unknown'."""
    val, exists, ok = await read_profile_item("strategies.rollover")
    if not ok:
        return "unknown"
    if not exists:
        return "not_set"
    return "on" if val is True else "off"
