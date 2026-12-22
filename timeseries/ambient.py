"""
Ambient Weather Network as a data source: a personal weather station's
readings recorded as chart series, once a minute, plus history on request.
The API is utils/ambient_weather.py; the UI is Charts → Data → Sources
(static/data-sources.js); the routes are timeseries/source_routes.py.

The config file, node naming, recording and the history job are shared with
Weather Underground: timeseries/station_source.py.

* **Config**: one file per connected account, `config/sources/<id>.json`
  (gitignored; schema in config/ambient_weather.json.example), written by
  the UI: {type: "ambient", name?, enabled, application_key, api_key,
  devices: {mac: {fields?: [...], node?: "…"}}}. The keys never leave the
  server (status() only says whether each is set), and a blank key in an
  update keeps the saved one. Every station on the account is polled (its
  live values show in the picker), but only the readings chosen for it
  (`fields`) are recorded: none until the user picks.
* **Series**: each station is a node named after the station (the name set
  on ambientweather.net, e.g. "Many Lakes WS-2000"; "Weather station" if it
  has none) with its MAC address as the radio id (`node_id`) and gateway
  "ambient-weather"; a reading is `slug(node)_<sensor>_<measure>`, e.g.
  many_lakes_ws_2000_outdoor_temperature, "Many Lakes WS-2000 Outdoor
  Temperature".
* **Which readings**: the ones picked (devices[mac].fields); the catalog's
  defaults are only the picker's suggestion. Pressure is stored in hPa (the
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
from typing import Dict, List, Optional

from utils import ambient_weather as awn
from timeseries.station_source import SourceError, StationSource, slug  # noqa: F401 (re-exported)

GATEWAY = 'ambient-weather'
POLL_S = 60
AUTH_BACKOFF_S = 600
MAX_BACKFILL_DAYS = 365


class AmbientSource(StationSource):
    TYPE = 'ambient'
    GATEWAY = GATEWAY
    LABEL = 'Ambient Weather'
    STATIONS_KEY = 'devices'
    CONNECT_HINT = 'Enter both keys: an Application key and an API key.'
    AUTH_BACKOFF_S = AUTH_BACKOFF_S

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._last_recorded: Dict[str, float] = {}  # mac -> newest lastData time recorded
        self._devices: Dict[str, dict] = {}    # mac -> the API's device object (latest poll)

    # ------------------------------------------------------------ config
    def config(self) -> dict:
        raw, _err = self._read()
        return {
            'enabled': raw.get('enabled') is True,
            'application_key': raw.get('application_key') if isinstance(raw.get('application_key'), str) else '',
            'api_key': raw.get('api_key') if isinstance(raw.get('api_key'), str) else '',
            'devices': self.station_entries(raw),
        }

    def keys(self, app_key=None, api_key=None):
        """The keys to use: given ones, else the saved ones."""
        cfg = self.config()
        return (app_key or '').strip() or cfg['application_key'], (api_key or '').strip() or cfg['api_key']

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        cfg = self.config()
        configured = bool(cfg['application_key'] and cfg['api_key'])
        out = self._status_base(configured, cfg['enabled'], POLL_S)
        with self._lock:
            devices = list(self._devices.values())
        out.update(
            keys={'application_key': bool(cfg['application_key']), 'api_key': bool(cfg['api_key'])},
            devices=[self._device_view(d, cfg) for d in devices] if cfg['enabled'] else [],
            account_url=awn.ACCOUNT_URL,
        )
        return out

    def _device_view(self, device: dict, cfg: dict) -> dict:
        mac = device['macAddress']
        last = device.get('lastData') if isinstance(device.get('lastData'), dict) else {}
        external = self._db().list_external_timeseries()
        node = self.node_for(mac, external)
        recording = self.fields_for(mac, last, cfg)
        fields = []
        for f in awn.present_fields(last):
            fields.append({'key': f.key, 'label': f.label, 'group': f.group, 'units': f.units,
                           'value': f.value(last), 'recording': f.key in recording, 'default': f.default,
                           'series_id': self.series_id(node, f), 'description': f.description})
        return dict(awn.device_summary(device), id=mac, node=node, fields=fields, recording=len(recording),
                    setup=self.picked(cfg['devices'].get(mac)) is not None,
                    node_fixed=self.has_node(mac, external))

    # ------------------------------------------------------------ series
    def station_name(self, mac: str) -> Optional[str]:
        """The name the station was given on ambientweather.net."""
        with self._lock:
            device = self._devices.get(mac)
        return awn.device_summary(device)['name'] if device else None

    def station_location(self, mac: str) -> Optional[tuple]:
        """(lat, lon) the station was placed at on ambientweather.net, for the
        weather forecast (timeseries/forecast.py), which keeps it only to a
        tenth of a degree. Never sent to the browser (see device_summary)."""
        with self._lock:
            device = self._devices.get(mac)
        coords = (((device or {}).get('info') or {}).get('coords') or {}).get('coords') or {}
        lat, lon = coords.get('lat'), coords.get('lon')
        ok = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (lat, lon))
        return (float(lat), float(lon)) if ok else None

    def fields_for(self, mac: str, record: dict, cfg: Optional[dict] = None) -> List[str]:
        """The keys to record for a station: the ones picked for it (none until the user picks)."""
        cfg = cfg or self.config()
        picked = self.picked(cfg['devices'].get(mac))
        return [k for k in picked if k in awn.FIELDS] if picked else []

    def record(self, device: dict, records: List[dict], cfg: Optional[dict] = None) -> int:
        """Store readings ({dateutc, field: value, ...}) for one station.
        Returns how many samples were written."""
        cfg = cfg or self.config()
        mac = device['macAddress']
        last = device.get('lastData') if isinstance(device.get('lastData'), dict) else (records[0] if records else {})
        fields = {k: awn.FIELDS[k] for k in self.fields_for(mac, last, cfg)}
        samples = []
        for rec in records:
            t = awn.reading_time(rec)
            if t is not None:
                samples.append((t, {k: f.value(rec) for k, f in fields.items()}))
        return self.store(mac, samples, fields)

    # ------------------------------------------------------------ polling
    def poll_once(self) -> Optional[float]:
        cfg = self.config()
        if not (cfg['enabled'] and cfg['application_key'] and cfg['api_key']):
            return None
        self._mark_poll()
        try:
            devices = awn.list_devices(cfg['application_key'], cfg['api_key'])
        except awn.AmbientError as e:
            self._set_error(e.code, e.message)
            if e.auth:
                return AUTH_BACKOFF_S
            return e.retry_after or POLL_S
        with self._lock:
            self._devices = {d['macAddress']: d for d in devices}
        self._set_ok()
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

    def test_from(self, body: dict) -> dict:
        return {'devices': self.test(body.get('application_key'), body.get('api_key'))}

    def update(self, body: dict) -> dict:
        """Save a change from the UI: {name?, enabled?, application_key?,
        api_key?, forget?, devices?: {mac: {fields?: [...] | null, node?} |
        null}}. New keys are tried first; keys Ambient Weather refuses aren't
        saved. A station's null (or fields: null) stops recording it."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        cfg = self._editable()
        self._apply_name(cfg, body)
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
            saved = self.station_entries(cfg)
            for mac, d in devs.items():
                if not isinstance(mac, str) or not (d is None or isinstance(d, dict)):
                    raise SourceError('devices must map a station to its settings')
                entry = {} if d is None else self._apply_station(saved.get(mac) or {}, mac, d, awn.FIELDS)
                if entry:
                    saved[mac] = entry
                else:
                    saved.pop(mac, None)
            cfg['devices'] = saved
        self._write(cfg)
        if not cfg.get('enabled'):
            with self._lock:
                self._devices = {}
            self._reset_state()
        elif new_app or new_api:
            with self._lock:
                self._state['error'] = None
        self._last_recorded.clear()  # a new field pick records the current reading at once
        self.wake()
        return self.status()

    # ------------------------------------------------------------ history
    def _history_targets(self) -> List[dict]:
        cfg = self.config()
        if not (cfg['enabled'] and cfg['application_key'] and cfg['api_key']):
            raise SourceError('Connect a station first.')
        with self._lock:
            devices = list(self._devices.values())
        if not devices:
            raise SourceError('No station yet: wait for the first reading.', 409)
        devices = [d for d in devices if self.fields_for(d['macAddress'], {}, cfg)]
        if not devices:
            raise SourceError('Choose the readings to record first.', 409)
        return devices

    def _history_station(self, index: int, device: dict, days: int):
        """Page back through a station's history: each request ends just
        before the oldest record the last one returned (works for 5- and
        30-minute history alike), until `days` back or the station's history
        runs out. Progress is in days reached."""
        now_ms = int(self.clock() * 1000)
        stop_ms = now_ms - days * 86400 * 1000
        end_ms = now_ms
        for _request in range(days * 6 + 2):   # 30-min steps: ~6 days a request; a cap, not a plan
            cfg = self.config()
            if not cfg['enabled']:
                raise SourceError('Stopped: the source was turned off.')
            records = self._history_page(cfg, device['macAddress'], end_ms)
            times = [t for t in (awn.reading_time(r) for r in records) if t is not None]
            keep = [r for r in records if (awn.reading_time(r) or 0) * 1000 >= stop_ms]
            n = self.record(device, keep, cfg) if keep else 0
            oldest_ms = int(min(times) * 1000) if times else None
            reached = days if oldest_ms is None or oldest_ms <= stop_ms else \
                min(days, int((now_ms - oldest_ms) // (86400 * 1000)))
            self._progress(done=index * days + reached, samples=n)
            if oldest_ms is None or oldest_ms <= stop_ms or oldest_ms >= end_ms:
                break           # history ends here, or reached the start
            end_ms = oldest_ms - 1

    def _history_page(self, cfg: dict, mac: str, end_ms: int) -> List[dict]:
        return self._with_retries(
            lambda: awn.device_history(cfg['application_key'], cfg['api_key'], mac, end_ms=end_ms),
            awn.AmbientError) or []

