"""
Weather forecasts for places: Open-Meteo (utils/open_meteo.py), asked a few
times a day, for the "Predict from weather" analysis (weather.py) and the
Sources tab of Charts → Data. Any number of places (up to MAX_PLACES), since
sensors can report from more than one; a prediction says which one its sensor
is at. They're kept in one file, config/forecast.json (gitignored, 0600;
COCKPIT_FORECAST_CONFIG for tests):
{places: [{id, name, latitude, longitude, place, series, enabled}]}. The first
version's file (one place, its settings at the top level) reads as a place
with the id FIRST_ID and is written the new way by its first change.

* **A place** has a name, a location and, if there is one, `series`: a
  thermometer outdoors there (a weather station's). The forecast is checked
  against it, and analyses use it as the outside. **Without one**, the
  weather model's own recent past (its latest runs' temperature for each past
  hour) is the outside (`outlook()['past']`): a space is then fitted to the
  same model its forecast comes from, which takes up the model's own bias.
  Checked on two sensors (2026-11-26 to 12-22, RMS °F at 1 / 3 / 5 / 7 days):
  the closet 0.70 / 0.77 / 1.08 / 1.23 without against 0.56 / 0.65 / 0.74 /
  1.10 with the station, the garage 1.65 / 2.15 / 2.64 / 3.42 against 1.67 /
  1.98 / 2.11 / 2.86.
* `place` is 'station' when the location is the station's own (its source's
  `station_location()`) or 'typed'. **Either way it's kept to a tenth of a
  degree** (about 10 km): all Open-Meteo is sent, on disk and in the browser.
* **Ids are random and never used again**, so a prediction for a place that was
  removed can't quietly become one for another (weather.py refuses it).
* **What's kept** per place, in memory only (a restart asks again):
  - the forecast every REFRESH_S: NOAA's National Blend of Models (NBM, ~11
    days), ECMWF and GFS;
  - ECMWF's 51-run ensemble every ENSEMBLE_REFRESH_S (15 days);
  - once a day, how far off the leading model has been, by how many days
    ahead (Previous Runs API): over the last VERIFY_DAYS against the station's
    hourly means, or without a station against what it said on the day itself;
    and, without a station, its past (HISTORY_DAYS).
* **Which forecast** (`outlook()`): the leading model, the first of MODELS that
  covers the place, carried on by the ensemble's mean (else ECMWF, else GFS)
  shifted to meet it. NBM covers the lower 48 states and southern Canada;
  elsewhere ECMWF leads (the closet as if it were elsewhere: 0.82 / 0.88 /
  1.16 / 1.60 without a station). Used as it comes: a correction learned from
  the last weeks made NBM worse past a few days (the error moves with the
  weather), and taking ECMWF's mean bias at the station out made the closet's
  week ahead 3.16 instead of 1.76.
* **How sure**: the ensemble's 51 runs, each run's difference from their
  mean added to that forecast. Ensembles are too sure near the ground, so the
  differences are widened, per day ahead, to the measured misses above (never
  narrowed; at most MAX_WIDEN).
* Like the station sources: a thread per place ("Weather forecast (<id>)"),
  woken by a change; errors are kept for the card and retried (Retry-After if
  given). About 13 requests a day per place, of the 10,000 Open-Meteo allows.
"""
import json
import math
import os
import secrets
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from utils import local_weather
from utils import open_meteo as om
from utils.subprocess_helper import call_blocking
from timeseries.station_source import _ROOT, SourceError

HOUR = 3600.0
DAY = 86400.0
FIRST_ID = 'first'          # the place of the first version's file, which had only one
FIRST_NAME = 'Home'         # what it's called until it's named
NAME_MAX = 40
MAX_PLACES = 20
NEAR_KM = 30.0              # how close a place is to the weather tile's town to stand in for it
HISTORY_DAYS = 155          # a model's past, for a place without a station: weather.py's warm-up + the most it learns from


def temp_unit(units) -> Optional[str]:
    """'F', 'C' or None (not a temperature)."""
    u = str(units or '').strip().lower().replace('°', '').replace('deg', '').strip()
    return 'F' if u in ('f', 'fahrenheit') else 'C' if u in ('c', 'celsius') else None


def from_c(v: float, unit: str) -> float:
    return v * 1.8 + 32 if unit == 'F' else v


