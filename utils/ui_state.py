"""Server-side store for browser UI state, so layouts sync across devices.

The pages keep using localStorage as their working copy (every read stays
synchronous); static/app.js mirrors a whitelisted set of keys (layouts, chart
configs, sensor picks, monitor settings, ...) to this store and pulls it on
load / tab focus. Values are opaque strings, exactly as localStorage holds them.

Persisted to ui_state.json in the repo root (gitignored, per install) with an
atomic replace, so a crash mid-write can't leave a truncated file. Every
change bumps `revision`, which clients use to notice edits made elsewhere.
"""
import json
import os
import re
import threading
import time

STATE_FILE = os.environ.get(
    'COCKPIT_UI_STATE_FILE',
    os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'ui_state.json'),
)

KEY_RE = re.compile(r'^[A-Za-z0-9._:\-]{1,200}$')
MAX_KEYS = 1000
MAX_VALUE_CHARS = 256 * 1024
MAX_TOTAL_CHARS = 4 * 1024 * 1024

_lock = threading.Lock()
_state = None  # {'revision': int, 'values': {k: str}, 'updated': {k: float}}


class UIStateError(ValueError):
    """Invalid request (bad key/value, over limits)."""


def _load():
    global _state
    if _state is not None:
        return _state
    try:
        with open(STATE_FILE) as f:
            data = json.load(f)
        values = data.get('values') if isinstance(data, dict) else None
        if not isinstance(values, dict):
            raise ValueError('bad shape')
        _state = {
            'revision': int(data.get('revision', 0)),
            'values': {k: v for k, v in values.items() if isinstance(k, str) and isinstance(v, str)},
            'updated': {k: float(t) for k, t in (data.get('updated') or {}).items() if k in values},
        }
    except FileNotFoundError:
        _state = {'revision': 0, 'values': {}, 'updated': {}}
    except (ValueError, TypeError, OSError) as e:
        print(f"ui_state: ignoring unreadable {STATE_FILE}: {e}")
        _state = {'revision': 0, 'values': {}, 'updated': {}}
    return _state


def _save(state):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(state, f, separators=(',', ':'))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, STATE_FILE)


def get_state():
    """{'revision', 'values', 'updated'} snapshot."""
    with _lock:
        st = _load()
        return {'revision': st['revision'], 'values': dict(st['values']), 'updated': dict(st['updated'])}


def apply_changes(set_values=None, remove_keys=None):
    """Validate everything first, then apply atomically. Returns (revision, changed_keys)."""
    set_values = set_values or {}
    remove_keys = remove_keys or []
    if not isinstance(set_values, dict) or not isinstance(remove_keys, list):
        raise UIStateError("'set' must be an object and 'remove' a list")
    for k, v in set_values.items():
        if not isinstance(k, str) or not KEY_RE.match(k):
            raise UIStateError(f'invalid key: {k!r}')
        if not isinstance(v, str):
            raise UIStateError(f'value for {k} must be a string')
        if len(v) > MAX_VALUE_CHARS:
            raise UIStateError(f'value for {k} is too large')
    for k in remove_keys:
        if not isinstance(k, str) or not KEY_RE.match(k):
            raise UIStateError(f'invalid key: {k!r}')

    with _lock:
        st = _load()
        values = dict(st['values'])
        changed = []
        for k in remove_keys:
            if k in values:
                del values[k]
                changed.append(k)
        for k, v in set_values.items():
            if values.get(k) != v:
                values[k] = v
                changed.append(k)
        if not changed:
            return st['revision'], []
        if len(values) > MAX_KEYS:
            raise UIStateError('too many keys')
        if sum(len(k) + len(v) for k, v in values.items()) > MAX_TOTAL_CHARS:
            raise UIStateError('ui state too large')
        now = time.time()
        updated = {k: t for k, t in st['updated'].items() if k in values}
        for k in changed:
            if k in values:
                updated[k] = now
        new_state = {'revision': st['revision'] + 1, 'values': values, 'updated': updated}
        _save(new_state)
        st.update(new_state)
        return st['revision'], changed


def _reset_for_tests(path):
    """Point the store at another file and drop the in-memory copy."""
    global STATE_FILE, _state
    with _lock:
        STATE_FILE = path
        _state = None
