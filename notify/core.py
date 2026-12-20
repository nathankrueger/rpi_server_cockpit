"""Wires the notification pieces together: one NotifyService per process.

    config  ConfigStore   config/notifications.json   (what you declared)
    state   StateStore    notify_state.json           (what the server remembers)
    dispatcher            outbox → channels            (notify/dispatcher.py)
    engine                threshold rules              (notify/alerts.py)
    services              service down / restart alerts (notify/services.py)
    system                reboot detection, dashboard restarts, heartbeat (notify/system.py)

Data access goes through injectable callables (db / meta / renames), so tests
run the whole thing against a temp TimeseriesDB, and importing this module
never opens the live timeseries.db (the default getters import timeseries
lazily, only once something actually reads data).
"""
import atexit
import threading
import time

from . import host_state
from .alerts import STATE_RANK, AlertEngine, RuleError, backtest, compile_rule, compute_reading, enters
from .channels import channel_types, redact
from .dispatcher import Dispatcher
from .services import ServiceWatcher
from .store import ConfigStore, StateStore
from .system import SystemMonitor

BACKTEST_MAX_ROWS = 400_000
START_DELAY_S = 10


def _call_blocking(fn, *args, **kwargs):
    from utils.subprocess_helper import call_blocking
    return call_blocking(fn, *args, **kwargs)


def _default_db():
    from timeseries.routes import get_timeseries_db
    return get_timeseries_db()


def _default_builtin_meta():
    from timeseries.config import get_timeseries_info
    return get_timeseries_info()


def _default_renames(seq):
    from timeseries.data_routes import get_maintenance
    return get_maintenance().renames_since(seq)


