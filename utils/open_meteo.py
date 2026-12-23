"""
Open-Meteo (open-meteo.com): weather forecasts for a place, free for
non-commercial use with no key (CC-BY 4.0; under 10,000 calls a day). The
client for timeseries/forecast.py, which asks a few times a day, and for the
weather tile (utils/local_weather.py), every 10 minutes while one is open.

Docs: open-meteo.com/en/docs (forecast), /en/docs/ensemble-api,
/en/docs/previous-runs-api, /en/docs/geocoding-api.

* `forecast()`: `GET api.open-meteo.com/v1/forecast`, hourly
  `temperature_2m` from several models at once (`models=a,b,c`: the answer
  then names each `temperature_2m_<model>`; one model alone is plain
  `temperature_2m`). NOAA's National Blend of Models (`ncep_nbm_conus`, the
  blend the US National Weather Service starts from, corrected against
  weather stations) runs about 11 days and covers the lower 48 states and
  southern Canada (elsewhere it's simply missing from the answer); ECMWF and
  GFS run 15 and 16 days, everywhere.
* `ensemble()`: `GET ensemble-api.open-meteo.com/v1/ensemble`, ECMWF's 51
  runs (`temperature_2m` = the control, `temperature_2m_member01..50`), 15
  days: how sure the forecast is.
* `previous_runs()`: `GET previous-runs-api.open-meteo.com/v1/forecast`,
  what a model forecast for each past hour 1 to 7 days before
  (`temperature_2m_previous_dayN`): how far off it has been at a station. Day
  0 is what the model said on the day itself: its own past. HTTP 400 for a
  model that doesn't cover the place.
* `search()`: `GET geocoding-api.open-meteo.com/v1/search?name=`, places by
  name or postal code; no `results` when there are none.
* `conditions()`: the forecast API again, for the Monitor page's weather tile:
  what it's like now, by the hour and by the day, in °F and mph and in the
  place's own days (`timezone=auto`). NBM where it reaches, else Open-Meteo's
  own pick of model (`best_match`), both in one request: hourly and daily
  names then end in the model, except where only one of them covers the place.
* Every other request: `timeformat=unixtime`, `timezone=GMT`, °C. Errors are HTTP
  400 `{"error": true, "reason": "..."}`; 429 = too many calls.
* **A request carries the place's coordinates**, so no error message here
  includes the URL.
"""
import json
import math
import socket
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# tests point these at a local server
API = 'https://api.open-meteo.com/v1'
ENSEMBLE_API = 'https://ensemble-api.open-meteo.com/v1'
PREVIOUS_API = 'https://previous-runs-api.open-meteo.com/v1'
GEOCODING_API = 'https://geocoding-api.open-meteo.com/v1'
TIMEOUT_S = 30
MAX_BODY = 8 * 1024 * 1024
NBM = 'ncep_nbm_conus'
ECMWF = 'ecmwf_ifs025'
GFS = 'gfs_seamless'
BEST = 'best_match'         # whichever model Open-Meteo thinks best for a place


