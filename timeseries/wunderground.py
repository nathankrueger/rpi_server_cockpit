"""
Weather Underground as a data source: your own personal weather station's
readings (e.g. a Davis station that uploads to wunderground.com), recorded
as chart series every couple of minutes, plus history on request. For an
install whose station isn't on Ambient Weather (timeseries/ambient.py). The
API is utils/wunderground.py; the config file, node naming, recording and
history job are shared: timeseries/station_source.py.

* **Config**: one file per key, `config/sources/<id>.json` (gitignored;
  schema in config/wunderground.json.example), written by the UI: {type:
  "wunderground", name?, enabled, api_key, stations: {STATION_ID: {fields?:
  [...], node?: "…"}}}. A key is checked against a station (the API has no
  "my stations" call), so connecting takes the key and the station id
  together. The key never leaves the server. A station is polled once added
  (its live values show in the picker), but only the readings chosen for it
  (`fields`) are recorded: none until the user picks.
* **Series**: each station is a node named after its station ID (unique,
  and what its owner knows it by: "KMTKALIS335 Outdoor Temperature"), with
  the station id as the radio id and gateway "wunderground"; readings use
  the same sensor/measure names as Ambient Weather (`<node>_outdoor_temperature`
  either way). Pressure in hPa.
* **Polling**: every station's current conditions once per polling period,
  recorded when newer than the last one. The period is the source's
  `poll_minutes` (set on its card; default DEFAULT_POLL_MIN_PER_STATION ×
  the stations, the 720 requests a day it always used), never shorter than
  keeps the polls within wu.MAX_REQUESTS_PER_DAY (wu.min_poll_minutes(): 1
  minute for one station, 2 for two, …): a faster one is refused, and a
  saved one that a new station makes too fast is raised to the floor. A
  station that hasn't reported for an hour answers nothing and is marked
  `missing`.
* **Request ledger** (RequestLedger): every request this process makes with
  a key (polls, history, the checks when a key or station is added) is
  counted over a rolling 24 hours, in `config/sources/.wu-<hash of the
  key>.requests` (so a restart, or removing and re-adding the source,
  doesn't forget them; the key itself is never in its name). A poll is
  refused once the day's count reaches the limit (never with a valid
  period alone); history and checks may only use what the polls leave
  (the limit minus the polls a day), and a history job that reaches that
  waits (`backfill.waiting_until`) and carries on as requests free up. If
  polling leaves nothing, history is refused at the start.
* **History**: today from the 1-day rapid history, then one request per past
  day (history/all, the station's own interval, usually 5 minutes), until
  the days asked for or 7 empty days in a row (the station's history ended).
"""
import hashlib
import json
import os
import math
import threading
import time
from typing import Dict, List, Optional, Tuple

from utils import wunderground as wu
from timeseries.station_source import SourceError, StationSource

GATEWAY = 'wunderground'
DEFAULT_POLL_MIN_PER_STATION = 2
MAX_POLL_MINUTES = 1440
MAX_STATIONS = 4
EMPTY_DAYS_STOP = 7
DAY_S = 86400
HISTORY_WAIT_STEP_S = 60     # a waiting history job re-checks (and notices being stopped) this often


class RequestLedger:
    """One key's requests over the last 24 hours, as [time, kind] ('poll',
    'history', 'check'), in a small file so a restart doesn't forget them.
    Shared by every source with that key in this process (ledger_for())."""

    def __init__(self, path: str, clock):
        self.path = path
        self.clock = clock
        self._lock = threading.Lock()
        self._times: List[Tuple[float, str]] = []
        try:
            with open(path) as f:
                raw = json.load(f)
            self._times = sorted((float(t), str(k)) for t, k in raw if isinstance(t, (int, float)))
        except (OSError, ValueError, TypeError):
            pass

    def _prune(self, now: float):
        cut = now - DAY_S
        i = 0
        while i < len(self._times) and self._times[i][0] <= cut:
            i += 1
        if i:
            del self._times[:i]

    def count(self, kinds=None) -> int:
        with self._lock:
            self._prune(self.clock())
            return sum(1 for _t, k in self._times if kinds is None or k in kinds)

    def free_at(self, limit: int, kinds=None) -> float:
        """When the count of `kinds` drops below `limit` (now if it's below)."""
        with self._lock:
            now = self.clock()
            self._prune(now)
            mine = [t for t, k in self._times if kinds is None or k in kinds]
            if len(mine) < limit:
                return now
            return mine[len(mine) - max(limit, 0)] + DAY_S if limit > 0 else now + DAY_S

    def add(self, kind: str):
        with self._lock:
            now = self.clock()
            self._prune(now)
            self._times.append((now, kind))
            self._save()

    def _save(self):
        try:
            os.makedirs(os.path.dirname(self.path) or '.', exist_ok=True)
            tmp = self.path + '.tmp'
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, 'w') as f:
                json.dump([[round(t, 1), k] for t, k in self._times], f)
            os.replace(tmp, self.path)
        except OSError as e:   # counting still works in memory
            print(f'Weather Underground: saving the request count failed: {e}')


