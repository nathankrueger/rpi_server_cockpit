"""The two files behind notifications.

config/notifications.json (gitignored: it holds the ntfy topic and token).
What you declare: channels, rules, system (reboot) alerts, service alerts, settings. Written by the
Alerts dialog and fine to edit by hand: it is re-read whenever its mtime
changes. A rule or channel that fails validation is kept and reported (the
API shows its error), never silently dropped; a file that isn't valid JSON
is reported and left alone (the UI refuses to save over it). With no file at
all, defaults apply and nothing is sent. Schema: config/notifications.json.example.

notify_state.json (repo root, gitignored). What the server remembers:
per-rule state, per-service state (notify/services.py), the series-rename log
position, the pause, and the notification history. Written on state transitions and sends, not on every
evaluation.

Both are replaced atomically (tmp + fsync + rename), like utils/ui_state.py.
"""
import copy
import json
import os
import threading
import urllib.parse

from .alerts import RuleError, compile_rule
from .channels import ConfigError, valid_id, validate_channel
from .model import PRIORITIES, DurationError, parse_duration

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CONFIG_FILE = os.environ.get('COCKPIT_NOTIFY_CONFIG', os.path.join(REPO, 'config', 'notifications.json'))
STATE_FILE = os.environ.get('COCKPIT_NOTIFY_STATE', os.path.join(REPO, 'notify_state.json'))

DEFAULT_SYSTEM = {
    'reboot_alert': True,               # notify when the host rebooted without the dashboard's button
    'notify_dashboard_reboot': False,   # ...and also after a reboot from the dashboard ("back online")
    'crash_priority': 'high',           # no clean shutdown: crash, hang, power loss
    'reboot_priority': 'default',       # clean shutdown, but not from the dashboard
}
DEFAULT_SERVICES = {
    'watch': [],                 # service ids (from the dashboard's services config) to watch
    'dashboard': True,           # the dashboard itself: report when it restarted without being asked
    'hold': '30s',               # how long a service must stay down before notifying
    'repeat': '0',               # remind while it stays down ("0" = notify once)
    'notify_recovered': True,    # notify when a service that was reported down runs again
    'priority': 'high',          # it's down
    'crash_priority': 'default', # it stopped on its own and was started again (by systemd, or gunicorn)
}
DEFAULT_SETTINGS = {
    'link_base': '',          # e.g. http://manserv:5000 — where tapping a notification goes
    'max_per_hour': 30,       # flood guard across everything
    'eval_interval': '30s',   # how often rules are evaluated
}
HISTORY_MAX = 200


class StoreError(ValueError):
    pass


