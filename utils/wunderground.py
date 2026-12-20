"""
Weather Underground personal weather station data, through The Weather
Company's PWS API v2 (https://api.weather.com): the client and the catalog
of readings. For a station's owner: Weather Underground gives an API key to
members whose station uploads to it (wunderground.com/member/api-keys), for
personal, non-commercial use.

Docs (The Weather Company, linked from the API keys page): "PWS Observations
- Current Conditions - v2" (twcapi.co/v2PWSO), "PWS Recent History - 1 Day -
Rapid History - v2" (twcapi.co/v2PWSRHRH), "Historical - v2" (twcapi.co/v2PWSH).

* Every request: stationId, format=json, units=e (°F, mph, in, inHg),
  numericPrecision=decimal (without it values come back as integers), apiKey.
  **The key is in the URL, so no error message here ever includes the URL.**
* `GET /v2/pws/observations/current`: {"observations": [one record]}, the
  last one reported within 60 minutes; a station that hasn't reported for an
  hour answers with no record (HTTP 204, or a "Data Expired" message).
  Fields: epoch, obsTimeUtc, neighborhood (the station's name),
  softwareType, humidity, winddir, solarRadiation, uv, qcStatus at the top;
  temp, dewpt, heatIndex, windChill, windSpeed, windGust, pressure,
  precipRate, precipTotal inside "imperial".
* `GET /v2/pws/observations/all/1day`: today's records, as often as every
  5 minutes; `GET /v2/pws/history/all?date=YYYYMMDD`: one past day's records
  at the station's own interval (the docs say today's data comes from the
  former). History records carry summaries over their interval: humidityAvg,
  winddirAvg, solarRadiationHigh, uvHigh, and inside "imperial" tempAvg,
  dewptAvg, windspeedAvg, windgustHigh, pressureMax/Min, precipRate,
  precipTotal, ...; the docs show the history response both wrapped in
  "observations" and bare, so both are read.
* Limits: the member's API key page on wunderground.com shows 1,500 calls a
  day (seen 2026-12-20); users also report 30 a minute. MAX_REQUESTS_PER_DAY
  is the most one key may make in any 24 hours, with a margin under that:
  the source's polling period can't be set faster than it allows, and its
  request ledger holds history and checks to what polling leaves
  (timeseries/wunderground.py). throttle() spaces this process's requests
  with one key by MIN_INTERVAL_S.
* Errors aren't documented. The Weather Company's APIs answer
  {"errors": [{"error": {"code", "message"}}]}; 401/403 = the key (or the key
  for that station), 204 / an empty answer = no data, 429 = too many
  requests, 5xx = their side.
"""
import json
import math
import socket
import threading
import time
from typing import Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_BASE = 'https://api.weather.com'   # tests point this at a local server
TIMEOUT_S = 15
MIN_INTERVAL_S = 2.1        # 30 requests a minute at most, with one key
# The most requests one key may make in any 24 hours: wunderground.com shows
# 1,500 a day for a member's key; this leaves a small margin. Change it here:
# the polling floor, the history budget and the UI all follow it.
MAX_REQUESTS_PER_DAY = 1450
MAX_BODY = 4 * 1024 * 1024
INHG_TO_HPA = 33.8638866667
KEYS_URL = 'https://www.wunderground.com/member/api-keys'
STATION_ID_CHARS = set('ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789')


