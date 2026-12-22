"""
The weather forecast for this place: Open-Meteo (utils/open_meteo.py), asked
a few times a day, for the "Predict from weather" analysis (weather.py) and
the Sources tab of Charts → Data. One per install: config/forecast.json
(gitignored, 0600; COCKPIT_FORECAST_CONFIG for tests)
{enabled, latitude, longitude, place, series}. `series` is the station's
outdoor temperature: the forecast is checked against it, and analyses use it
as the outside. `place` is 'station' when the location is the station's own
(its source's `station_location()`, kept to a tenth of a degree, about 10 km:
all Open-Meteo is sent) or 'typed'.

* **What's kept**, in memory only (a restart asks again):
  - the forecast every REFRESH_S: NOAA's National Blend of Models (NBM, ~11
    days), ECMWF and GFS;
  - ECMWF's 51-run ensemble every ENSEMBLE_REFRESH_S (15 days);
  - once a day, how far off NBM has been at the station over the last
    VERIFY_DAYS, by how many days ahead (Previous Runs API vs the station's
    hourly means).
* **Which forecast** (`outlook()`): NBM where it runs, carried on by the
  ensemble's mean (else ECMWF, else GFS) shifted to meet it. NBM is used as it
  comes: it's already corrected against weather stations, and checked here
  against the station (2026-12) a correction learned from the last weeks made
  it worse past a few days (the error moves with the weather).
* **How sure**: the ensemble's 51 runs, each run's difference from their
  mean added to that forecast. Ensembles are too sure near the ground, so the
  differences are widened, per day ahead, to how far off NBM has really been
  at the station (never narrowed; at most 4×).
* Like the station sources: one thread ("Weather forecast"), woken by a
  change; errors are kept for the card and retried (Retry-After if given).
"""
import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional

from utils import open_meteo as om
from timeseries.station_source import _ROOT, SourceError

HOUR = 3600.0
DAY = 86400.0


def temp_unit(units) -> Optional[str]:
    """'F', 'C' or None (not a temperature)."""
    u = str(units or '').strip().lower().replace('°', '').replace('deg', '').strip()
    return 'F' if u in ('f', 'fahrenheit') else 'C' if u in ('c', 'celsius') else None


def from_c(v: float, unit: str) -> float:
    return v * 1.8 + 32 if unit == 'F' else v


def to_c(v: float, unit: str) -> float:
    return (v - 32) / 1.8 if unit == 'F' else v