_ledgers: Dict[str, RequestLedger] = {}
_ledgers_lock = threading.Lock()


def ledger_for(directory: str, api_key: str, clock) -> RequestLedger:
    path = os.path.join(directory, '.wu-' + hashlib.sha256(api_key.encode()).hexdigest()[:16] + '.requests')
    with _ledgers_lock:
        led = _ledgers.get(path)
        if led is None or led.clock is not clock:
            led = _ledgers[path] = RequestLedger(path, clock)
        return led


class WundergroundSource(StationSource):
    TYPE = 'wunderground'
    GATEWAY = GATEWAY
    LABEL = 'Weather Underground'
    STATIONS_KEY = 'stations'
    CONNECT_HINT = 'Enter your API key and a station ID.'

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
        pm = raw.get('poll_minutes')
        return {
            'enabled': raw.get('enabled') is True,
            'api_key': raw.get('api_key') if isinstance(raw.get('api_key'), str) else '',
            'stations': stations,
            'poll_minutes': pm if isinstance(pm, int) and not isinstance(pm, bool) and pm > 0 else None,
        }

    def poll_minutes(self, cfg: Optional[dict] = None) -> int:
        """The polling period in use: the saved one, else the default, never
        faster than the daily limit allows for the stations."""
        cfg = cfg or self.config()
        n = max(1, len(cfg['stations']))
        return max(cfg['poll_minutes'] or DEFAULT_POLL_MIN_PER_STATION * n, wu.min_poll_minutes(n))

    def poll_seconds(self, cfg: Optional[dict] = None) -> int:
        return 60 * self.poll_minutes(cfg)

    def polls_per_day(self, cfg: Optional[dict] = None) -> int:
        cfg = cfg or self.config()
        if not (cfg['enabled'] and cfg['stations']):
            return 0
        return wu.polls_per_day(len(cfg['stations']), self.poll_minutes(cfg))

    # ------------------------------------------------------------ the day's requests
    def _ledger(self, key: str) -> RequestLedger:
        return ledger_for(os.path.dirname(self.config_path) or '.', key, self.clock)

    def _spend(self, key: str, kind: str, cfg: Optional[dict] = None, record: bool = True):
        """Count one request with this key, or raise WuError('daily-limit') if
        it would go over: polls up to the limit, history and checks up to what
        the polls leave. record=False only checks (a key not yet known to be
        valid is counted once it is: a refused key has no quota to protect)."""
        led = self._ledger(key)
        limit, kinds = self._budget(kind, cfg)
        if led.count(kinds) >= limit:
            wait = max(1.0, led.free_at(limit, kinds) - self.clock())
            raise wu.WuError('daily-limit', f'Used the {wu.MAX_REQUESTS_PER_DAY:,} requests a day Weather Underground '
                             f'allows this key (or what polling leaves); the next is free in {_span(wait)}.',
                             retriable=True, retry_after=wait)
        if record:
            led.add(kind)

    def _budget(self, kind: str, cfg: Optional[dict] = None):
        if kind == 'poll':
            return wu.MAX_REQUESTS_PER_DAY, None
        return wu.MAX_REQUESTS_PER_DAY - self.polls_per_day(cfg), ('history', 'check')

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
            poll=self._poll_view(cfg),
        )
        return out

    def _poll_view(self, cfg: dict) -> dict:
        n = max(1, len(cfg['stations']))
        minutes = self.poll_minutes(cfg)
        return {
            'minutes': minutes,
            'saved': cfg['poll_minutes'],
            'default': max(DEFAULT_POLL_MIN_PER_STATION * n, wu.min_poll_minutes(n)),
            'min': wu.min_poll_minutes(n),
            'max': MAX_POLL_MINUTES,
            'per_day': wu.polls_per_day(n, minutes),
            'max_per_day': wu.MAX_REQUESTS_PER_DAY,
            'used_24h': self._ledger(cfg['api_key']).count() if cfg['api_key'] else 0,
        }

    def _station_view(self, sid: str, cfg: dict) -> dict:
        with self._lock:
            obs = self._obs.get(sid)
            missing = sid in self._missing
        external = self._db().list_external_timeseries()
        node = self.node_for(sid, external)
        recording = self.fields_for(sid, obs, cfg)
        fields = []
        for f in (wu.present_fields(obs) if obs else []):
            fields.append({'key': f.key, 'label': f.label, 'group': f.group, 'units': f.units,
                           'value': f.value(obs), 'recording': f.key in recording, 'default': f.default,
                           'series_id': self.series_id(node, f), 'description': f.description})
        return dict(wu.station_summary(obs, sid), node=node, fields=fields, recording=len(recording),
                    missing=missing, setup=self.picked(cfg['stations'].get(sid)) is not None,
                    node_fixed=self.has_node(sid, external))

    # ------------------------------------------------------------ series
    def station_name(self, sid: str) -> Optional[str]:
        """The station ID: unique, unlike its neighborhood name (often just the town)."""
        return sid

    def station_location(self, sid: str) -> Optional[tuple]:
        """(lat, lon) from the station's latest report, for the weather forecast
        (timeseries/forecast.py), which keeps it only to a tenth of a degree.
        Never sent to the browser (see wu.station_summary)."""
        with self._lock:
            obs = self._obs.get(sid) or {}
        lat, lon = obs.get('lat'), obs.get('lon')
        ok = all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in (lat, lon))
        return (float(lat), float(lon)) if ok else None

    def fields_for(self, sid: str, obs: Optional[dict], cfg: Optional[dict] = None) -> List[str]:
        """The readings to record: the ones picked for the station (none until the user picks)."""
        cfg = cfg or self.config()
        picked = self.picked(cfg['stations'].get(sid))
        return [k for k in picked if k in wu.FIELDS] if picked else []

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
                self._spend(cfg['api_key'], 'poll', cfg)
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
            self._spend(key, 'check', record=False)
            try:
                obs = wu.current(key, sid)
            except wu.WuError as e:
                if not e.auth and e.code != 'unreachable':
                    self._ledger(key).add('check')
                raise
            self._ledger(key).add('check')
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
        Neither is saved if Weather Underground refuses it. Also {name?} (the
        source's own) and a station's {node?} (its name on charts)."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        cfg = self._editable()
        self._apply_name(cfg, body)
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
                        raise SourceError(f'Up to {MAX_STATIONS} stations.')
                    self.test(key, sid)
                    tested = True
                    saved[sid] = {}
                saved[sid] = self._apply_station(saved[sid], sid, change, wu.FIELDS)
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
        if 'poll_minutes' in body:
            pm = body['poll_minutes']
            if pm is None:
                cfg.pop('poll_minutes', None)
            else:
                if isinstance(pm, bool) or not isinstance(pm, (int, float)) or pm != int(pm) or not 1 <= pm <= MAX_POLL_MINUTES:
                    raise SourceError(f'The polling period is a whole number of minutes, 1 to {MAX_POLL_MINUTES}.')
                floor = wu.min_poll_minutes(len(saved))
                if pm < floor:
                    n = max(1, len(saved))
                    raise SourceError(f'Every {floor} minute{"s" if floor > 1 else ""} at the fastest with '
                                      f'{n} station{"s" if n > 1 else ""}: Weather Underground allows '
                                      f'{wu.MAX_REQUESTS_PER_DAY:,} requests a day.')
                cfg['poll_minutes'] = int(pm)
        pm = cfg.get('poll_minutes')
        if isinstance(pm, int) and pm < wu.min_poll_minutes(len(saved)):
            cfg['poll_minutes'] = wu.min_poll_minutes(len(saved))   # a new station made it too fast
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
        picked = [sid for sid in cfg['stations'] if self.fields_for(sid, None, cfg)]
        if not picked:
            raise SourceError('Choose the readings to record first.', 409)
        if self._budget('history', cfg)[0] < 1:
            raise SourceError(f'Polling every {_minutes(self.poll_minutes(cfg))} uses all {wu.MAX_REQUESTS_PER_DAY:,} '
                              'requests a day Weather Underground allows: poll less often to fill in history.', 409)
        return picked

    def _history_call(self, fn):
        """fn() for the history job, once the day's budget has room: waits
        (backfill.waiting_until) for a request to free up when it hasn't."""
        def call():
            while True:
                cfg = self.config()
                if not cfg['enabled'] or self._stopped.is_set():
                    raise SourceError('Stopped: the source was turned off.')
                try:
                    self._spend(cfg['api_key'], 'history', cfg)
                    break
                except wu.WuError as e:
                    with self._lock:
                        self._backfill['waiting_until'] = self.clock() + e.retry_after
                    self.sleep(min(e.retry_after, HISTORY_WAIT_STEP_S))
            with self._lock:
                self._backfill['waiting_until'] = None
            return fn()
        return self._with_retries(call, wu.WuError)

    def _history_station(self, index: int, sid: str, days: int):
        empty = 0
        for back in range(days):
            cfg = self.config()
            if not cfg['enabled']:
                raise SourceError('Stopped: the source was turned off.')
            if back == 0:
                recs = self._history_call(lambda: wu.today(cfg['api_key'], sid))
            else:
                date = time.strftime('%Y%m%d', time.localtime(self.clock() - back * 86400))
                recs = self._history_call(lambda: wu.history_day(cfg['api_key'], sid, date))
            n = self.record(sid, recs or [], past=True, cfg=cfg) if recs else 0
            self._progress(done=index * days + back + 1, samples=n)
            empty = 0 if recs else empty + 1
            if empty >= EMPTY_DAYS_STOP:
                break           # nothing for a week: the station's history ends here



def _span(seconds: float) -> str:
    """"3 min", "2 h 5 min"."""
    m = max(1, round(seconds / 60))
    return f'{m} min' if m < 60 else f'{m // 60} h' + (f' {m % 60} min' if m % 60 else '')


def _minutes(n: int) -> str:
    return f'{n} minute' if n == 1 else f'{n} minutes'
