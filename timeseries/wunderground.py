"""
Weather Underground as a data source: your own personal weather station's
readings (e.g. a Davis station that uploads to wunderground.com), recorded
as chart series every couple of minutes, plus history on request. For an
install whose station isn't on Ambient Weather (timeseries/ambient.py). The
API is utils/wunderground.py; the config file, node naming, recording and
history job are shared: timeseries/station_source.py.

* **Config** is `config/wunderground.json` (gitignored; schema in
  config/wunderground.json.example), written by the UI: {enabled, api_key,
  stations: {STATION_ID: {fields: [...]}}}. No file = off. A key is checked
  against a station (the API has no "my stations" call), so connecting takes
  the key and the station id together. The key never leaves the server.
* **Series**: each station is a node (default "Weather station") with its
  station id as the radio id and gateway "wunderground"; readings use the
  same sensor/measure names as Ambient Weather, so
  weather_station_outdoor_temperature either way. Pressure in hPa.
* **Polling**: current conditions per station every POLL_PER_STATION_S × the
  number of stations (one station: 720 requests a day of the key's reported
  ~1,500), recorded when newer than the last one. A station that hasn't
  reported for an hour answers nothing and is marked `missing`.
* **History**: today from the 1-day rapid history, then one request per past
  day (history/all, the station's own interval, usually 5 minutes), until
  the days asked for or 7 empty days in a row (the station's history ended).
"""
import threading
import time
from typing import Dict, List, Optional

from utils import wunderground as wu
from timeseries.station_source import SourceError, StationSource

GATEWAY = 'wunderground'
POLL_PER_STATION_S = 120
MAX_STATIONS = 4
EMPTY_DAYS_STOP = 7


