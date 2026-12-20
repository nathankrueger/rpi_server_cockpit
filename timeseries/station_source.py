"""
What every weather-station source has in common (timeseries/ambient.py for
Ambient Weather Network, timeseries/wunderground.py for Weather Underground):
a gitignored config file of keys, a poller thread, readings recorded as a
node of series, and a history job. A subclass supplies the service's calls.

* **Instances**: any number of sources of each type, each its own JSON file
  under config/sources/ (timeseries/sources.py keeps the list), written by
  the UI (mode 0600: it holds keys), read on every use (hand edits apply),
  never overwritten when it isn't valid JSON (reported instead, 409 on a
  save). A file holds {type, name?, enabled, keys…, stations}; `name` is the
  card's own title, if the user gave one.
* **Nothing is recorded until it's chosen**: a station's entry gets
  `fields` (the readings to record) when the user picks them; until then it
  is polled for its live values (so the picker can show them) and nothing
  is stored. `fields: []` records nothing too.
* **Series** follow the sensor-node model (timeseries/maintenance.py): each
  station is a node with its station id as the radio id (`node_id`) and the
  source's gateway, and each reading is `slug(node)_<sensor>_<measure>`. The
  node is found by (gateway, node_id), never by name, so a rename or merge
  in the Data dialog is followed. A new station's node is the name the user
  typed when choosing its readings (`node` in its entry, checked like a
  rename: valid and not another node's), else the station's own
  (`station_name()`: Ambient Weather's station name, Weather Underground's
  station ID), made a valid node name (`node_name()`: letters, digits,
  spaces, - and _, ≤32), DEFAULT_NODE ("Weather station") when the station
  has no usable name, numbered past a node of that name that belongs to
  something else ("KMTKALIS335 2"). Once its series exist, renaming is the
  Data dialog's job (it moves them). Registration is checked against the live list, so a node deleted in
  the Data dialog registers again with its next reading, like a gateway's.
* **History** runs as one job at a time in its own thread; progress is in
  days; samples are INSERT OR REPLACE on (id, time), so fetching again or
  overlapping live readings changes nothing.
"""
import json
import os
import re
import threading
import time
import unicodedata
from typing import Callable, Dict, List, Optional, Tuple

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class SourceError(ValueError):
    """A request the UI made that can't be done; the message is for people."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def slug(name: str) -> str:
    return name.lower().replace(' ', '_').replace('-', '_')


NODE_MAX = 32                  # timeseries/maintenance.py NODE_NAME_RE


def node_name(text, limit: int = NODE_MAX) -> str:
    """A station's own name made into a valid node name (maintenance's
    ^[A-Za-z0-9 _-]{1,32}$): accents dropped, anything else a space, spaces
    collapsed, cut at a word to `limit`. '' when nothing is left."""
    if not isinstance(text, str):
        return ''
    text = unicodedata.normalize('NFKD', text).encode('ascii', 'ignore').decode()
    text = ' '.join(re.sub(r'[^A-Za-z0-9 _-]+', ' ', text).split())
    if len(text) > limit:
        cut = text[:limit + 1].rsplit(' ', 1)[0] if ' ' in text[:limit + 1] else text[:limit]
        text = cut[:limit].rstrip(' _-')
    return text.strip(' _-')


class StationSource:
    TYPE = ''                  # the source type: its key in sources.TYPES and in the config file
    GATEWAY = ''               # external_timeseries.gateway of this source's series
    LABEL = ''                 # the service, for messages and thread names
    STATIONS_KEY = 'stations'  # the config key holding {station id: {fields?, node?}}
    DEFAULT_NODE = 'Weather station'
    NAME_MAX = 40              # a source's own name (the card title)
    CONNECT_HINT = 'Enter the keys first.'
    CATEGORY = 'Weather'
    MAX_BACKFILL_DAYS = 365
    AUTH_BACKOFF_S = 600       # wrong keys: wait this long (or for a config change)

    def __init__(self, db: Callable, config_path: str, source_id: Optional[str] = None,
                 clock: Callable[[], float] = time.time):
        self._db = db
        self.config_path = config_path
        self.source_id = source_id or self.TYPE
        self.clock = clock
        self.sleep = time.sleep                # the history job's retry wait (tests shorten it)
        self._lock = threading.Lock()          # config + status
        self._record_lock = threading.Lock()   # series registration (poller + history job)
        self._wake = threading.Event()
        self._state = {'last_poll': None, 'last_ok': None, 'error': None}
        self._backfill: Optional[dict] = None
        self._thread = None
        self._stopped = threading.Event()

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
        cfg = dict(cfg, type=self.TYPE)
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

    def exists(self) -> bool:
        return os.path.exists(self.config_path)

    def custom_name(self) -> Optional[str]:
        raw, _err = self._read()
        name = raw.get('name')
        return name if isinstance(name, str) and name.strip() else None

    def _apply_name(self, cfg: dict, body: dict):
        """A source's own name from an update ({name: '…'}; '' or null drops it)."""
        if 'name' not in body:
            return
        name = body['name']
        if name is not None and not isinstance(name, str):
            raise SourceError('name must be text')
        name = ' '.join((name or '').split())
        if len(name) > self.NAME_MAX:
            raise SourceError(f'Names are up to {self.NAME_MAX} characters.')
        if name:
            cfg['name'] = name
        else:
            cfg.pop('name', None)

    def station_entries(self, cfg: Optional[dict] = None) -> Dict[str, dict]:
        """{station id: its entry} from the config."""
        raw = cfg if cfg is not None else self._read()[0]
        entries = raw.get(self.STATIONS_KEY)
        return {k: v for k, v in entries.items() if isinstance(k, str) and isinstance(v, dict)} \
            if isinstance(entries, dict) else {}

    @staticmethod
    def picked(entry: Optional[dict]) -> Optional[List[str]]:
        """The readings chosen for a station, or None while none have been."""
        fields = (entry or {}).get('fields')
        return fields if isinstance(fields, list) else None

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
            'id': self.source_id,
            'type': self.TYPE,
            'label': self.LABEL,
            'name': self.custom_name(),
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
        id), else the station's own name (or the default), numbered past
        nodes that belong to others."""
        external = self._db().list_external_timeseries() if external is None else external
        mine = [m for m in external if m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY
                and m.get('node')]
        if mine:
            return mine[0]['node']
        # by id form: "Many-Lakes" and "many lakes" would share series ids
        taken = {slug(m.get('node') or (m.get('tags') or [None])[0] or '') for m in external
                 if not (m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY)}
        base = node_name(self.preferred_node(station_id)) or self.DEFAULT_NODE
        name, n = base, 2
        while slug(name) in taken:
            suffix = f' {n}'
            name, n = f'{node_name(base, NODE_MAX - len(suffix)) or self.DEFAULT_NODE}{suffix}', n + 1
        return name

    def has_node(self, station_id: str, external: Optional[List[dict]] = None) -> bool:
        """Whether this station's series exist yet (then renaming moves them: the Data dialog)."""
        external = self._db().list_external_timeseries() if external is None else external
        return any(m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY for m in external)

    def preferred_node(self, station_id: str) -> Optional[str]:
        """The name a new station's node starts from: the name the user gave
        it, else the station's own."""
        custom = self.station_entries().get(station_id, {}).get('node')
        return custom if isinstance(custom, str) and custom.strip() else self.station_name(station_id)

    def station_name(self, station_id: str) -> Optional[str]:
        """The station's own name, as the service has it (None = DEFAULT_NODE). Sources override it."""
        return None

    def check_node_name(self, station_id: str, name, external: Optional[List[dict]] = None) -> Optional[str]:
        """A name the user typed for a station's node: valid, and not another
        node's (by series id form, which is what would collide). None = clear it."""
        if name is None or (isinstance(name, str) and not name.strip()):
            return None
        if not isinstance(name, str):
            raise SourceError('node must be text')
        name = ' '.join(name.split())
        if not re.fullmatch(r'[A-Za-z0-9 _-]{1,%d}' % NODE_MAX, name):
            raise SourceError(f'Names can use letters, digits, spaces, - and _, up to {NODE_MAX} characters.')
        external = self._db().list_external_timeseries() if external is None else external
        mine = [m for m in external if m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY]
        if mine and (mine[0].get('node') or '') != name:
            raise SourceError(f'Its series already exist as “{mine[0].get("node")}”: rename it under Nodes, which moves them.')
        taken = {slug(m.get('node') or (m.get('tags') or [None])[0] or '') for m in external
                 if not (m.get('node_id') == station_id and m.get('gateway') == self.GATEWAY)}
        if slug(name) in taken:
            raise SourceError(f'“{name}” is already a node’s name; pick another (you can merge them under Nodes later).')
        return name

    def _apply_station(self, entry: dict, station_id: str, change: dict, catalog: Dict[str, object]) -> dict:
        """A station's entry after a change {fields?: [...] | null, node?: '…'}."""
        entry = dict(entry)
        if 'fields' in change:
            fields = change['fields']
            if fields is None:
                entry.pop('fields', None)
            elif not isinstance(fields, list) or any(not isinstance(k, str) or k not in catalog for k in fields):
                raise SourceError('Unknown reading in fields')
            else:
                entry['fields'] = list(dict.fromkeys(fields))
        if 'node' in change:
            node = self.check_node_name(station_id, change['node'])
            if node:
                entry['node'] = node
            else:
                entry.pop('node', None)
        return entry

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
        while not self._stopped.is_set():
            try:
                delay = self.poll_once()
            except Exception as e:
                print(f'{self.LABEL} ({self.source_id}): poll failed: {e}')
                delay = 60
            self._wake.wait(30 if delay is None else delay)
            self._wake.clear()

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name=f'{self.LABEL} ({self.source_id})', daemon=True)
        self._thread.start()

    def stop(self):
        """Stop polling for good (the source was removed); a history job stops at its next page."""
        self._stopped.set()
        self._wake.set()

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
        threading.Thread(target=self._backfill_run, args=(targets, days), name=f'{self.LABEL} ({self.source_id}) history',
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