def _date(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%d')


class ForecastService:
    LABEL = 'Weather forecast'
    REFRESH_S = 3 * HOUR
    ENSEMBLE_REFRESH_S = 6 * HOUR
    VERIFY_REFRESH_S = DAY
    VERIFY_DAYS = 60
    RETRY_S = 15 * 60
    MODELS = (om.NBM, om.ECMWF, om.GFS)
    MAX_WIDEN = 4.0
    JOIN_HOURS = 48             # how much of NBM's end the carrying-on forecast is matched to

    def __init__(self, db: Callable, config_path: Optional[str] = None, clock: Callable[[], float] = time.time,
                 meta: Optional[Callable[[str], Optional[dict]]] = None,
                 locate: Optional[Callable[[str], Optional[tuple]]] = None,
                 candidates: Optional[Callable[[], List[dict]]] = None):
        self._db = db
        self.config_path = config_path or os.environ.get('COCKPIT_FORECAST_CONFIG') or \
            os.path.join(_ROOT, 'config', 'forecast.json')
        self.clock = clock
        self._meta = meta or _series_meta
        self._locate = locate or _station_location
        self._candidates = candidates or _temperature_series
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = threading.Event()
        self._thread = None
        self._state = {'last_poll': None, 'last_ok': None, 'error': None}
        self.version = 0                    # goes up when what outlook() says may have changed
        self._forecast: Optional[dict] = None
        self._ensemble: Optional[dict] = None
        self._verify: Optional[dict] = None
        self._for = None        # the (lat, lon) the above are for

    # ------------------------------------------------------------ config
    def _read(self):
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
        try:
            lat, lon = om.check_location(raw.get('latitude'), raw.get('longitude'))
        except ValueError:
            lat = lon = None
        series = raw.get('series') if isinstance(raw.get('series'), str) else None
        return {'latitude': lat, 'longitude': lon, 'series': series, 'enabled': raw.get('enabled') is not False,
                'place': 'station' if raw.get('place') == 'station' else 'typed'}

    def configured(self) -> bool:
        return self.config()['latitude'] is not None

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

    def update(self, body) -> dict:
        """A change from the card: {latitude, longitude} | {from_station: true},
        series, enabled. Returns the status."""
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        raw, err = self._read()
        if err:
            raise SourceError(err, 409)
        cfg = dict(raw)
        if 'series' in body:
            sid = body['series']
            if sid in (None, ''):
                cfg.pop('series', None)
            else:
                meta = self._meta(sid) if isinstance(sid, str) else None
                if not meta:
                    raise SourceError('No such series.')
                if not temp_unit(meta.get('units')):
                    raise SourceError(f'{meta["name"]} isn’t a temperature.')
                cfg['series'] = sid
        if body.get('from_station'):
            sid = cfg.get('series')
            if not sid:
                raise SourceError('Pick the station’s outdoor temperature first.')
            place = self._locate(sid)
            if not place:
                raise SourceError('That station doesn’t say where it is. Enter the location instead.')
            # to a tenth of a degree (within ~10 km): plenty for a forecast grid of a few km
            cfg['latitude'], cfg['longitude'] = round(place[0], 1), round(place[1], 1)
            cfg['place'] = 'station'
        elif 'latitude' in body or 'longitude' in body:
            try:
                lat, lon = om.check_location(body.get('latitude'), body.get('longitude'))
            except ValueError as e:
                raise SourceError(str(e)) from None
            cfg['latitude'], cfg['longitude'] = round(lat, 4), round(lon, 4)
            cfg['place'] = 'typed'
        if 'enabled' in body:
            if not isinstance(body['enabled'], bool):
                raise SourceError('enabled must be true or false')
            cfg['enabled'] = body['enabled']
        if cfg.get('latitude') is None:
            raise SourceError('Enter the location first.')
        self._write(cfg)
        self.wake()
        return self.status()

    def remove(self):
        try:
            os.remove(self.config_path)
        except FileNotFoundError:
            pass
        with self._lock:
            self._forecast = self._ensemble = self._verify = None
            self._for = None
            self._state.update(error=None, last_ok=None)

    # ------------------------------------------------------------ status
    def status(self) -> dict:
        cfg = self.config()
        _raw, err = self._read()
        meta = self._meta(cfg['series']) if cfg['series'] else None
        unit = temp_unit(meta.get('units')) if meta else None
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
            'configured': configured, 'enabled': cfg['enabled'], 'state': mode, 'error': state['error'],
            'config_error': err, 'latitude': cfg['latitude'], 'longitude': cfg['longitude'],
            'place': cfg['place'], 'series': cfg['series'], 'series_name': meta['name'] if meta else None,
            'candidates': self._candidates(),
            'units': meta.get('units') if meta else None, 'now': self.clock(),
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
                'computed_at': ver['computed_at'], 'days': ver['days'],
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
            if cfg['series'] and (not ver or ver.get('series') != cfg['series'] or
                                  now - ver['computed_at'] >= self.VERIFY_REFRESH_S):
                ver = self._verification(place, cfg['series'])
                with self._lock:
                    if self._for == place:
                        self._verify = ver
                        self.version += 1
            if ver:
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

    def _verification(self, place, series) -> Optional[dict]:
        """How far off NBM's forecasts have been at the station, by days ahead (°C)."""
        meta = self._meta(series)
        unit = temp_unit(meta.get('units')) if meta else None
        if not unit:
            return None
        now = self.clock()
        start = now - self.VERIFY_DAYS * DAY
        got = om.previous_runs(*place, model=om.NBM, start_date=_date(start), end_date=_date(now))
        points = self._db().query_means(series, start - HOUR, now, HOUR)
        times = [p[0] for p in points]
        leads = []
        for day, values in sorted(got['leads'].items()):
            errs = []
            j = 0
            for t, v in zip(got['times'], values):
                if v is None or t > now or t < start:
                    continue
                while j + 1 < len(times) and times[j + 1] <= t:
                    j += 1
                if j + 1 >= len(times) or not (times[j] <= t <= times[j + 1]) or times[j + 1] - times[j] > 2 * HOUR:
                    continue
                a, b = points[j], points[j + 1]
                seen = a[1] + (b[1] - a[1]) * (t - a[0]) / (b[0] - a[0]) if b[0] > a[0] else a[1]
                errs.append(v - to_c(seen, unit))
            if len(errs) >= 48:
                leads.append({'day': day, 'n': len(errs), 'bias': sum(errs) / len(errs),
                              'rmse': math.sqrt(sum(e * e for e in errs) / len(errs))})
        return {'computed_at': self.clock(), 'days': self.VERIFY_DAYS, 'series': series, 'leads': leads}

    def wake(self):
        self._wake.set()

    def _loop(self):
        while not self._stopped.is_set():
            try:
                delay = self.poll_once()
            except Exception as e:
                print(f'{self.LABEL}: poll failed: {e}')
                delay = 600
            self._wake.wait(30 if delay is None else delay)
            self._wake.clear()

    def start(self):
        if self._thread:
            return
        self._thread = threading.Thread(target=self._loop, name=self.LABEL, daemon=True)
        self._thread.start()

    def stop(self):
        self._stopped.set()
        self._wake.set()

    # ------------------------------------------------------------ the outlook
    def outlook(self, units, now: Optional[float] = None) -> Optional[dict]:
        """The outside temperature ahead, in `units` (°F or °C), for analyses:
        {issued, times: [epoch hours from the first forecast hour], center,
        members: [[...]], sigma: {day: rmse}, models, series}. None before the
        first forecast."""
        unit = temp_unit(units)
        with self._lock:
            fc, ens, ver = self._forecast, self._ensemble, self._verify
            # The first round fetches three things one after another: until it's
            # done (or failed), there's no telling how sure the forecast is, and an
            # answer made then was sure of itself (2026-12-22: "Under 1%" for 9%).
            loading = not self._state['last_ok'] and not self._state['error']
        if not fc or not unit or loading:
            return None
        now = self.clock() if now is None else now
        times = fc['times']
        center: List[Optional[float]] = list(fc['models'].get(om.NBM) or [None] * len(times))
        used = [om.NBM] if any(v is not None for v in center) else []
        ens_mean: Dict[float, float] = {}
        if ens and ens['members']:
            for i, t in enumerate(ens['times']):
                vals = [m[i] for m in ens['members'] if m[i] is not None]
                if vals:
                    ens_mean[t] = sum(vals) / len(vals)
        carry = [('ensemble', [ens_mean.get(t) for t in times])] if ens_mean else []
        carry += [(m, fc['models'][m]) for m in (om.ECMWF, om.GFS) if m in fc['models']]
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
        # how sure: the ensemble's spread, widened to NBM's measured misses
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
            'models': used, 'series': self.config()['series'],
            'verification': {'days': ver['days'], 'leads': [dict(l, rmse=l['rmse'] * scale, bias=l['bias'] * scale)
                                                            for l in ver['leads']]} if ver else None,
        }


def _series_meta(sid):
    from timeseries.routes import series_meta
    return series_meta(sid)


def _temperature_series() -> List[dict]:
    """The recorded temperatures the forecast can be checked against: a
    weather station's first (`station`: its source may know where it is),
    its outdoor temperature first among them."""
    from timeseries.routes import get_timeseries_db
    from timeseries.sources import get_registry
    placed = {src.GATEWAY for src in get_registry().list() if hasattr(src, 'station_location')}
    out = [{'id': m['id'], 'name': m['name'], 'units': m['units'],
            'station': bool(m.get('node_id')) and m.get('gateway') in placed}
           for m in get_timeseries_db().list_external_timeseries() if temp_unit(m.get('units'))]
    out.sort(key=lambda c: (not c['station'], not c['id'].endswith('_outdoor_temperature'), c['name'].lower()))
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


_service: Optional[ForecastService] = None
_service_lock = threading.Lock()


def get_forecast() -> ForecastService:
    global _service
    with _service_lock:
        if _service is None:
            from timeseries.routes import get_timeseries_db
            _service = ForecastService(get_timeseries_db)
        return _service


def set_forecast(service: Optional[ForecastService]):
    global _service
    _service = service


def start_forecast():
    get_forecast().start()