def _atomic_write(path, data, pretty=False):
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        if pretty:
            json.dump(data, f, indent=2, ensure_ascii=False)
            f.write('\n')
        else:
            json.dump(data, f, separators=(',', ':'), ensure_ascii=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def validate_system(raw) -> dict:
    if not isinstance(raw, dict):
        raise StoreError('system must be an object')
    out = dict(DEFAULT_SYSTEM)
    for k in ('reboot_alert', 'notify_dashboard_reboot'):
        if k in raw:
            if not isinstance(raw[k], bool):
                raise StoreError(f'system.{k} must be true or false')
            out[k] = raw[k]
    for k in ('crash_priority', 'reboot_priority'):
        if k in raw:
            if raw[k] not in PRIORITIES:
                raise StoreError(f'system.{k} must be one of {", ".join(PRIORITIES)}')
            out[k] = raw[k]
    return out


def validate_services(raw) -> dict:
    """The services section, with every default filled in, plus `hold_s` and
    `repeat_s` in seconds."""
    if not isinstance(raw, dict):
        raise StoreError('services must be an object')
    out = dict(DEFAULT_SERVICES)
    if 'watch' in raw:
        w = raw['watch']
        if not isinstance(w, list) or not all(isinstance(x, str) and 0 < len(x) <= 128 for x in w):
            raise StoreError('services.watch must be a list of service ids')
        out['watch'] = list(dict.fromkeys(w))
    for k in ('dashboard', 'notify_recovered'):
        if k in raw:
            if not isinstance(raw[k], bool):
                raise StoreError(f'services.{k} must be true or false')
            out[k] = raw[k]
    for k in ('priority', 'crash_priority'):
        if k in raw:
            if raw[k] not in PRIORITIES:
                raise StoreError(f'services.{k} must be one of {", ".join(PRIORITIES)}')
            out[k] = raw[k]
    for k, hi in (('hold', 3600), ('repeat', 7 * 86400)):
        if k in raw:
            try:
                secs = parse_duration(raw[k], field_name=f'services.{k}')
            except DurationError as e:
                raise StoreError(str(e)) from None
            if secs > hi:
                raise StoreError(f'services.{k} must be at most {"1h" if hi == 3600 else "7d"}')
            if k == 'repeat' and 0 < secs < 300:
                raise StoreError('services.repeat must be "0" (once) or at least 5m')
            out[k] = raw[k]
    out['hold_s'] = parse_duration(out['hold'])
    out['repeat_s'] = parse_duration(out['repeat'])
    return out


def validate_settings(raw) -> dict:
    if not isinstance(raw, dict):
        raise StoreError('settings must be an object')
    out = dict(DEFAULT_SETTINGS)
    if 'link_base' in raw:
        v = raw['link_base']
        if not isinstance(v, str):
            raise StoreError('settings.link_base must be a URL or ""')
        v = v.strip().rstrip('/')
        if v:
            parts = urllib.parse.urlsplit(v)
            if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment:
                raise StoreError('settings.link_base must be an http(s) URL like http://manserv:5000')
        out['link_base'] = v
    if 'max_per_hour' in raw:
        v = raw['max_per_hour']
        if isinstance(v, bool) or not isinstance(v, int) or not 1 <= v <= 1000:
            raise StoreError('settings.max_per_hour must be a whole number from 1 to 1000')
        out['max_per_hour'] = v
    if 'eval_interval' in raw:
        try:
            s = parse_duration(raw['eval_interval'], field_name='settings.eval_interval')
        except DurationError as e:
            raise StoreError(str(e)) from None
        if not 10 <= s <= 600:
            raise StoreError('settings.eval_interval must be between 10s and 10m')
        out['eval_interval'] = raw['eval_interval']
    return out


def compile_config(raw: dict) -> dict:
    """The validated, ready-to-use form of a raw config. Never raises: problems
    are attached to the item they concern (or listed in `errors`)."""
    errors = []
    channels = []
    seen = set()
    for i, ch in enumerate(raw.get('channels') or []):
        cid = ch.get('id') if isinstance(ch, dict) else None
        entry = {'id': cid if isinstance(cid, str) else f'#{i + 1}', 'raw': ch, 'cfg': None, 'error': None}
        try:
            if not valid_id(cid):
                raise ConfigError('id must be 1-64 lowercase letters, digits, - or _')
            if cid in seen:
                raise ConfigError(f'duplicate channel id {cid!r}')
            entry['cfg'] = {'id': cid, **validate_channel(ch)}
        except ConfigError as e:
            entry['error'] = str(e)
        seen.add(entry['id'])
        channels.append(entry)

    rules = []
    seen = set()
    for i, r in enumerate(raw.get('rules') or []):
        rid = r.get('id') if isinstance(r, dict) else None
        entry = {'id': rid if isinstance(rid, str) else f'#{i + 1}', 'raw': r, 'rule': None, 'error': None}
        try:
            if rid in seen:
                raise RuleError(f'duplicate rule id {rid!r}')
            entry['raw'], entry['rule'] = compile_rule(r)
        except RuleError as e:
            entry['error'] = str(e)
        seen.add(entry['id'])
        rules.append(entry)

    try:
        system = validate_system(raw.get('system') or {})
    except StoreError as e:
        errors.append(str(e))
        system = dict(DEFAULT_SYSTEM)
    try:
        services = validate_services(raw.get('services') or {})
    except StoreError as e:
        errors.append(str(e))
        services = validate_services({})
    try:
        settings = validate_settings(raw.get('settings') or {})
    except StoreError as e:
        errors.append(str(e))
        settings = dict(DEFAULT_SETTINGS)
    settings['eval_interval_s'] = parse_duration(settings['eval_interval'])
    return {'channels': channels, 'rules': rules, 'system': system, 'services': services,
            'settings': settings, 'errors': errors}


class ConfigStore:
    def __init__(self, path=None):
        self.path = path or CONFIG_FILE
        self._lock = threading.RLock()
        self._stamp = None
        self._raw = None
        self._compiled = None
        self._file_error = None

    def _stat(self):
        try:
            st = os.stat(self.path)
            return (st.st_mtime_ns, st.st_size)
        except FileNotFoundError:
            return None

    def _refresh(self):
        stamp = self._stat()
        if self._compiled is not None and stamp == self._stamp:
            return
        self._stamp = stamp
        if stamp is None:
            raw, err = {}, None
        else:
            try:
                with open(self.path) as f:
                    raw = json.load(f)
                if not isinstance(raw, dict):
                    raise ValueError('the top level must be a JSON object')
                err = None
            except (ValueError, OSError) as e:
                print(f'Notifications: ignoring unreadable {self.path}: {e}')
                raw, err = (self._raw or {}), f'{os.path.basename(self.path)} is not valid JSON: {e}'
        self._file_error = err
        self._raw = raw
        self._compiled = compile_config(raw)
        if err:
            self._compiled['errors'].insert(0, err)

    def get(self) -> dict:
        """The compiled config (re-read if the file changed). Treat as read-only."""
        with self._lock:
            self._refresh()
            return self._compiled

    def raw(self) -> dict:
        with self._lock:
            self._refresh()
            return copy.deepcopy(self._raw)

    def update(self, mutator):
        """Apply mutator(raw) to a copy of the file and save it. The mutator may
        return False to mean "no change". Returns the new compiled config."""
        with self._lock:
            self._refresh()
            if self._file_error:
                raise StoreError(f'{self._file_error}. Fix or remove the file first; saving now would overwrite it.')
            raw = copy.deepcopy(self._raw)
            if mutator(raw) is False:
                return self._compiled
            os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
            _atomic_write(self.path, raw, pretty=True)
            self._stamp = self._stat()
            self._raw = raw
            self._compiled = compile_config(raw)
            return self._compiled


class StateStore:
    def __init__(self, path=None):
        self.path = path or STATE_FILE
        self._lock = threading.RLock()
        self._data = None

    def _load(self):
        if self._data is not None:
            return self._data
        try:
            with open(self.path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError('bad shape')
        except FileNotFoundError:
            data = {}
        except (ValueError, OSError) as e:
            print(f'Notifications: starting from a fresh state, {self.path} unreadable: {e}')
            data = {}
        data.setdefault('rules', {})
        data.setdefault('rename_seq', None)
        data.setdefault('muted_until', None)
        data.setdefault('history', [])
        data.setdefault('services', {})
        self._data = data
        return data

    def _save(self):
        try:
            _atomic_write(self.path, self._data)
        except OSError as e:
            print(f'Notifications: saving {self.path} failed: {e}')

    # ------------------------------------------------------------ rules
    def rule_states(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._load()['rules'])

    def set_rule_states(self, states: dict):
        with self._lock:
            self._load()['rules'] = copy.deepcopy(states)
            self._save()

    def reset_rule(self, rule_id: str):
        with self._lock:
            if self._load()['rules'].pop(rule_id, None) is not None:
                self._save()

    def rename_seq(self):
        with self._lock:
            return self._load()['rename_seq']

    def set_rename_seq(self, seq: int):
        with self._lock:
            data = self._load()
            if data['rename_seq'] != seq:
                data['rename_seq'] = seq
                self._save()

    def remap_series(self, mapping: dict):
        with self._lock:
            changed = False
            for rs in self._load()['rules'].values():
                for old, new in mapping.items():
                    if old in rs:
                        st = rs.pop(old)
                        rs.setdefault(new, st)
                        changed = True
            if changed:
                self._save()

    # ------------------------------------------------------------ services
    def service_states(self) -> dict:
        with self._lock:
            return copy.deepcopy(self._load()['services'])

    def set_service_states(self, states: dict):
        with self._lock:
            self._load()['services'] = copy.deepcopy(states)
            self._save()

    # ------------------------------------------------------------ pause
    def muted_until(self):
        with self._lock:
            return self._load()['muted_until']

    def set_muted_until(self, t):
        with self._lock:
            self._load()['muted_until'] = t
            self._save()

    # ------------------------------------------------------------ history
    def history(self, limit=HISTORY_MAX) -> list:
        with self._lock:
            return copy.deepcopy(self._load()['history'][-limit:])

    def add_history(self, entry: dict):
        with self._lock:
            hist = self._load()['history']
            hist.append(copy.deepcopy(entry))
            del hist[:-HISTORY_MAX]
            self._save()

    def update_history(self, entry_id: str, fn):
        """fn(entry) mutates the history entry with that id, if it's still kept."""
        with self._lock:
            for entry in reversed(self._load()['history']):
                if entry.get('id') == entry_id:
                    fn(entry)
                    self._save()
                    return copy.deepcopy(entry)
            return None
