"""
What every weather-station source has in common (timeseries/ambient.py for
Ambient Weather Network, timeseries/wunderground.py for Weather Underground):
a gitignored config file of keys, a poller thread, readings recorded as a
node of series, and a history job. A subclass supplies the service's calls.

* **Config**: one JSON file per source, written by the UI (mode 0600: it
  holds keys), read on every use (hand edits apply), never overwritten when
  it isn't valid JSON (reported instead, 409 on a save). No file = off.
* **Series** follow the sensor-node model (timeseries/maintenance.py): each
  station is a node with its station id as the radio id (`node_id`) and the
  source's gateway, and each reading is `slug(node)_<sensor>_<measure>`. The
  node is found by (gateway, node_id), never by name, so a rename or merge
  in the Data dialog is followed. A new station gets DEFAULT_NODE ("Weather
  station"), numbered past a node of that name that belongs to something
  else. Registration is checked against the live list, so a node deleted in
  the Data dialog registers again with its next reading, like a gateway's.
* **History** runs as one job at a time in its own thread; progress is in
  days; samples are INSERT OR REPLACE on (id, time), so fetching again or
  overlapping live readings changes nothing.
"""
import json
import os
import threading
import time
from typing import Callable, Dict, List, Optional, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SourceError(ValueError):
    """A request the UI made that can't be done; the message is for people."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def slug(name: str) -> str:
    return name.lower().replace(' ', '_').replace('-', '_')


class StationSource:
    GATEWAY = ''               # external_timeseries.gateway of this source's series
    LABEL = ''                 # the service, for messages and thread names
    CONFIG_NAME = ''           # file under config/
    CONFIG_ENV = ''            # env var that overrides the path (tests)
    DEFAULT_NODE = 'Weather station'
    CATEGORY = 'Weather'
    MAX_BACKFILL_DAYS = 365
    AUTH_BACKOFF_S = 600       # wrong keys: wait this long (or for a config change)

    def __init__(self, db: Callable, config_path: Optional[str] = None,
                 clock: Callable[[], float] = time.time):
        self._db = db
        self.config_path = (config_path or os.environ.get(self.CONFIG_ENV)
                            or os.path.join(_ROOT, 'config', self.CONFIG_NAME))
        self.clock = clock
        self.sleep = time.sleep                # the history job's retry wait (tests shorten it)
        self._lock = threading.Lock()          # config + status
        self._record_lock = threading.Lock()   # series registration (poller + history job)
        self._wake = threading.Event()
        self._state = {'last_poll': None, 'last_ok': None, 'error': None}
        self._backfill: Optional[dict] = None
        self._thread = None

    # ------------------------------------------------------------ config
    def _read(self) -> Tuple[dict, Optional[str]]:
        """(config dict, error str or None). Missing file = empty config."""
        try:
            with open(self.config_path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return {}, None
        except (OSError, ValueError) as e:
            return {}, f'{os.path.basename(self.config_path)} isn’t valid JSON ({e}); fix or delete it'
        if not isinstance(raw, dict):
            return {}, f'{os.path.basename(self.config_path)} must hold a JSON object'
        return raw, None

    def _write(self, cfg: dict):
        _raw, err = self._read()
        if err:
            raise SourceError(err, 409)
        os.makedirs(os.path.dirname(self.config_path) or '.', exist_ok=True)
        tmp = self.config_path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump(cfg, f, indent=2)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.config_path)

    def _editable(self) -> dict:
        raw, err = self._read()
        if err:
            raise SourceError(err, 409)
        return dict(raw)

    # ------------------------------------------------------------ status
    def _mode(self, configured: bool, enabled: bool) -> str:
        state = self._state
        if not configured or not enabled:
            return 'off'
        if state['error'] and (not state['last_ok'] or state['error']['at'] >= state['last_ok']):
            return 'error'
        return 'ok' if state['last_ok'] else 'connecting'

    def _status_base(self, configured: bool, enabled: bool, poll_seconds: float) -> dict:
        _raw, err = self._read()
        with self._lock:
            mode = self._mode(configured, enabled)
            state = dict(self._state)
            backfill = dict(self._backfill) if self._backfill else None
        return {
            'configured': configured,
            'enabled': enabled,
            'state': mode,
            'error': state['error'],
            'last_poll': state['last_poll'],
            'last_ok': state['last_ok'],
            'poll_seconds': poll_seconds,
            'backfill': backfill,
            'config_error': err,
            'now': self.clock(),
        }

    def _set_error(self, code: str, message: str):
        with self._lock:
            self._state['error'] = {'code': code, 'message': message, 'at': self.clock()}

    def _set_ok(self):
        with self._lock:
            self._state['last_ok'] = self.clock()
            self._state['error'] = None

    def _mark_poll(self):
        with self._lock:
            self._state['last_poll'] = self.clock()

    def _reset_state(self):
        with self._lock:
            self._state.update(error=None, last_ok=None)

    # ------------------------------------------------------------ series
    def node_for(self, station_id: str, external: Optional[List[dict]] = None) -> str:
        """The node this station's series are under: where they already are
        (a rename in the Data dialog moves them, and node_id stays the station
        id), else the default name, numbered past nodes that belong to others."""
        external = self._db().list_external_timeseries() if external is None else external
        mine = [m for m in external if m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY
                and m.get('node')]
        if mine:
            return mine[0]['node']
        taken = {(m.get('node') or (m.get('tags') or [None])[0] or '').lower() for m in external
                 if not (m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY)}
        name, n = self.DEFAULT_NODE, 2
        while name.lower() in taken:
            name, n = f'{self.DEFAULT_NODE} {n}', n + 1
        return name

    @staticmethod
    def series_id(node: str, field) -> str:
        return f'{slug(node)}_{field.sensor}_{field.measure}'

    def store(self, station_id: str, samples: List[Tuple[float, Dict[str, float]]], fields: Dict[str, object]) -> int:
        """Record samples [(time, {field key: value})] of one station, for the
        fields given ({key: Field}, each with sensor, measure, label, units,
        group, description). Returns how many values were written."""
        db = self._db()
        external = db.list_external_timeseries()
        node = self.node_for(station_id, external)
        rows, seen = [], set()
        for t, values in samples:
            for key, v in values.items():
                if key in fields and v is not None:
                    rows.append({'timeseries_id': self.series_id(node, fields[key]), 'timestamp': t, 'value': v})
                    seen.add(key)
        if not rows:
            return 0
        known = {m['id']: m.get('node') for m in external}
        with self._record_lock:
            for key in seen:
                f = fields[key]
                sid = self.series_id(node, f)
                if known.get(sid) == node:
                    continue
                desc = (f.description + '. ' if f.description else '') + f'From {self.LABEL}.'
                db.register_external_timeseries(
                    sid, f'{node} {f.label}', f.units, category=self.CATEGORY,
                    tags=[node, self.LABEL.lower(), f.group.lower()], description=desc,
                    gateway=self.GATEWAY, node=node, node_id=station_id)
        db.insert_datapoints_batch(rows)
        return len(rows)

    # ------------------------------------------------------------ polling
    def poll_once(self) -> Optional[float]:
        """One poll. Returns how long to wait before the next (None = not running)."""
        raise NotImplementedError

    def wake(self):
        """Poll now (the config changed)."""
        self._wake.set()

    def _loop(self):
        while True:
            try:
                delay = self.poll_once()
            except Exception as e:
                print(f'{self.LABEL}: poll failed: {e}')
                delay = 60
            self._wake.wait(30 if delay is None else delay)
            self._wake.clear()

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name=self.LABEL, daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ history
    def _history_targets(self) -> List[object]:
        """The stations a history job covers (raises SourceError if none)."""
        raise NotImplementedError

    def _history_station(self, index: int, target, days: int):
        """Fetch one station's history; report with _progress()."""
        raise NotImplementedError

    def start_backfill(self, days) -> dict:
        if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= self.MAX_BACKFILL_DAYS):
            raise SourceError(f'days must be 1–{self.MAX_BACKFILL_DAYS}')
        with self._lock:
            if self._backfill and self._backfill.get('running'):
                raise SourceError('History is already being fetched.', 409)
        targets = self._history_targets()
        with self._lock:
            self._backfill = {'running': True, 'days': days, 'done': 0, 'total': days * len(targets),
                              'samples': 0, 'error': None, 'started_at': self.clock(), 'finished_at': None}
            job = dict(self._backfill)
        threading.Thread(target=self._backfill_run, args=(targets, days), name=f'{self.LABEL} history',
                         daemon=True).start()
        return job

    def _progress(self, done: Optional[int] = None, samples: int = 0):
        with self._lock:
            if done is not None:
                self._backfill['done'] = done
            self._backfill['samples'] += samples

    def _backfill_run(self, targets: List[object], days: int):
        error = None
        try:
            for i, target in enumerate(targets):
                self._history_station(i, target, days)
                self._progress(done=(i + 1) * days)
        except SourceError as e:
            error = str(e)
        except Exception as e:  # keep the reason for the UI
            error = getattr(e, 'message', None) or str(e)
        with self._lock:
            self._backfill.update(running=False, error=error, finished_at=self.clock())

    def _with_retries(self, call, error_cls):
        """call(), retrying a retriable error_cls twice (after its retry_after, else 2 s)."""
        for attempt in range(3):
            try:
                return call()
            except error_cls as e:
                if not e.retriable or attempt == 2:
                    raise
                self.sleep(e.retry_after or 2)
        return None
