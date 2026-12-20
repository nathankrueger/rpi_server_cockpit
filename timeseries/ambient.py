"""
Ambient Weather Network as a data source: a personal weather station's
readings recorded as chart series, once a minute, plus history on request.
The API is utils/ambient_weather.py; the UI is Charts → Data → Sources
(static/data-sources.js); the routes are timeseries/source_routes.py.

* **Config** is `config/ambient_weather.json` (gitignored; schema in
  config/ambient_weather.json.example), written by the UI: {enabled,
  application_key, api_key, devices: {mac: {fields: [...]}}}. No file = off.
  The keys never leave the server (status() only says whether each is set),
  a blank key in an update keeps the saved one, and a file that isn't valid
  JSON is reported and never overwritten.
* **Series** follow the sensor-node model (timeseries/maintenance.py): each
  station is a node (default "Weather station", or "Weather station 2" if
  that name is taken by another node) with its MAC address as the radio id
  (`node_id`) and gateway "ambient-weather", and each reading is
  `slug(node)_<sensor>_<measure>`, e.g. weather_station_outdoor_temperature,
  named "Weather station Outdoor Temperature". So the Data dialog can rename
  it like any node, and the poller follows: it finds its series by node_id,
  not by name.
* **Which readings**: the catalog's defaults that the station reports, unless
  the UI picked a list (devices[mac].fields). Pressure is stored in hPa (the
  other sensors' unit), everything else in the station's own units.
* **Polling**: one GET /devices a minute records each station's lastData
  when it's newer than the last one recorded. Wrong keys stop polling for
  AUTH_BACKOFF_S (until the config changes); other failures retry next
  minute (or after the 429's Retry-After).
* **History** (backfill): pages back from now, each request ending just
  before the oldest record the last one returned (a day of 5-minute data or
  ~6 days of 30-minute data per request), until the days asked for or the
  station's history runs out, spaced by the client's 1 request/s throttle.
  Samples are idempotent (same id + time), so re-running a backfill or
  overlapping live readings changes nothing.
"""
import json
import os
import threading
import time
from typing import Callable, Dict, List, Optional

from utils import ambient_weather as awn

GATEWAY = 'ambient-weather'
DEFAULT_NODE = 'Weather station'
CATEGORY = 'Weather'
POLL_S = 60
AUTH_BACKOFF_S = 600
MAX_BACKFILL_DAYS = 365
_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(_ROOT, 'config', 'ambient_weather.json')