class NotifyService:
    def __init__(self, config_path=None, state_path=None, host_state_path=None, *,
                 db=None, builtin_meta=None, renames=None, sending_enabled=None, watcher=None):
        self.config = ConfigStore(config_path)
        self.state = StateStore(state_path)
        self.dispatcher = Dispatcher(self, enabled=sending_enabled)
        self.engine = AlertEngine(self)
        self.services = ServiceWatcher(self, **(watcher or {}))
        self.system = SystemMonitor(self, host_state_path)
        self.host_state_path = host_state_path
        self._db = db or _default_db
        self._builtin_meta = builtin_meta or _default_builtin_meta
        self._renames = renames or _default_renames
        self._started = False

    # ------------------------------------------------------------ plumbing
    def notify(self, n):
        return self.dispatcher.submit(n)

    def db(self):
        return self._db()

    def series_meta(self) -> dict:
        meta = {m['id']: {'name': m.get('name'), 'units': m.get('units')} for m in self._builtin_meta()}
        for m in _call_blocking(self.db().list_external_timeseries):
            meta.setdefault(m['id'], {'name': m.get('name'), 'units': m.get('units')})
        store = getattr(self.db(), 'derived', None)  # formula series (timeseries/derived.py)
        for d in (_call_blocking(store.list) if store else []):
            meta.setdefault(d['id'], {'name': d.get('name'), 'units': d.get('units')})
        return meta

    def renames_since(self, seq):
        return self._renames(seq)

    def read_series(self, sid, rule, now):
        db = self.db()
        if rule.op == 'stale':
            return _call_blocking(db.query_latest, sid, 1)
        return _call_blocking(db.query_range, sid, now - rule.lookback, now)

    def history_rows(self, sid, rule, start, end):
        db = self.db()
        rows = _call_blocking(db.query_range, sid, start - rule.lookback, end)
        if rule.op == 'stale':
            before = _call_blocking(db.query_before, sid, start)
            if before:
                rows = [before] + rows
        return rows

    # ------------------------------------------------------------ views
    def rules_view(self) -> list:
        status = self.engine.status()
        out = []
        for entry in self.config.get()['rules']:
            rule = entry['rule']
            per = status.get(entry['id'], {})
            if entry['error']:
                state = 'error'
            elif rule and not rule.enabled:
                state = 'disabled'
            else:
                states = [s.get('state', 'ok') for s in per.values()] or ['ok']
                state = min(states, key=lambda s: STATE_RANK.get(s, 9))
            raw = entry['raw'] if isinstance(entry['raw'], dict) else {}
            out.append({**raw, 'id': entry['id'], 'error': entry['error'], 'state': state, 'status': per})
        return out

    def channels_view(self) -> list:
        out = []
        for c in self.config.get()['channels']:
            if c['cfg']:
                out.append({**redact(c['cfg']), 'error': None})
            else:
                raw = c['raw'] if isinstance(c['raw'], dict) else {}
                base = {k: raw[k] for k in ('type', 'name', 'enabled') if k in raw}
                base['id'] = c['id']
                out.append({**redact(base), 'error': c['error']})
        return out

    def rules_summary(self) -> dict:
        """What the Charts page needs to draw threshold lines and bells."""
        cfg = self.config.get()
        return {'rules': self.rules_view(), 'channels': len([c for c in cfg['channels'] if c['cfg'] and c['cfg']['enabled']]),
                'muted_until': self.muted_until(), 'evaluated_at': self.engine.last_eval}

    def muted_until(self):
        t = self.state.muted_until()
        return t if t and t > time.time() else None

    def overview(self, history_limit=100) -> dict:
        cfg = self.config.get()
        return {
            'rules': self.rules_view(),
            'channels': self.channels_view(),
            'channel_types': channel_types(),
            'system': cfg['system'],
            'services': self.services.view(),
            'settings': {k: v for k, v in cfg['settings'].items() if k != 'eval_interval_s'},
            'errors': cfg['errors'],
            'muted_until': self.muted_until(),
            'sending_enabled': self.dispatcher.enabled,
            'history': list(reversed(self.state.history(history_limit))),
            'host': self.system.info(),
            'evaluated_at': self.engine.last_eval,
        }

    # ------------------------------------------------------------ preview
    def preview(self, raw_rule, days=7, now=None) -> dict:
        """Validate a draft rule, read its current value and replay the last
        `days` days. Never writes anything."""
        now = time.time() if now is None else now
        try:
            clean, rule = compile_rule(raw_rule, rule_id=(raw_rule or {}).get('id') or 'preview')
        except RuleError as e:
            return {'valid': False, 'error': str(e)}
        meta = self.series_meta()
        current = {}
        rows_by_series = {}
        start = now - days * 86400
        total = 0
        for sid in rule.series:
            if sid not in meta:
                current[sid] = {'missing': True}
                continue
            rows = self.history_rows(sid, rule, start, now)
            total += len(rows)
            if total > BACKTEST_MAX_ROWS:
                return {'valid': True, 'rule': clean, 'current': current,
                        'backtest_error': f'Too much data to replay {days} days; try a shorter span.'}
            rows_by_series[sid] = rows
            value = compute_reading(rule, rows, now)
            current[sid] = {'value': value, 'name': meta[sid]['name'], 'units': meta[sid]['units'],
                            'breached': None if value is None else enters(rule, value)}
        result = backtest(rule, rows_by_series, start, now)
        return {'valid': True, 'rule': clean, 'current': current, 'backtest': result, 'days': days}

    # ------------------------------------------------------------ run
    def start(self):
        if self._started:
            return
        self._started = True
        # Under gunicorn only the master marks a clean stop (gunicorn.conf.py
        # on_exit): a worker gunicorn kills for hanging also runs atexit.
        if not host_state.is_gunicorn_worker():
            atexit.register(host_state.mark_clean_stop, self.host_state_path)

        def delayed(fn):
            def run():
                time.sleep(START_DELAY_S)
                fn()
            return run

        for name, target in (('Notification Dispatcher', self.dispatcher.run_forever),
                             ('Alert Engine', delayed(self.engine.run_forever)),
                             ('Service Watcher', self.services.run_forever),
                             ('Host State Monitor', self.system.run_forever)):
            threading.Thread(target=target, daemon=True, name=name).start()
            print(f'Started background thread: {name}')


_service = None
_service_lock = threading.Lock()


def get_service() -> NotifyService:
    global _service
    with _service_lock:
        if _service is None:
            _service = NotifyService()
        return _service


def set_service(svc):
    """Swap the process-wide service (tests)."""
    global _service
    with _service_lock:
        _service = svc
