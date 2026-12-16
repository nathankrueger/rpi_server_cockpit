"""What a notification is, independent of how it gets delivered.

A Notification carries meaning (priority, severity, where it came from), not
presentation: each channel (notify/channels.py) decides how to show it, e.g.
ntfy turns severity into an emoji tag and priority into its 1-5 scale.

Also the duration syntax shared by rules and settings: "90s", "10m", "1h30m",
"1d", "0", or a bare number of seconds.
"""
import math
import re
import secrets
import time
from dataclasses import asdict, dataclass, field
from typing import List, Optional

# Lowest to highest. Channels map these onto their own scale (ntfy: 1-5).
PRIORITIES = ('min', 'low', 'default', 'high', 'urgent')
PRIORITY_LEVEL = {p: i + 1 for i, p in enumerate(PRIORITIES)}

# What the notification is about; channels pick a style for each.
SEVERITIES = ('info', 'warning', 'critical', 'ok')

SOURCES = ('alert', 'service', 'system', 'test')


def lower_priority(a: str, b: str) -> str:
    """The less urgent of two priorities."""
    return a if PRIORITY_LEVEL.get(a, 3) <= PRIORITY_LEVEL.get(b, 3) else b


@dataclass
class Notification:
    title: str
    message: str
    priority: str = 'default'
    severity: str = 'info'
    source: str = 'system'
    # Groups notifications about the same thing, e.g. "alert:<rule>:<series>"
    key: str = ''
    # Path on the dashboard to open when the notification is tapped
    click_path: str = ''
    # Channel ids to deliver to; None means every enabled channel
    channels: Optional[List[str]] = None
    # Free-form hints a channel may render (ntfy shows them as emoji)
    tags: List[str] = field(default_factory=list)
    created_at: float = field(default_factory=time.time)
    id: str = field(default_factory=lambda: secrets.token_hex(6))

    def __post_init__(self):
        if self.priority not in PRIORITY_LEVEL:
            self.priority = 'default'
        if self.severity not in SEVERITIES:
            self.severity = 'info'

    def to_dict(self):
        return asdict(self)


# ---------------------------------------------------------------- durations
class DurationError(ValueError):
    pass


_UNIT_S = {'s': 1, 'm': 60, 'h': 3600, 'd': 86400}
_PART = re.compile(r'(\d+(?:\.\d+)?)\s*([smhd])')
_WHOLE = re.compile(r'(?:\d+(?:\.\d+)?\s*[smhd]\s*)+')


def parse_duration(value, *, field_name='duration') -> float:
    """Seconds from "90s" / "10m" / "1h30m" / "1d" / "0" / a number of seconds.

    Raises DurationError (a ValueError) with a message naming the field.
    """
    if isinstance(value, bool) or value is None:
        raise DurationError(f'{field_name} must be a duration like "10m" or "1h"')
    if isinstance(value, (int, float)):
        seconds = float(value)
    elif isinstance(value, str):
        s = value.strip().lower()
        if not s:
            raise DurationError(f'{field_name} must be a duration like "10m" or "1h"')
        if re.fullmatch(r'\d+(?:\.\d+)?', s):
            seconds = float(s)
        elif _WHOLE.fullmatch(s):
            seconds = sum(float(n) * _UNIT_S[u] for n, u in _PART.findall(s))
        else:
            raise DurationError(f'{field_name}: "{value}" is not a duration (use e.g. "90s", "10m", "1h30m", "1d")')
    else:
        raise DurationError(f'{field_name} must be a duration like "10m" or "1h"')
    if not math.isfinite(seconds) or seconds < 0:
        raise DurationError(f'{field_name} must be zero or more')
    return seconds


def format_duration(seconds: float) -> str:
    """Canonical compact form, the inverse of parse_duration: 600 -> "10m",
    5400 -> "1h30m", 0 -> "0"."""
    seconds = int(round(seconds))
    if seconds <= 0:
        return '0'
    out = []
    for unit in ('d', 'h', 'm', 's'):
        n, seconds = divmod(seconds, _UNIT_S[unit])
        if n:
            out.append(f'{n}{unit}')
    return ''.join(out)


def human_duration(seconds: float) -> str:
    """For people: "45 s", "12 min", "1h 10m", "3d 4h"."""
    seconds = max(0, int(round(seconds)))
    if seconds < 60:
        return f'{seconds} s'
    if seconds < 3600:
        return f'{seconds // 60} min'
    if seconds < 86400:
        h, rem = divmod(seconds, 3600)
        m = rem // 60
        return f'{h}h {m:02d}m' if m else f'{h}h'
    d, rem = divmod(seconds, 86400)
    h = rem // 3600
    return f'{d}d {h}h' if h else f'{d}d'
