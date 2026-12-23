"""
Which gateways each pushed series comes from, to notice one that comes from
two: a series' id is built from its node's name, so two sensors called "Shop"
on gateways in different places land in one series, their readings mixed into
one line that jumps between them. It can't be refused (two gateways in one
place both hearing the same sensor is fine, and looks the same from here), so
the Data dialog's node card says so (data_routes.data_overview()).

Kept in memory, from what's pushed (routes.py): it takes a few readings to
notice, and a restart starts over. A sensor that moved to another gateway
isn't two: only one that comes back to a gateway it had left, within WINDOW_S,
counts.
"""
import time
from typing import Dict, List, Optional

WINDOW_S = 3 * 3600.0

_seen: Dict[str, dict] = {}     # series id -> {last: gateway, at: {gateway: time}, shared: time or None}


def note(series_id: str, gateway: Optional[str], now: Optional[float] = None):
    """A reading of a series came from this gateway."""
    if not isinstance(gateway, str) or not gateway:
        return
    now = time.time() if now is None else now
    s = _seen.setdefault(series_id, {'last': gateway, 'at': {}, 'shared': None})
    if gateway != s['last']:
        if now - s['at'].get(gateway, float('-inf')) <= WINDOW_S:
            s['shared'] = now
        s['last'] = gateway
        s['at'] = {g: t for g, t in s['at'].items() if now - t <= WINDOW_S}
    s['at'][gateway] = now


def shared(series_ids, now: Optional[float] = None) -> List[str]:
    """The gateways taking turns at any of these series lately, or []."""
    now = time.time() if now is None else now
    out = set()
    for sid in series_ids:
        s = _seen.get(sid)
        if s and s['shared'] is not None and now - s['shared'] <= WINDOW_S:
            out |= {g for g, t in s['at'].items() if now - t <= WINDOW_S}
    return sorted(out)


def forget():
    _seen.clear()