class WundergroundSource(StationSource):
    GATEWAY = GATEWAY
    LABEL = 'Weather Underground'
    CONFIG_NAME = 'wunderground.json'
    CONFIG_ENV = 'COCKPIT_WU_CONFIG'

    def __init__(self, *a, **kw):
        super().__init__(*a, **kw)
        self._obs: Dict[str, dict] = {}            # station -> its latest current observation
        self._missing: set = set()                  # stations with no report in the last hour
        self._last_recorded: Dict[str, float] = {}

    # ------------------------------------------------------------ config
    def config(self) -> dict:
        raw, _err = self._read()
        stations = {}
        for sid, st in (raw.get('stations') if isinstance(raw.get('stations'), dict) else {}).items():
            nid = wu.normalize_station_id(sid)
            if nid and isinstance(st, dict):
                stations[nid] = st
        return {
            'enabled': raw.get('enabled') is True,
            'api_key': raw.get('api_key') if isinstance(raw.get('api_key'), str) else '',
            'stations': stations,
        }

    def poll_seconds(self, cfg: Optional[dict] = None) -> int:
        cfg = cfg or self.config()
        return POLL_PER_STATION_S * max(1, len(cfg['stations']))

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        cfg = self.config()
        configured = bool(cfg['api_key'] and cfg['stations'])
        out = self._status_base(configured, cfg['enabled'], self.poll_seconds(cfg))
        out.update(
            keys={'api_key': bool(cfg['api_key'])},
            stations=list(cfg['stations']),
            devices=[self._station_view(sid, cfg) for sid in cfg['stations']] if cfg['enabled'] else [],
            account_url=wu.KEYS_URL,
            max_stations=MAX_STATIONS,
        )
        return out

    def _station_view(self, sid: str, cfg: dict) -> dict:
        with self._lock:
            obs = self._obs.get(sid)
            missing = sid in self._missing
        node = self.node_for(sid)
        recording = self.fields_for(sid, obs, cfg)
        fields = []
        for f in (wu.present_fields(obs) if obs else []):
            fields.append({'key': f.key, 'label': f.label, 'group': f.group, 'units': f.units,
                           'value': f.value(obs), 'recording': f.key in recording, 'default': f.default,
                           'series_id': self.series_id(node, f), 'description': f.description})
        return dict(wu.station_summary(obs, sid), node=node, fields=fields, recording=len(recording),
                    missing=missing)

    # ------------------------------------------------------------ series
    def fields_for(self, sid: str, obs: Optional[dict], cfg: Optional[dict] = None) -> List[str]:
        """The readings to record: the station's saved pick, else the defaults it reports."""
        cfg = cfg or self.config()
        picked = (cfg['stations'].get(sid) or {}).get('fields')
        if isinstance(picked, list):
            return [k for k in picked if k in wu.FIELDS]
        if obs:
            return [f.key for f in wu.present_fields(obs) if f.default]
        return [f.key for f in wu.CATALOG if f.default]

    def record(self, sid: str, records: List[dict], past: bool = False, cfg: Optional[dict] = None) -> int:
        cfg = cfg or self.config()
        with self._lock:
            obs = self._obs.get(sid)
        fields = {k: wu.FIELDS[k] for k in self.fields_for(sid, obs, cfg)}
        samples = []
        for rec in records:
            t = wu.reading_time(rec)
            if t is not None:
                samples.append((t, {k: f.value(rec, past) for k, f in fields.items()}))
        return self.store(sid, samples, fields)

    # ------------------------------------------------------------ polling
    def poll_once(self) -> Optional[float]:
        cfg = self.config()
        if not (cfg['enabled'] and cfg['api_key'] and cfg['stations']):
            return None
        self._mark_poll()
        problem = None
        for sid in cfg['stations']:
            try:
                obs = wu.current(cfg['api_key'], sid)
            except wu.WuError as e:
                self._set_error(e.code, f'{sid}: {e.message}')
                if e.auth:
                    return self.AUTH_BACKOFF_S
                if e.retriable:
                    return e.retry_after or self.poll_seconds(cfg)
                problem = e
                continue
            with self._lock:
                if obs:
                    self._obs[sid] = obs
                    self._missing.discard(sid)
                else:
                    self._missing.add(sid)
            t = wu.reading_time(obs) if obs else None
            if t is None or t <= self._last_recorded.get(sid, 0):
                continue
            try:
                self.record(sid, [obs], cfg=cfg)
                self._last_recorded[sid] = t
            except Exception as e:  # a DB hiccup: try again next poll
                print(f'Weather Underground: recording {sid} failed: {e}')
        if problem is None:
            self._set_ok()
        return self.poll_seconds(cfg)

    # ------------------------------------------------------------ changes from the UI
    def test(self, api_key=None, station_id=None) -> dict:
        """What this key reads for that station (the saved key fills a blank). Raises SourceError."""
        key = (api_key or '').strip() or self.config()['api_key']
        if not key:
            raise SourceError('Enter your Weather Underground API key.')
        sid = wu.normalize_station_id(station_id)
        if not sid:
            raise SourceError('Enter a station ID, the letters and digits on your station’s page (e.g. KMTKALIS335).')
        try:
            obs = wu.current(key, sid)
        except wu.WuError as e:
            raise SourceError(e.message, 400 if not e.retriable else 502) from None
        if not obs:
            raise SourceError(f'Station {sid} hasn’t reported in the last hour, or that isn’t its ID. '
                              'Check it on wunderground.com.')
        with self._lock:
            self._obs[sid] = obs
        return dict(wu.station_summary(obs, sid), fields=len(wu.present_fields(obs)))

    def test_from(self, body: dict) -> dict:
        return {'station': self.test(body.get('api_key'), body.get('station_id'))}

    def update(self, body: dict) -> dict:
        """Save a change from the UI: {enabled?, api_key?, forget?,
        stations?: {ID: {} | {fields: [...] | null} | null}}. A new key is
        tried against a station first; a new station is tried with the key.
        Neither is saved if Weather Underground refuses it."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        cfg = self._editable()
        saved = {}
        for sid, st in (cfg.get('stations') if isinstance(cfg.get('stations'), dict) else {}).items():
            nid = wu.normalize_station_id(sid)
            if nid and isinstance(st, dict):
                saved[nid] = st
        if body.get('forget'):
            cfg.pop('api_key', None)
            cfg['enabled'] = False
        v = body.get('api_key')
        if v is not None and not isinstance(v, str):
            raise SourceError('api_key must be text')
        new_key = (v or '').strip()
        if new_key and (len(new_key) > 200 or any(c.isspace() for c in new_key)):
            raise SourceError('That doesn’t look like a Weather Underground API key.')
        key = new_key or cfg.get('api_key', '')
        had_stations = bool(saved)
        tested = False
        if 'stations' in body:
            changes = body['stations']
            if not isinstance(changes, dict):
                raise SourceError('stations must be an object')
            for raw_id, change in changes.items():
                sid = wu.normalize_station_id(raw_id)
                if not sid:
                    raise SourceError(f'“{str(raw_id)[:30]}” isn’t a station ID (letters and digits, e.g. KMTKALIS335).')
                if change is None:
                    saved.pop(sid, None)
                    continue
                if not isinstance(change, dict):
                    raise SourceError('stations must map a station ID to its settings')
                if sid not in saved:
                    if len(saved) >= MAX_STATIONS:
                        raise SourceError(f'Up to {MAX_STATIONS} stations: each costs ~720 requests a day '
                                          'of the key’s ~1,500.')
                    self.test(key, sid)
                    tested = True
                    saved[sid] = {}
                if 'fields' in change:
                    fields = change['fields']
                    if fields is None:
                        saved[sid].pop('fields', None)
                    elif not isinstance(fields, list) or any(k not in wu.FIELDS for k in fields):
                        raise SourceError('Unknown reading in fields')
                    else:
                        saved[sid] = dict(saved[sid], fields=list(dict.fromkeys(fields)))
        if new_key and not tested:
            if not saved:
                raise SourceError('Enter your station ID too: a key is checked against a station.')
            self.test(new_key, next(iter(saved)))
        if new_key:
            cfg['api_key'] = new_key
        if (new_key or (tested and not had_stations)) and 'enabled' not in body:
            cfg['enabled'] = True     # connecting (a key, or a first station for a saved key) starts it
        cfg['stations'] = saved
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                raise SourceError('enabled must be true or false')
            if body['enabled'] and not (cfg.get('api_key') and saved):
                raise SourceError('Enter a key and a station first.')
            cfg['enabled'] = body['enabled']
        if not saved:
            cfg['enabled'] = False
        self._write(cfg)
        with self._lock:
            for sid in list(self._obs):
                if sid not in saved:
                    self._obs.pop(sid, None)
                    self._missing.discard(sid)
        if not cfg.get('enabled'):
            self._reset_state()
        elif new_key:
            with self._lock:
                self._state['error'] = None
        self._last_recorded.clear()   # a new pick records the current reading at once
        self.wake()
        return self.status()

    # ------------------------------------------------------------ history
    def _history_targets(self) -> List[str]:
        cfg = self.config()
        if not (cfg['enabled'] and cfg['api_key'] and cfg['stations']):
            raise SourceError('Connect a station first.')
        return list(cfg['stations'])

    def _history_station(self, index: int, sid: str, days: int):
        empty = 0
        for back in range(days):
            cfg = self.config()
            if not cfg['enabled']:
                raise SourceError('Stopped: the source was turned off.')
            if back == 0:
                recs = self._with_retries(lambda: wu.today(cfg['api_key'], sid), wu.WuError)
            else:
                date = time.strftime('%Y%m%d', time.localtime(self.clock() - back * 86400))
                recs = self._with_retries(lambda: wu.history_day(cfg['api_key'], sid, date), wu.WuError)
            n = self.record(sid, recs or [], past=True, cfg=cfg) if recs else 0
            self._progress(done=index * days + back + 1, samples=n)
            empty = 0 if recs else empty + 1
            if empty >= EMPTY_DAYS_STOP:
                break           # nothing for a week: the station's history ends here


_source: Optional[WundergroundSource] = None
_source_lock = threading.Lock()


def get_source() -> WundergroundSource:
    global _source
    with _source_lock:
        if _source is None:
            from timeseries.routes import get_timeseries_db
            _source = WundergroundSource(get_timeseries_db)
        return _source


def set_source(src: Optional[WundergroundSource]):
    global _source
    _source = src


def start_wunderground():
    get_source().start()