def to_c(v: float, unit: str) -> float:
    return (v - 32) / 1.8 if unit == 'F' else v


def _km(lat1, lon1, lat2, lon2) -> float:
    """Close enough over the few dozen km it's asked about."""
    dlon = (lon2 - lon1 + 180) % 360 - 180
    return 111.2 * math.hypot(lat2 - lat1, dlon * math.cos(math.radians((lat1 + lat2) / 2)))


def _date(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%d')


class Place:
    """One place's forecast: what's fetched for it, and what that says
    (`outlook()`). Its settings are `Places`' to keep: `config()` reads them."""
    LABEL = 'Weather forecast'
    REFRESH_S = 3 * HOUR
    ENSEMBLE_REFRESH_S = 6 * HOUR
    VERIFY_REFRESH_S = DAY
    VERIFY_DAYS = 60
    RETRY_S = 15 * 60
    MODELS = (om.NBM, om.ECMWF, om.GFS)     # the first that covers a place leads there
    MAX_WIDEN = 4.0
    JOIN_HOURS = 48             # how much of the leading model's end the carrying-on forecast is matched to

    def __init__(self, place_id: str, places: 'Places'):
        self.id = place_id
        self._places = places
        self.clock = places.clock
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread = None
        self._state = {'last_poll': None, 'last_ok': None, 'error': None}
        self.version = 0                    # goes up when what outlook() says may have changed
        self._forecast: Optional[dict] = None
        self._ensemble: Optional[dict] = None
        self._verify: Optional[dict] = None
        self._past: Dict[float, float] = {}     # the leading model's past, without a station
        self._for = None        # the (lat, lon) the above are for

    def config(self) -> dict:
        return self._places.config(self.id) or _clean({})

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        cfg = self.config()
        meta = self._places.meta(cfg['series']) if cfg['series'] else None
        # without a station, in the units the recorded temperatures are in
        units = meta.get('units') if meta else self._places.units()
        unit = temp_unit(units)
        with self._lock:
            state = dict(self._state)
            fc, ens, ver = self._forecast, self._ensemble, self._verify
        configured = cfg['latitude'] is not None
        if not configured or not cfg['enabled']:
            mode = 'off'
        elif state['error'] and (not state['last_ok'] or state['error']['at'] >= state['last_ok']):
            mode = 'error'
        else:
            mode = 'ok' if fc else 'connecting'
        out = {
            'id': self.id, 'name': cfg['name'],
            'configured': configured, 'enabled': cfg['enabled'], 'state': mode, 'error': state['error'],
            'latitude': cfg['latitude'], 'longitude': cfg['longitude'],
            'place': cfg['place'], 'series': cfg['series'], 'series_name': meta['name'] if meta else None,
            'units': units, 'now': self.clock(),
            'forecast': None, 'ensemble': None, 'verification': None,
        }
        if fc:
            until = {m: max((t for t, v in zip(fc['times'], vals) if v is not None), default=None)
                     for m, vals in fc['models'].items()}
            out['forecast'] = {'fetched_at': fc['fetched_at'], 'models': list(fc['models']), 'until': until,
                               'elevation': fc.get('elevation')}
        if ens:
            out['ensemble'] = {'fetched_at': ens['fetched_at'], 'members': len(ens['members']),
                               'until': ens['times'][-1] if ens['times'] else None}
        if ver:
            scale = 1.8 if unit == 'F' else 1.0
            out['verification'] = {
                'computed_at': ver['computed_at'], 'days': ver['days'], 'series': ver['series'],
                'leads': [dict(l, rmse=round(l['rmse'] * scale, 2), bias=round(l['bias'] * scale, 2))
                          for l in ver['leads']]}
        return out

    def _set_error(self, code, message):
        with self._lock:
            if not self._state['error']:
                self.version += 1
            self._state['error'] = {'code': code, 'message': message, 'at': self.clock()}

    # ------------------------------------------------------------ polling
    def poll_once(self) -> Optional[float]:
        cfg = self.config()
        if cfg['latitude'] is None or not cfg['enabled']:
            return None
        place = (cfg['latitude'], cfg['longitude'])
        with self._lock:
            if self._for != place:
                self._forecast = self._ensemble = self._verify = None
                self._past = {}
                self._for = place
                self._state.update(error=None, last_ok=None)
                self.version += 1
            self._state['last_poll'] = self.clock()
        now = self.clock()
        due = []
        try:
            fc = self._forecast
            if not fc or now - fc['fetched_at'] >= self.REFRESH_S:
                got = om.forecast(*place, models=self.MODELS, days=16)
                if not got['models']:
                    raise om.OpenMeteoError('empty', 'Open-Meteo has no forecast for that place.', retriable=True)
                fc = dict(got, fetched_at=self.clock())
                with self._lock:
                    if self._for == place:
                        self._forecast = fc
                        self.version += 1
            due.append(fc['fetched_at'] + self.REFRESH_S)
            ens = self._ensemble
            if not ens or now - ens['fetched_at'] >= self.ENSEMBLE_REFRESH_S:
                got = om.ensemble(*place, days=15)
                ens = dict(got, fetched_at=self.clock())
                with self._lock:
                    if self._for == place:
                        self._ensemble = ens
                        self.version += 1
            due.append(ens['fetched_at'] + self.ENSEMBLE_REFRESH_S)
            ver = self._verify
            lead = self._leading(fc)
            if not ver or (ver['series'], ver['model']) != (cfg['series'], lead) or \
                    now - ver['computed_at'] >= self.VERIFY_REFRESH_S:
                ver, past = self._verification(place, cfg['series'], lead)
                with self._lock:
                    if self._for == place:
                        self._verify, self._past = ver, past
                        self.version += 1
            due.append(ver['computed_at'] + self.VERIFY_REFRESH_S)
        except om.OpenMeteoError as e:
            self._set_error(e.code, e.message)
            return e.retry_after or self.RETRY_S
        with self._lock:
            if self._state['error'] or not self._state['last_ok']:
                self.version += 1
            self._state['last_ok'] = self.clock()
            self._state['error'] = None
        return max(60.0, min(due) - self.clock())

    def _leading(self, fc: dict) -> str:
        """The model whose forecast is used: the first of MODELS that covers the place."""
        return next(m for m in self.MODELS if m in fc['models'])

    def _verification(self, place, series, model) -> tuple:
        """(how far off the model's forecasts have been by days ahead (°C), its past).

        Checked against the station's hourly means; without a station against
        what the model said on the day itself (what a space there is fitted to),
        and that past, {time: °C}, is kept."""
        meta = self._places.meta(series) if series else None
        unit = temp_unit(meta.get('units')) if meta else None
        now = self.clock()
        start = now - self.VERIFY_DAYS * DAY
        out = {'computed_at': now, 'days': self.VERIFY_DAYS, 'series': series, 'model': model, 'leads': []}
        if series and not unit:                 # its series is gone (or no temperature any more)
            return out, {}
        since = start if series else now - HISTORY_DAYS * DAY
        got = om.previous_runs(*place, model=model, start_date=_date(since), end_date=_date(now))
        past: Dict[float, float] = {}
        if series:
            points = self._places.db().query_means(series, start - HOUR, now, HOUR)
            seen = _between(points, unit)
        else:
            past = {t: v for t, v in zip(got['times'], got['leads'].get(0) or []) if v is not None}
            seen = past.get
        for day, values in sorted(got['leads'].items()):
            errs = []
            for t, v in zip(got['times'], values):
                if v is None or t > now or t < start:
                    continue
                truth = seen(t)
                if truth is not None:
                    errs.append(v - truth)
            if len(errs) >= 48:
                out['leads'].append({'day': day, 'n': len(errs), 'bias': sum(errs) / len(errs),
                                     'rmse': math.sqrt(sum(e * e for e in errs) / len(errs))})
        out['computed_at'] = self.clock()
        return out, past

    def wake(self):
        self._wake.set()

    def _loop(self):
        while not self._stopped.is_set():
            try:
                delay = self.poll_once()
            except Exception as e:
                print(f'{self.LABEL} ({self.id}): poll failed: {e}')
                delay = 600
            self._wake.wait(30 if delay is None else delay)
            self._wake.clear()

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name=f'{self.LABEL} ({self.id})', daemon=True)
        self._thread.start()

    def stop(self):
        self._stopped.set()
        self._wake.set()

    # ------------------------------------------------------------ the outlook
    def outlook(self, units, now: Optional[float] = None) -> Optional[dict]:
        """The outside temperature ahead, in `units` (°F or °C), for analyses:
        {issued, times: [epoch hours from the first forecast hour], center,
        members: [[...]], sigma: {day: rmse}, models, series, past}. `past`,
        for a place without a station: [(time, value)] by the hour up to the end
        of this one, what to take for outdoor readings there (None with a
        station). None before the first forecast."""
        unit = temp_unit(units)
        series = self.config()['series']
        with self._lock:
            fc, ens, ver, history = self._forecast, self._ensemble, self._verify, self._past
            # The first round fetches three things one after another: until it's
            # done (or failed), there's no telling how sure the forecast is, and an
            # answer made then was sure of itself (2026-12-22: "Under 1%" for 9%).
            # The same while a thermometer just added (or dropped) hasn't been checked.
            loading = not self._state['error'] and \
                (not self._state['last_ok'] or not ver or ver['series'] != series)
        if not fc or not unit or loading:
            return None
        now = self.clock() if now is None else now
        times = fc['times']
        lead = self._leading(fc)
        center: List[Optional[float]] = list(fc['models'][lead])
        used = [lead]
        past = None
        if not series:
            # the days gone by from the daily fetch, today's hours from the latest forecast
            hours = dict(history)
            hours.update((t, v) for t, v in zip(times, center) if v is not None)
            past = [(t, from_c(v, unit)) for t, v in sorted(hours.items()) if t < now + HOUR]
        ens_mean: Dict[float, float] = {}
        if ens and ens['members']:
            for i, t in enumerate(ens['times']):
                vals = [m[i] for m in ens['members'] if m[i] is not None]
                if vals:
                    ens_mean[t] = sum(vals) / len(vals)
        carry = [('ensemble', [ens_mean.get(t) for t in times])] if ens_mean else []
        carry += [(m, fc['models'][m]) for m in (om.ECMWF, om.GFS) if m in fc['models'] and m != lead]
        for name, values in carry:
            known = [i for i, v in enumerate(center) if v is not None]
            pairs = [(center[i], values[i]) for i in known[-self.JOIN_HOURS:] if values[i] is not None]
            shift = sum(a - b for a, b in pairs) / len(pairs) if pairs else 0.0
            start = known[-1] + 1 if known else 0
            took = False
            for i in range(start, len(times)):
                if values[i] is None:
                    break
                center[i] = values[i] + shift
                took = True
            if took:
                used.append(name)
        last = max((i for i, v in enumerate(center) if v is not None), default=-1)
        times, center = times[:last + 1], center[:last + 1]
        if not times:
            return None
        # how sure: the ensemble's spread, widened to the leading model's measured misses
        measured = {l['day']: l['rmse'] for l in (ver or {}).get('leads', [])}
        members = []
        if ens_mean:
            index = {t: i for i, t in enumerate(ens['times'])}
            dev = []
            for m in ens['members']:
                dev.append([(m[index[t]] - ens_mean[t]) if t in index and m[index[t]] is not None and t in ens_mean
                            else None for t in times])
            spread: Dict[int, List[float]] = {}
            for i, t in enumerate(times):
                d = [row[i] for row in dev if row[i] is not None]
                if d:
                    spread.setdefault(max(0, int((t - now) // DAY)), []).append(sum(x * x for x in d) / len(d))
            widen: Dict[int, float] = {}
            for day, vs in spread.items():
                s = math.sqrt(sum(vs) / len(vs))
                want = measured.get(day, measured.get(max(measured)) if measured and day > max(measured) else None)
                widen[day] = 1.0 if want is None or s <= 0 else min(self.MAX_WIDEN, max(1.0, want / s))
            for row in dev:
                members.append([None if d is None or c is None else
                                from_c(c + d * widen.get(max(0, int((t - now) // DAY)), 1.0), unit)
                                for t, c, d in zip(times, center, row)])
        scale = 1.8 if unit == 'F' else 1.0
        return {
            'issued': fc['fetched_at'], 'times': times,
            'center': [None if c is None else from_c(c, unit) for c in center],
            'members': members, 'sigma': {d: r * scale for d, r in measured.items()},
            'models': used, 'series': series, 'past': past,
            'verification': {'days': ver['days'], 'leads': [dict(l, rmse=l['rmse'] * scale, bias=l['bias'] * scale)
                                                            for l in ver['leads']]} if ver else None,
        }


def _between(points, unit) -> Callable[[float], Optional[float]]:
    """A station's hourly means as a function of time (°C, asked in rising
    order): between two means at most two hours apart, None in a longer gap."""
    times = [p[0] for p in points]
    state = {'j': 0, 'last': None}

    def at(t):
        if state['last'] is not None and t < state['last']:
            state['j'] = 0
        state['last'] = t
        j = state['j']
        while j + 1 < len(times) and times[j + 1] <= t:
            j += 1
        state['j'] = j
        if j + 1 >= len(times) or not (times[j] <= t <= times[j + 1]) or times[j + 1] - times[j] > 2 * HOUR:
            return None
        a, b = points[j], points[j + 1]
        return to_c(a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else a[1], unit)
    return at


def _clean(raw: dict) -> dict:
    """A place's settings as they're used, whatever the file says."""
    try:
        lat, lon = (round(v, 1) + 0.0 for v in om.check_location(raw.get('latitude'), raw.get('longitude')))
    except ValueError:
        lat = lon = None
    name = raw.get('name')
    name = ' '.join(name.split())[:NAME_MAX] if isinstance(name, str) else ''
    series = raw.get('series') if isinstance(raw.get('series'), str) and raw['series'] else None
    return {'name': name or FIRST_NAME, 'latitude': lat, 'longitude': lon, 'series': series,
            'enabled': raw.get('enabled') is not False, 'place': 'station' if raw.get('place') == 'station' else 'typed'}


class Places:
    """The places in config/forecast.json, each with its forecast (`Place`).
    A change by hand to the file is picked up like one from the dialog."""

    def __init__(self, db: Callable, config_path: Optional[str] = None, clock: Callable[[], float] = time.time,
                 meta: Optional[Callable[[str], Optional[dict]]] = None,
                 locate: Optional[Callable[[str], Optional[tuple]]] = None,
                 candidates: Optional[Callable[[], List[dict]]] = None):
        self.db = db
        self.config_path = config_path or os.environ.get('COCKPIT_FORECAST_CONFIG') or \
            os.path.join(_ROOT, 'config', 'forecast.json')
        self.clock = clock
        self.meta = meta or _series_meta
        self._locate = locate or _station_location
        self._candidates = candidates or _temperature_series
        self._write_lock = threading.Lock()     # a change reads the file, then writes it
        self._lock = threading.Lock()
        self._running: Dict[str, Place] = {}
        self._started = False

    # ------------------------------------------------------------ the file
    def _read(self) -> tuple:
        """([a place's raw settings, each with its id], error or None)."""
        base = os.path.basename(self.config_path)
        try:
            with open(self.config_path) as f:
                raw = json.load(f)
        except FileNotFoundError:
            return [], None
        except (OSError, ValueError) as e:
            return [], f'{base} isn’t valid JSON ({e}); fix or delete it'
        if not isinstance(raw, dict) or not isinstance(raw.get('places', []), list):
            return [], f'{base} must hold {{"places": [...]}}'
        if 'places' not in raw:                 # the first version's: one place
            return ([dict(raw, id=FIRST_ID)] if raw else []), None
        out, ids = [], set()
        for i, entry in enumerate(raw['places']):
            if not isinstance(entry, dict):
                continue
            pid = entry.get('id')
            if not isinstance(pid, str) or not pid or pid in ids:
                pid = f'place-{i + 1}'          # written by hand, without one
            ids.add(pid)
            out.append(dict(entry, id=pid))
        return out, None

    def _editable(self) -> List[dict]:
        entries, err = self._read()
        if err:
            raise SourceError(err, 409)
        return entries

    def _write(self, entries: List[dict]):
        os.makedirs(os.path.dirname(self.config_path) or '.', exist_ok=True)
        tmp = self.config_path + '.tmp'
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, 'w') as f:
            json.dump({'places': entries}, f, indent=2, ensure_ascii=False)
            f.write('\n')
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.config_path)

    def config_error(self) -> Optional[str]:
        return self._read()[1]

    def configs(self) -> List[dict]:
        """Every place's settings, in the file's order: {id, name, latitude, …}."""
        return [dict(_clean(e), id=e['id']) for e in self._read()[0]]

    def config(self, place_id: str) -> Optional[dict]:
        return next((c for c in self.configs() if c['id'] == place_id), None)

    # ------------------------------------------------------------ the places
    def list(self) -> List[Place]:
        entries, err = self._read()
        with self._lock:
            if err:                             # unreadable for now: what's running goes on
                return list(self._running.values())
            ids = [e['id'] for e in entries]
            gone = [self._running.pop(i) for i in list(self._running) if i not in ids]
            new = [i for i in ids if i not in self._running]
            self._running.update((i, Place(i, self)) for i in new)
            out = [self._running[i] for i in ids]
            started = self._started
        for p in gone:
            p.stop()
        if started:
            for p in out:
                p.start()
        return out

    def get(self, place_id) -> Optional[Place]:
        return next((p for p in self.list() if p.id == place_id), None)

    def version(self) -> tuple:
        """Changes when any place's forecast does, or a place itself."""
        return tuple((c['id'], p.version, c['latitude'], c['longitude'], c['series'], c['enabled'], c['name'])
                     for c, p in zip(self.configs(), self.list()))

    def units(self) -> str:
        """The units temperatures are recorded in here, for a place without a series."""
        return next((c['units'] for c in self._candidates() if temp_unit(c.get('units'))), '°C')

    def outside_near(self, latitude: float, longitude: float) -> Optional[dict]:
        """The nearest place with a thermometer within NEAR_KM, for the weather
        tile (utils/local_weather.py): {name, latitude, longitude, series_name,
        latest: (time, °F) or None, today: [(time, °F)] over the last day}."""
        near = []
        for c in self.configs():
            if c['series'] and c['latitude'] is not None and c['enabled']:
                km = _km(latitude, longitude, c['latitude'], c['longitude'])
                if km <= NEAR_KM:
                    near.append((km, c))
        for _, c in sorted(near, key=lambda n: n[0]):
            meta = self.meta(c['series'])
            unit = temp_unit(meta.get('units')) if meta else None
            if not unit:
                continue                        # its series is gone
            now = self.clock()
            latest, means = call_blocking(lambda db, sid: (db.query_latest(sid, 1),
                                                           db.query_means(sid, now - 25 * HOUR, now, 600)),
                                          self.db(), c['series'])

            def in_f(v):
                return from_c(to_c(v, unit), 'F')
            return {'name': c['name'], 'latitude': c['latitude'], 'longitude': c['longitude'],
                    'series_name': meta['name'],
                    'latest': (latest[-1]['timestamp'], in_f(latest[-1]['value'])) if latest else None,
                    'today': [(t, in_f(v)) for t, v in means]}
        return None

    def status(self) -> dict:
        return {'places': [p.status() for p in self.list()], 'candidates': self._candidates(),
                'config_error': self.config_error(), 'max': MAX_PLACES}

    def start(self):
        with self._lock:
            self._started = True
        self.list()

    def stop(self):
        with self._lock:
            self._started = False
            running = list(self._running.values())
        for p in running:
            p.stop()

    # ------------------------------------------------------------ changes
    def _changed(self, entry: dict, body, others: List[dict]) -> dict:
        """`entry` with a change from the card on it: {name, series, enabled,
        {latitude, longitude} | {from_station: true}}. Raises SourceError."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        cfg = dict(entry)
        if 'name' in body or not cfg.get('id'):
            name = body.get('name')
            if name is not None and not isinstance(name, str):
                raise SourceError('name must be text')
            name = ' '.join((name or '').split())
            if not name:
                raise SourceError('Give the place a name.')
            if len(name) > NAME_MAX:
                raise SourceError(f'Names are up to {NAME_MAX} characters.')
            if any(_clean(o)['name'].casefold() == name.casefold() for o in others):
                raise SourceError(f'There’s already a place called {name}.')
            cfg['name'] = name
        if 'series' in body:
            sid = body['series']
            if sid in (None, ''):
                cfg.pop('series', None)
            else:
                meta = self.meta(sid) if isinstance(sid, str) else None
                if not meta:
                    raise SourceError('No such series.')
                if not temp_unit(meta.get('units')):
                    raise SourceError(f'{meta["name"]} isn’t a temperature.')
                taken = next((o for o in others if o.get('series') == sid), None)
                if taken:
                    raise SourceError(f'{meta["name"]} is already the outside at {_clean(taken)["name"]}. '
                                      'A place without a thermometer outdoors works without one.')
                cfg['series'] = sid
        if body.get('from_station'):
            sid = cfg.get('series')
            if not sid:
                raise SourceError('Pick the station’s outdoor temperature first.')
            where = self._locate(sid)
            if not where:
                raise SourceError('That station doesn’t say where it is. Enter the location instead.')
            cfg['latitude'], cfg['longitude'], cfg['place'] = where[0], where[1], 'station'
        elif 'latitude' in body or 'longitude' in body:
            try:
                cfg['latitude'], cfg['longitude'] = om.check_location(body.get('latitude'), body.get('longitude'))
            except ValueError as e:
                raise SourceError(str(e)) from None
            cfg['place'] = 'typed'
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                raise SourceError('enabled must be true or false')
            cfg['enabled'] = body['enabled']
        if cfg.get('latitude') is None:
            raise SourceError('Enter the location first.')
        # to a tenth of a degree (within ~10 km), station or typed: plenty for a
        # forecast grid of a few km, and all that's kept or sent anywhere
        cfg['latitude'], cfg['longitude'] = round(cfg['latitude'], 1) + 0.0, round(cfg['longitude'], 1) + 0.0
        return cfg

    def create(self, body) -> Place:
        with self._write_lock:
            entries = self._editable()
            if len(entries) >= MAX_PLACES:
                raise SourceError(f'At most {MAX_PLACES} places.')
            entry = self._changed({}, body, entries)
            entry = dict({'id': 'p' + secrets.token_hex(4)}, **entry)
            self._write(entries + [entry])
        return self.get(entry['id'])

    def update(self, place_id: str, body) -> Optional[Place]:
        """None if there's no such place."""
        with self._write_lock:
            entries = self._editable()
            i = next((i for i, e in enumerate(entries) if e['id'] == place_id), None)
            if i is None:
                return None
            entries[i] = self._changed(entries[i], body, entries[:i] + entries[i + 1:])
            self._write(entries)
        place = self.get(place_id)
        if place:
            place.wake()
        return place

    def remove(self, place_id: str) -> bool:
        with self._write_lock:
            entries = self._editable()
            left = [e for e in entries if e['id'] != place_id]
            if len(left) == len(entries):
                return False
            if left:
                self._write(left)
            else:
                os.remove(self.config_path)
        self.list()                             # stops it
        return True


def _series_meta(sid):
    from timeseries.routes import series_meta
    return series_meta(sid)


def _temperature_series() -> List[dict]:
    """The recorded temperatures the forecast can be checked against: a
    weather station's first (`station`: its source may know where it is),
    its outdoor temperature (`outdoor`) first among them."""
    from timeseries.routes import get_timeseries_db
    from timeseries.sources import get_registry
    placed = {src.GATEWAY for src in get_registry().list() if hasattr(src, 'station_location')}
    out = [{'id': m['id'], 'name': m['name'], 'units': m['units'],
            'station': bool(m.get('node_id')) and m.get('gateway') in placed,
            'outdoor': m.get('gateway') in placed and m['id'].endswith('_outdoor_temperature')}
           for m in get_timeseries_db().list_external_timeseries() if temp_unit(m.get('units'))]
    out.sort(key=lambda c: (not c['station'], not c['outdoor'], c['name'].lower()))
    return out


def _station_location(sid) -> Optional[tuple]:
    """Where the weather station behind a series is, if its source knows."""
    from timeseries.routes import get_timeseries_db
    from timeseries.sources import get_registry
    meta = get_timeseries_db().get_external_timeseries(sid)
    if not meta or not meta.get('node_id'):
        return None
    for src in get_registry().list():
        locate = getattr(src, 'station_location', None)
        if locate and src.GATEWAY == meta.get('gateway'):
            place = locate(meta['node_id'])
            if place:
                return place
    return None


_places: Optional[Places] = None
_places_lock = threading.Lock()


def get_places() -> Places:
    global _places
    with _places_lock:
        if _places is None:
            from timeseries.routes import get_timeseries_db
            _places = Places(get_timeseries_db)
        return _places


def set_places(places: Optional[Places]):
    global _places
    _places = places


def start_forecasts():
    get_places().start()
    # the Monitor page's weather tile shows a nearby place's own thermometer
    local_weather.use_thermometers(lambda lat, lon: get_places().outside_near(lat, lon))