class OpenMeteoError(Exception):
    def __init__(self, code: str, message: str, status: Optional[int] = None,
                 retriable: bool = False, retry_after: Optional[float] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retriable = retriable
        self.retry_after = retry_after


def check_location(latitude, longitude):
    """(lat, lon) as floats, or ValueError with a reason for people."""
    out = []
    for value, name, limit in ((latitude, 'Latitude', 90), (longitude, 'Longitude', 180)):
        if isinstance(value, bool):
            raise ValueError(f'{name} must be a number')
        try:
            v = float(value)
        except (TypeError, ValueError):
            raise ValueError(f'{name} must be a number') from None
        if not math.isfinite(v) or abs(v) > limit:
            raise ValueError(f'{name} must be between −{limit} and {limit}')
        out.append(v)
    return out[0], out[1]


def _retry_after(value) -> float:
    try:
        return min(600.0, max(1.0, float(value)))
    except (TypeError, ValueError):
        return 60.0


def _get(base: str, path: str, params: dict) -> dict:
    """An hourly answer (every weather API here)."""
    data = _get_json(base, path, dict(params, timeformat='unixtime', timezone='GMT'))
    if not isinstance(data.get('hourly'), dict):
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an unexpected answer.', retriable=True)
    return data


def _get_json(base: str, path: str, query: dict) -> dict:
    req = Request(f'{base}{path}?{urlencode(query)}',
                  headers={'User-Agent': 'cockpit-dashboard', 'Accept': 'application/json'})
    try:
        with urlopen(req, timeout=TIMEOUT_S) as r:
            raw = r.read(MAX_BODY + 1)
    except HTTPError as e:
        try:
            body = json.loads(e.read(65536) or b'{}')
        except (OSError, ValueError):
            body = {}
        reason = body.get('reason') if isinstance(body, dict) and isinstance(body.get('reason'), str) else ''
        if e.code == 429:
            raise OpenMeteoError('rate-limited', 'Open-Meteo asked to slow down (too many requests).', e.code,
                                 retriable=True,
                                 retry_after=_retry_after(e.headers.get('Retry-After') if e.headers else None)) from None
        if e.code >= 500:
            raise OpenMeteoError('server-error', f'Open-Meteo answered HTTP {e.code}. Trying again shortly.',
                                 e.code, retriable=True) from None
        raise OpenMeteoError('refused', f'Open-Meteo refused the request: {reason[:200]}' if reason
                             else f'Open-Meteo answered HTTP {e.code}.', e.code) from None
    except (URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, 'reason', None) or e
        text = str(reason) or reason.__class__.__name__
        text = 'timed out' if 'timed out' in text.lower() else text[:120]
        raise OpenMeteoError('unreachable', f'Couldn’t reach Open-Meteo ({text}).', retriable=True) from None
    if len(raw) > MAX_BODY:
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an answer too big to read.')
    try:
        data = json.loads(raw)
    except ValueError:
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an answer that isn’t JSON.', retriable=True) from None
    if not isinstance(data, dict):
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an unexpected answer.', retriable=True)
    return data


def _numbers(values) -> List[Optional[float]]:
    if not isinstance(values, list):
        return []
    return [float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None
            for v in values]


def _times(hourly: dict) -> List[float]:
    times = hourly.get('time')
    if not isinstance(times, list) or not all(isinstance(t, (int, float)) and not isinstance(t, bool) for t in times):
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an answer without times.', retriable=True)
    return [float(t) for t in times]


def _place(data: dict) -> dict:
    return {k: data.get(k) for k in ('latitude', 'longitude', 'elevation')
            if isinstance(data.get(k), (int, float)) and not isinstance(data.get(k), bool)}


def forecast(latitude: float, longitude: float, models: Iterable[str] = (NBM, ECMWF, GFS), days: int = 16) -> dict:
    """{times: [epoch], models: {model: [°C or None]}, latitude, longitude, elevation}"""
    models = list(models)
    data = _get(API, '/forecast', {'latitude': latitude, 'longitude': longitude, 'hourly': 'temperature_2m',
                                   'models': ','.join(models), 'forecast_days': days})
    hourly = data['hourly']
    times = _times(hourly)
    out = {}
    for m in models:
        values = _numbers(hourly.get(f'temperature_2m_{m}', hourly.get('temperature_2m') if len(models) == 1 else None))
        if len(values) == len(times) and any(v is not None for v in values):
            out[m] = values
    return dict(_place(data), times=times, models=out)


def conditions(latitude: float, longitude: float, days: int = 3) -> dict:
    """{now: {temperature, feels_like, humidity, code, is_day, wind_mph, wind_from (degrees)},
    hours: [{t, temperature, code, is_day}], days: [{date, start (its midnight), high, low,
    chance (of precipitation, %)}], model: NBM or BEST}. Codes are WMO weather codes; what wasn't
    in the answer is None."""
    now = {'temperature': 'temperature_2m', 'feels_like': 'apparent_temperature', 'humidity': 'relative_humidity_2m',
           'code': 'weather_code', 'is_day': 'is_day', 'wind_mph': 'wind_speed_10m', 'wind_from': 'wind_direction_10m'}
    hour = {'temperature': 'temperature_2m', 'code': 'weather_code', 'is_day': 'is_day'}
    day = {'high': 'temperature_2m_max', 'low': 'temperature_2m_min', 'chance': 'precipitation_probability_max'}
    data = _get_json(API, '/forecast', {
        'latitude': latitude, 'longitude': longitude, 'models': f'{NBM},{BEST}', 'forecast_days': days,
        'current': ','.join(now.values()), 'hourly': ','.join(hour.values()), 'daily': ','.join(day.values()),
        'temperature_unit': 'fahrenheit', 'wind_speed_unit': 'mph', 'timezone': 'auto', 'timeformat': 'unixtime'})
    current, hourly, daily = (data.get(k) for k in ('current', 'hourly', 'daily'))
    if not all(isinstance(part, dict) for part in (current, hourly, daily)):
        raise OpenMeteoError('bad-response', 'Open-Meteo sent an unexpected answer.', retriable=True)
    used = []

    def rows(part, names):
        times = _times(part)
        columns = {}
        for key, name in names.items():
            columns[key] = [None] * len(times)
            for model, column in ((NBM, f'{name}_{NBM}'), (BEST, f'{name}_{BEST}'), (BEST, name)):
                values = _numbers(part.get(column))
                if len(values) == len(times) and any(v is not None for v in values):
                    columns[key] = values
                    used.append(model)
                    break
        return [dict({k: v[i] for k, v in columns.items()}, t=t) for i, t in enumerate(times)]

    hours, by_day = rows(hourly, hour), rows(daily, day)
    # unix times are true instants; a day's date is read in the place's own zone
    offset = (_numbers([data.get('utc_offset_seconds')]) or [None])[0] or 0.0
    for d in by_day:
        d['start'] = d.pop('t')
        d['date'] = datetime.fromtimestamp(d['start'] + offset, timezone.utc).strftime('%Y-%m-%d')
    return {'now': {k: _numbers([current.get(name)])[0] for k, name in now.items()},
            'hours': hours, 'days': by_day, 'model': NBM if NBM in used else BEST}


def ensemble(latitude: float, longitude: float, model: str = ECMWF, days: int = 15) -> dict:
    """{times, members: [[°C or None] per run], latitude, longitude, elevation}"""
    data = _get(ENSEMBLE_API, '/ensemble', {'latitude': latitude, 'longitude': longitude, 'hourly': 'temperature_2m',
                                            'models': model, 'forecast_days': days})
    hourly = data['hourly']
    times = _times(hourly)
    members = []
    for key in sorted(k for k in hourly if k == 'temperature_2m' or k.startswith('temperature_2m_member')):
        values = _numbers(hourly[key])
        if len(values) == len(times) and any(v is not None for v in values):
            members.append(values)
    return dict(_place(data), times=times, members=members)


def previous_runs(latitude: float, longitude: float, model: str, start_date: str, end_date: str,
                  leads: Iterable[int] = range(0, 8)) -> dict:
    """{times, leads: {day: [°C or None]}}: day 0 is the latest runs, day N
    what the runs of N days before said about each hour."""
    leads = list(leads)
    names = {d: 'temperature_2m' if d == 0 else f'temperature_2m_previous_day{d}' for d in leads}
    data = _get(PREVIOUS_API, '/forecast', {'latitude': latitude, 'longitude': longitude,
                                           'hourly': ','.join(names.values()), 'models': model,
                                           'start_date': start_date, 'end_date': end_date})
    hourly = data['hourly']
    times = _times(hourly)
    out: Dict[int, List[Optional[float]]] = {}
    for d, name in names.items():
        values = _numbers(hourly.get(name))
        if len(values) == len(times):
            out[d] = values
    return dict(_place(data), times=times, leads=out)


def search(name: str, count: int = 6) -> List[dict]:
    """Places by name or postal code: [{name, region, country, latitude,
    longitude}], likeliest first, located to a tenth of a degree."""
    data = _get_json(GEOCODING_API, '/search', {'name': name, 'count': count, 'language': 'en', 'format': 'json'})
    out = []
    for r in data.get('results') or []:
        try:
            lat, lon = check_location(r.get('latitude'), r.get('longitude'))
        except (AttributeError, ValueError):
            continue
        text = {k: r[k] if isinstance(r.get(k), str) else '' for k in ('name', 'admin1', 'country')}
        if text['name']:
            out.append({'name': text['name'], 'region': text['admin1'], 'country': text['country'],
                        'latitude': round(lat, 1) + 0.0, 'longitude': round(lon, 1) + 0.0})
    return out