class WuError(Exception):
    def __init__(self, code: str, message: str, status: Optional[int] = None,
                 retriable: bool = False, retry_after: Optional[float] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retriable = retriable
        self.retry_after = retry_after

    @property
    def auth(self) -> bool:
        """The key itself (or its access to this station) is the problem."""
        return self.code in ('key-invalid', 'forbidden', 'key-missing')


def min_poll_minutes(stations: int) -> int:
    """The shortest polling period, in whole minutes, that reads `stations`
    stations each time and stays within MAX_REQUESTS_PER_DAY."""
    return max(1, math.ceil(max(1, stations) * 1440 / MAX_REQUESTS_PER_DAY))


def polls_per_day(stations: int, minutes: float) -> int:
    """Requests a day that polling `stations` stations every `minutes` makes."""
    return math.ceil(max(1, stations) * 1440 / minutes)


def normalize_station_id(value) -> Optional[str]:
    """A station id as Weather Underground writes it (KMTKALIS335, IBRISB52), or None."""
    if not isinstance(value, str):
        return None
    sid = value.strip().upper()
    return sid if 3 <= len(sid) <= 24 and set(sid) <= STATION_ID_CHARS else None


_throttle_lock = threading.Lock()
_last_request: Dict[str, float] = {}


def throttle(api_key: str):
    """Wait until this key's last request was MIN_INTERVAL_S ago."""
    with _throttle_lock:
        now = time.monotonic()
        wait = _last_request.get(api_key, 0) + MIN_INTERVAL_S - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _last_request[api_key] = now


def _their_message(raw: bytes) -> str:
    try:
        body = json.loads(raw or b'{}')
        err = body['errors'][0]['error']
        msg = err.get('message') if isinstance(err, dict) else None
        return msg.strip()[:160] if isinstance(msg, str) else ''
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return ''


def _get(path: str, api_key: str, station_id: str, params: Optional[dict] = None):
    """The decoded JSON body, or None when the station has nothing to report."""
    if not api_key:
        raise WuError('key-missing', 'Enter your Weather Underground API key.')
    query = {'stationId': station_id, 'format': 'json', 'units': 'e', 'numericPrecision': 'decimal',
             'apiKey': api_key}
    query.update(params or {})
    req = Request(f'{API_BASE}{path}?{urlencode(query)}',
                  headers={'User-Agent': 'cockpit-dashboard', 'Accept': 'application/json',
                           'Accept-Encoding': 'identity'})
    throttle(api_key)
    try:
        with urlopen(req, timeout=TIMEOUT_S) as r:
            status = r.status
            raw = r.read(MAX_BODY + 1)
    except HTTPError as e:
        try:
            raw = e.read(65536)
        except OSError:
            raw = b''
        theirs = _their_message(raw)
        said = f' (“{theirs}”)' if theirs else ''
        if e.code == 401:
            raise WuError('key-invalid', 'Weather Underground doesn’t accept that API key. Check it on your '
                          'wunderground.com API keys page.' + said, e.code) from None
        if e.code == 403:
            raise WuError('forbidden', 'Weather Underground refused this key for that station: a key reads '
                          'its own member’s station.' + said, e.code) from None
        if e.code == 404:
            raise WuError('not-found', f'Weather Underground doesn’t know station {station_id}.' + said,
                          e.code) from None
        if e.code == 429:
            retry = _retry_after(e.headers.get('Retry-After') if e.headers else None)
            raise WuError('rate-limited', 'Weather Underground asked to slow down (too many requests).',
                          e.code, retriable=True, retry_after=retry) from None
        if e.code >= 500:
            raise WuError('server-error', f'Weather Underground answered HTTP {e.code}. Trying again shortly.',
                          e.code, retriable=True) from None
        raise WuError('http-error', f'Weather Underground answered HTTP {e.code}.' + said, e.code) from None
    except (URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, 'reason', None) or e
        text = str(reason) or reason.__class__.__name__
        text = 'timed out' if 'timed out' in text.lower() else text[:120]
        raise WuError('unreachable', f'Couldn’t reach api.weather.com ({text}).', retriable=True) from None
    if status == 204 or not raw.strip():
        return None
    if len(raw) > MAX_BODY:
        raise WuError('too-large', 'Weather Underground sent an unexpectedly large answer.', retriable=True)
    try:
        return json.loads(raw)
    except ValueError:
        if b'expired' in raw.lower():
            return None     # "Data Expired": nothing reported in the last hour
        raise WuError('bad-response', 'Weather Underground sent something that isn’t JSON.', retriable=True) from None


def _retry_after(value) -> float:
    try:
        return min(600.0, max(1.0, float(value)))
    except (TypeError, ValueError):
        return 60.0


def _records(data) -> List[dict]:
    if data is None:
        return []
    if isinstance(data, dict) and isinstance(data.get('observations'), list):
        return [r for r in data['observations'] if isinstance(r, dict)]
    if isinstance(data, list):
        return [r for r in data if isinstance(r, dict)]
    if isinstance(data, dict) and 'stationID' in data:
        return [data]
    raise WuError('bad-response', 'Weather Underground sent an unexpected answer.', retriable=True)


def current(api_key: str, station_id: str) -> Optional[dict]:
    """The station's latest observation (reported within the hour), or None."""
    recs = _records(_get('/v2/pws/observations/current', api_key, station_id))
    return recs[0] if recs else None


def today(api_key: str, station_id: str) -> List[dict]:
    """Today's records, oldest first (as often as every 5 minutes)."""
    return _records(_get('/v2/pws/observations/all/1day', api_key, station_id))


def history_day(api_key: str, station_id: str, date: str) -> List[dict]:
    """One past day's records (date YYYYMMDD, the station's calendar day)."""
    return _records(_get('/v2/pws/history/all', api_key, station_id, {'date': date}))


def station_summary(obs: Optional[dict], station_id: str) -> dict:
    """What the UI shows about a station: its name, software and last report;
    never its coordinates."""
    obs = obs or {}
    name = obs.get('neighborhood')
    software = obs.get('softwareType')
    return {
        'id': station_id,
        'name': name.strip() if isinstance(name, str) and name.strip() else None,
        'location': None,
        'software': software.strip()[:60] if isinstance(software, str) and software.strip() else None,
        'last_reading': reading_time(obs),
    }


def reading_time(record: dict) -> Optional[float]:
    t = record.get('epoch') if isinstance(record, dict) else None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
        return None
    return float(t)


# ------------------------------------------------------------------ readings
def _num(v) -> Optional[float]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


class Field:
    """A reading: where it is in a current observation (`now`) and in a
    history record (`past`); each a key, "imperial.key", or a function."""
    __slots__ = ('key', 'group', 'sensor', 'measure', 'label', 'units', 'default', 'factor', 'description',
                 'now', 'past')

    def __init__(self, key, group, sensor, measure, label, units, now, past, default=True, factor=None,
                 description=''):
        self.key, self.group, self.sensor, self.measure = key, group, sensor, measure
        self.label, self.units, self.default, self.factor = label, units, default, factor
        self.description, self.now, self.past = description, now, past

    @staticmethod
    def _pick(record: dict, where):
        if callable(where):
            return where(record)
        if where.startswith('imperial.'):
            units = record.get('imperial') if isinstance(record.get('imperial'), dict) else {}
            return _num(units.get(where[9:]))
        return _num(record.get(where))

    def value(self, record: dict, past: bool = False) -> Optional[float]:
        v = self._pick(record, self.past if past else self.now)
        if v is None:
            return None
        return round(v * self.factor, 2) if self.factor else v


def _mid_pressure(rec: dict) -> Optional[float]:
    units = rec.get('imperial') if isinstance(rec.get('imperial'), dict) else {}
    hi, lo = _num(units.get('pressureMax')), _num(units.get('pressureMin'))
    if hi is None or lo is None:
        return hi if lo is None else lo
    return (hi + lo) / 2


# Same sensor/measure names as Ambient Weather's catalog, so a station's
# series have the same ids whichever service it comes from.
CATALOG: List[Field] = [
    Field('temp', 'Outdoor', 'outdoor', 'temperature', 'Outdoor Temperature', '°F', 'imperial.temp', 'imperial.tempAvg'),
    Field('humidity', 'Outdoor', 'outdoor', 'humidity', 'Outdoor Humidity', '%', 'humidity', 'humidityAvg'),
    Field('dewpt', 'Outdoor', 'outdoor', 'dew_point', 'Dew Point', '°F', 'imperial.dewpt', 'imperial.dewptAvg'),
    Field('windChill', 'Outdoor', 'outdoor', 'wind_chill', 'Wind Chill', '°F', 'imperial.windChill',
          'imperial.windchillAvg', default=False),
    Field('heatIndex', 'Outdoor', 'outdoor', 'heat_index', 'Heat Index', '°F', 'imperial.heatIndex',
          'imperial.heatindexAvg', default=False),
    Field('windSpeed', 'Wind', 'wind', 'speed', 'Wind Speed', 'mph', 'imperial.windSpeed', 'imperial.windspeedAvg'),
    Field('windGust', 'Wind', 'wind', 'gust', 'Wind Gust', 'mph', 'imperial.windGust', 'imperial.windgustHigh'),
    Field('winddir', 'Wind', 'wind', 'direction', 'Wind Direction', '°', 'winddir', 'winddirAvg'),
    Field('precipRate', 'Rain', 'rain', 'rate', 'Rain Rate', 'in/hr', 'imperial.precipRate', 'imperial.precipRate'),
    Field('precipTotal', 'Rain', 'rain', 'today', 'Rain Today', 'in', 'imperial.precipTotal', 'imperial.precipTotal',
          description='Since midnight'),
    Field('pressure', 'Pressure', 'baro', 'pressure', 'Pressure', 'hPa', 'imperial.pressure', _mid_pressure,
          factor=INHG_TO_HPA, description='Sea-level pressure, converted from inHg'),
    Field('solarRadiation', 'Sun', 'solar', 'radiation', 'Solar Radiation', 'W/m²', 'solarRadiation',
          'solarRadiationHigh'),
    Field('uv', 'Sun', 'solar', 'uv', 'UV Index', 'UV', 'uv', 'uvHigh'),
]
FIELDS: Dict[str, Field] = {f.key: f for f in CATALOG}
GROUP_ORDER = ['Outdoor', 'Wind', 'Rain', 'Pressure', 'Sun']


def present_fields(record: dict, past: bool = False) -> List[Field]:
    """The catalog's fields this record has a value for, in catalog order."""
    return [f for f in CATALOG if f.value(record, past) is not None]