class SourceError(ValueError):
    """A request the UI made that can't be done; the message is for people."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def slug(name: str) -> str:
    return name.lower().replace(' ', '_').replace('-', '_')


class AmbientSource:
    def __init__(self, db: Callable, config_path: Optional[str] = None,
                 clock: Callable[[], float] = time.time):
        self._db = db
        self.config_path = config_path or os.environ.get('COCKPIT_AMBIENT_CONFIG') or DEFAULT_CONFIG
        self.clock = clock
        self.sleep = time.sleep                # the history job's retry wait (tests shorten it)
        self._lock = threading.Lock()          # config + status
        self._record_lock = threading.Lock()   # series registration (poller + history job)
        self._wake = threading.Event()
        self._last_recorded: Dict[str, float] = {}  # mac -> newest lastData time recorded
        self._devices: Dict[str, dict] = {}    # mac -> the API's device object (latest poll)
        self._state = {'last_poll': None, 'last_ok': None, 'error': None, 'paused_until': None}
        self._backfill: Optional[dict] = None
        self._thread = None

    # ------------------------------------------------------------ config
    def _read(self):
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

    def config(self) -> dict:
        raw, _err = self._read()
        devices = raw.get('devices') if isinstance(raw.get('devices'), dict) else {}
        return {
            'enabled': raw.get('enabled') is True,
            'application_key': raw.get('application_key') if isinstance(raw.get('application_key'), str) else '',
            'api_key': raw.get('api_key') if isinstance(raw.get('api_key'), str) else '',
            'devices': {m: d for m, d in devices.items() if isinstance(m, str) and isinstance(d, dict)},
        }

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

    def keys(self, app_key=None, api_key=None):
        """The keys to use: given ones, else the saved ones."""
        cfg = self.config()
        return (app_key or '').strip() or cfg['application_key'], (api_key or '').strip() or cfg['api_key']

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        cfg = self.config()
        _raw, err = self._read()
        with self._lock:
            state = dict(self._state)
            devices = dict(self._devices)
            backfill = dict(self._backfill) if self._backfill else None
        configured = bool(cfg['application_key'] and cfg['api_key'])
        if not configured or not cfg['enabled']:
            mode = 'off'
        elif state['error'] and (not state['last_ok'] or state['error']['at'] >= state['last_ok']):
            mode = 'error'
        elif state['last_ok']:
            mode = 'ok'
        else:
            mode = 'connecting'
        return {
            'configured': configured,
            'enabled': cfg['enabled'],
            'keys': {'application_key': bool(cfg['application_key']), 'api_key': bool(cfg['api_key'])},
            'state': mode,
            'error': state['error'],
            'last_poll': state['last_poll'],
            'last_ok': state['last_ok'],
            'poll_seconds': POLL_S,
            'devices': [self._device_view(d, cfg) for d in devices.values()] if cfg['enabled'] else [],
            'backfill': backfill,
            'config_error': err,
            'account_url': awn.ACCOUNT_URL,
            'now': self.clock(),
        }

    def _device_view(self, device: dict, cfg: dict) -> dict:
        mac = device['macAddress']
        last = device.get('lastData') if isinstance(device.get('lastData'), dict) else {}
        node = self.node_for(mac)
        recording = self.fields_for(mac, last, cfg)
        fields = []
        for f in awn.present_fields(last):
            fields.append({'key': f.key, 'label': f.label, 'group': f.group, 'units': f.units,
                           'value': f.value(last), 'recording': f.key in recording, 'default': f.default,
                           'series_id': self.series_id(node, f), 'description': f.description})
        return dict(awn.device_summary(device), node=node, fields=fields, recording=len(recording))

    # ------------------------------------------------------------ series
    def _external(self) -> List[dict]:
        return self._db().list_external_timeseries()

    def node_for(self, mac: str, external: Optional[List[dict]] = None) -> str:
        """The node this station's series are under: where they already are
        (a rename in the Data dialog moves them, and node_id stays the MAC),
        else the default name, numbered past nodes that belong to others."""
        external = self._external() if external is None else external
        mine = [m for m in external if m.get('node_id') == mac and m.get('gateway') == GATEWAY and m.get('node')]
        if mine:
            return mine[0]['node']
        taken = {(m.get('node') or (m.get('tags') or [None])[0] or '').lower() for m in external
                 if m.get('node_id') != mac}
        name, n = DEFAULT_NODE, 2
        while name.lower() in taken:
            name, n = f'{DEFAULT_NODE} {n}', n + 1
        return name

    @staticmethod
    def series_id(node: str, field) -> str:
        return f'{slug(node)}_{field.sensor}_{field.measure}'

    def fields_for(self, mac: str, record: dict, cfg: Optional[dict] = None) -> List[str]:
        """The keys to record for a station: its saved pick, else the defaults it reports."""
        cfg = cfg or self.config()
        picked = (cfg['devices'].get(mac) or {}).get('fields')
        if isinstance(picked, list):
            return [k for k in picked if k in awn.FIELDS]
        return [f.key for f in awn.present_fields(record) if f.default]

    def record(self, device: dict, records: List[dict], cfg: Optional[dict] = None) -> int:
        """Store readings ({dateutc, field: value, ...}) for one station.
        Returns how many samples were written."""
        cfg = cfg or self.config()
        mac = device['macAddress']
        last = device.get('lastData') if isinstance(device.get('lastData'), dict) else (records[0] if records else {})
        db = self._db()
        external = db.list_external_timeseries()
        node = self.node_for(mac, external)
        keys = self.fields_for(mac, last, cfg)
        fields = [awn.FIELDS[k] for k in keys]
        rows = []
        seen = set()
        for rec in records:
            t = awn.reading_time(rec)
            if t is None:
                continue
            for f in fields:
                v = f.value(rec)
                if v is not None:
                    rows.append({'timeseries_id': self.series_id(node, f), 'timestamp': t, 'value': v})
                    seen.add(f.key)
        if not rows:
            return 0
        # Registered = in the list now, under this node: a node deleted in the
        # Data dialog re-registers with the next reading, like a gateway's.
        known = {m['id']: m.get('node') for m in external}
        with self._record_lock:
            for key in seen:
                f = awn.FIELDS[key]
                sid = self.series_id(node, f)
                if known.get(sid) == node:
                    continue
                desc = (f.description + '. ' if f.description else '') + 'From Ambient Weather Network.'
                db.register_external_timeseries(
                    sid, f'{node} {f.label}', f.units, category=CATEGORY,
                    tags=[node, 'ambient weather', f.group.lower()], description=desc,
                    gateway=GATEWAY, node=node, node_id=mac)
        db.insert_datapoints_batch(rows)
        return len(rows)

    # ------------------------------------------------------------ polling
    def _set_error(self, e: awn.AmbientError):
        with self._lock:
            self._state['error'] = {'code': e.code, 'message': e.message, 'at': self.clock()}

    def poll_once(self) -> Optional[float]:
        """One poll. Returns how long to wait before the next (None = not running)."""
        cfg = self.config()
        if not (cfg['enabled'] and cfg['application_key'] and cfg['api_key']):
            return None
        with self._lock:
            self._state['last_poll'] = self.clock()
        try:
            devices = awn.list_devices(cfg['application_key'], cfg['api_key'])
        except awn.AmbientError as e:
            self._set_error(e)
            if e.auth:
                return AUTH_BACKOFF_S
            return e.retry_after or POLL_S
        with self._lock:
            self._devices = {d['macAddress']: d for d in devices}
            self._state['last_ok'] = self.clock()
            self._state['error'] = None
        for d in devices:
            last = d.get('lastData')
            t = awn.reading_time(last) if isinstance(last, dict) else None
            if t is None or t <= self._last_recorded.get(d['macAddress'], 0):
                continue
            try:
                self.record(d, [last], cfg)
                self._last_recorded[d['macAddress']] = t
            except Exception as e:  # a DB hiccup: try again next minute
                print(f'Ambient Weather: recording {d["macAddress"]} failed: {e}')
        return POLL_S

    def wake(self):
        """Poll now (the config changed)."""
        self._wake.set()

    def _loop(self):
        while True:
            try:
                delay = self.poll_once()
            except Exception as e:
                print(f'Ambient Weather: poll failed: {e}')
                delay = POLL_S
            self._wake.wait(30 if delay is None else delay)
            self._wake.clear()

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name='Ambient Weather', daemon=True)
        self._thread.start()

    # ------------------------------------------------------------ changes from the UI
    def test(self, app_key=None, api_key=None) -> List[dict]:
        """The stations these keys see (saved keys fill blanks). Raises SourceError."""
        app, api = self.keys(app_key, api_key)
        if not app or not api:
            raise SourceError('Enter both keys: an Application key and an API key.')
        try:
            devices = awn.list_devices(app, api)
        except awn.AmbientError as e:
            raise SourceError(e.message, 400 if not e.retriable else 502) from None
        return [dict(awn.device_summary(d), fields=len(awn.present_fields(d.get('lastData') or {})))
                for d in devices]

    def update(self, body: dict) -> dict:
        """Save a change from the UI: {enabled?, application_key?, api_key?,
        forget?, devices?: {mac: {fields: [...] | null}}}. New keys are tried
        first; keys Ambient Weather refuses aren't saved."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        raw, err = self._read()
        if err:
            raise SourceError(err, 409)
        cfg = dict(raw)
        if body.get('forget'):
            cfg.pop('application_key', None)
            cfg.pop('api_key', None)
            cfg['enabled'] = False
        for key in ('application_key', 'api_key'):
            v = body.get(key)
            if v is not None and not isinstance(v, str):
                raise SourceError(f'{key} must be text')
            if v and v.strip():
                if len(v.strip()) > 200 or any(c.isspace() for c in v.strip()):
                    raise SourceError('That doesn’t look like an Ambient Weather key.')
        new_app, new_api = (body.get('application_key') or '').strip(), (body.get('api_key') or '').strip()
        if new_app or new_api:
            app, api = new_app or cfg.get('application_key', ''), new_api or cfg.get('api_key', '')
            self.test(app, api)  # raises with Ambient Weather's reason
            cfg['application_key'], cfg['api_key'] = app, api
            if 'enabled' not in body:
                cfg['enabled'] = True
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                raise SourceError('enabled must be true or false')
            if body['enabled'] and not (cfg.get('application_key') and cfg.get('api_key')):
                raise SourceError('Enter both keys first.')
            cfg['enabled'] = body['enabled']
        if 'devices' in body:
            devs = body['devices']
            if not isinstance(devs, dict):
                raise SourceError('devices must be an object')
            saved = dict(cfg.get('devices') or {})
            for mac, d in devs.items():
                if not isinstance(mac, str) or not isinstance(d, dict):
                    raise SourceError('devices must map a station to its settings')
                fields = d.get('fields')
                if fields is None:
                    saved.pop(mac, None)
                    continue
                if not isinstance(fields, list) or any(k not in awn.FIELDS for k in fields):
                    raise SourceError('Unknown reading in fields')
                saved[mac] = dict(saved.get(mac) or {}, fields=list(dict.fromkeys(fields)))
            cfg['devices'] = saved
        self._write(cfg)
        with self._lock:
            if not cfg.get('enabled'):
                self._devices = {}
                self._state.update(error=None, last_ok=None)
            if new_app or new_api:
                self._state.update(error=None)
        self._last_recorded.clear()  # a new field pick records the current reading at once
        self.wake()
        return self.status()

    # ------------------------------------------------------------ history
    def start_backfill(self, days) -> dict:
        if isinstance(days, bool) or not isinstance(days, int) or not (1 <= days <= MAX_BACKFILL_DAYS):
            raise SourceError(f'days must be 1–{MAX_BACKFILL_DAYS}')
        cfg = self.config()
        if not (cfg['enabled'] and cfg['application_key'] and cfg['api_key']):
            raise SourceError('Connect a station first.')
        with self._lock:
            if self._backfill and self._backfill.get('running'):
                raise SourceError('History is already being fetched.', 409)
            devices = list(self._devices.values())
            if not devices:
                raise SourceError('No station yet: wait for the first reading.', 409)
            self._backfill = {'running': True, 'days': days, 'done': 0, 'total': days * len(devices),
                              'samples': 0, 'error': None, 'started_at': self.clock(), 'finished_at': None}
        threading.Thread(target=self._backfill_run, args=(devices, days), name='Ambient Weather history',
                         daemon=True).start()
        return dict(self._backfill)

    def _backfill_run(self, devices: List[dict], days: int):
        """Page back through each station's history: each request ends just
        before the oldest record the last one returned (works for 5- and
        30-minute history alike), until `days` back or the station's history
        runs out. Progress is in days reached."""
        error = None
        try:
            for i, device in enumerate(devices):
                now_ms = int(self.clock() * 1000)
                stop_ms = now_ms - days * 86400 * 1000
                end_ms = now_ms
                for _request in range(days * 6 + 2):   # 30-min steps: ~6 days a request; a cap, not a plan
                    cfg = self.config()
                    if not cfg['enabled']:
                        raise awn.AmbientError('stopped', 'Stopped: the source was turned off.')
                    records = self._history_page(cfg, device['macAddress'], end_ms)
                    times = [t for t in (awn.reading_time(r) for r in records) if t is not None]
                    keep = [r for r in records if (awn.reading_time(r) or 0) * 1000 >= stop_ms]
                    n = self.record(device, keep, cfg) if keep else 0
                    oldest_ms = int(min(times) * 1000) if times else None
                    reached = days if oldest_ms is None or oldest_ms <= stop_ms else \
                        min(days, int((now_ms - oldest_ms) // (86400 * 1000)))
                    with self._lock:
                        self._backfill['done'] = i * days + reached
                        self._backfill['samples'] += n
                    if oldest_ms is None or oldest_ms <= stop_ms or oldest_ms >= end_ms:
                        break           # history ends here, or reached the start
                    end_ms = oldest_ms - 1
                with self._lock:
                    self._backfill['done'] = (i + 1) * days
        except awn.AmbientError as e:
            error = e.message
        except Exception as e:  # keep the reason for the UI
            error = str(e)
        with self._lock:
            self._backfill.update(running=False, error=error, finished_at=self.clock())

    def _history_page(self, cfg: dict, mac: str, end_ms: int) -> List[dict]:
        sleep = self.sleep
        for attempt in range(3):
            try:
                return awn.device_history(cfg['application_key'], cfg['api_key'], mac, end_ms=end_ms)
            except awn.AmbientError as e:
                if not e.retriable or attempt == 2:
                    raise
                sleep(e.retry_after or 2)
        return []


_source: Optional[AmbientSource] = None


def get_source() -> AmbientSource:
    global _source
    if _source is None:
        from timeseries.routes import get_timeseries_db
        _source = AmbientSource(get_timeseries_db)
    return _source


def set_source(src: Optional[AmbientSource]):
    global _source
    _source = src


def start_ambient():
    get_source().start()
