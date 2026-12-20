"""
Ambient Weather Network REST API (https://rt.ambientweather.net/v1): the
client and the catalog of readings a station reports.

Docs: github.com/ambient-weather/api-docs (docs/rest-api.md, docs/device-data.md).

* Two keys, both query parameters on every request, both created on the
  user's ambientweather.net account page: `applicationKey` (identifies the
  app) and `apiKey` (read access to one user's devices). **They are in the
  URL, so no error message here ever includes the URL.**
* `GET /devices`: the user's devices, each {macAddress, info, lastData}, with
  lastData the most recent reading (new ones take up to ~10 min to appear in
  history, but lastData updates with each upload, about once a minute).
* `GET /devices/{mac}?endDate=&limit=`: past readings, **newest first**, kept
  in 5- or 30-minute steps; a request looks back limit × 5 min from endDate
  (limit ≤ 288 = 24 h), so history is read a day per request.
* Rate limits: 1 request/s per apiKey, 3/s per applicationKey; over it, 429.
  `throttle()` spaces every request this process makes with one apiKey.
* Errors are {"error": "<code>"} with a status: 401 apiKey-invalid /
  applicationKey-invalid / *-missing / not-authorized, 404 device-not-found /
  date-invalid, 429 above-user-rate-limit / above-app-rate-limit, 500
  unknown-error. AmbientError carries the code, a message for people and
  whether trying again later can help.
* `dateutc` is milliseconds since 1970 UTC, rounded down to the minute.
"""
import json
import math
import socket
import threading
import time
from typing import Dict, List, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

API_BASE = 'https://rt.ambientweather.net/v1'   # tests point this at a local server
TIMEOUT_S = 15
MIN_INTERVAL_S = 1.1        # between requests with one apiKey (the limit is 1/s)
MAX_BODY = 4 * 1024 * 1024
HISTORY_LIMIT = 288         # records per history request: 24 h of 5-minute steps
INHG_TO_HPA = 33.8638866667
ACCOUNT_URL = 'https://ambientweather.net/account'


class AmbientError(Exception):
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
        """The keys themselves are wrong: retrying won't help until they change."""
        return self.code in ('apiKey-invalid', 'applicationKey-invalid', 'apiKey-missing',
                             'applicationKey-missing', 'apiKey-as-applicationKey')


_MESSAGES = {
    'apiKey-missing': 'Both keys are needed: an API key and an Application key.',
    'applicationKey-missing': 'Both keys are needed: an API key and an Application key.',
    'apiKey-invalid': 'Ambient Weather doesn’t accept that API key. Check it, or create a new one on your ambientweather.net account page.',
    'applicationKey-invalid': 'Ambient Weather doesn’t accept that Application key. Check it, or create a new one on your ambientweather.net account page.',
    'apiKey-as-applicationKey': 'The Application key field has an API key in it. Create an Application key on your ambientweather.net account page and use that.',
    'not-authorized': 'That station belongs to a different account.',
    'device-not-found': 'Ambient Weather doesn’t know that station any more.',
    'date-invalid': 'Ambient Weather refused the date asked for.',
    'above-user-rate-limit': 'Ambient Weather asked to slow down (too many requests).',
    'above-app-rate-limit': 'Ambient Weather asked to slow down (too many requests).',
    'unknown-error': 'Ambient Weather had an error. Trying again shortly.',
}

_throttle_lock = threading.Lock()
_last_request: Dict[str, float] = {}


def throttle(api_key: str):
    """Wait until this apiKey's last request was MIN_INTERVAL_S ago."""
    with _throttle_lock:
        now = time.monotonic()
        wait = _last_request.get(api_key, 0) + MIN_INTERVAL_S - now
        if wait > 0:
            time.sleep(wait)
            now = time.monotonic()
        _last_request[api_key] = now


def _get(path: str, app_key: str, api_key: str, params: Optional[dict] = None):
    if not app_key or not api_key:
        raise AmbientError('apiKey-missing', _MESSAGES['apiKey-missing'])
    query = {'applicationKey': app_key, 'apiKey': api_key}
    query.update(params or {})
    req = Request(f'{API_BASE}{path}?{urlencode(query)}',
                  headers={'User-Agent': 'cockpit-dashboard', 'Accept': 'application/json'})
    throttle(api_key)
    try:
        with urlopen(req, timeout=TIMEOUT_S) as r:
            raw = r.read(MAX_BODY + 1)
    except HTTPError as e:
        try:
            body = json.loads(e.read(65536) or b'{}')
        except (ValueError, OSError):
            body = {}
        code = body.get('error') if isinstance(body, dict) else None
        code = code if isinstance(code, str) else ''
        if code.startswith('You are using an apiKey as your applicationKey'):
            code = 'apiKey-as-applicationKey'
        if e.code == 429 or code.startswith('above-'):
            retry = _retry_after(e.headers.get('Retry-After') if e.headers else None)
            raise AmbientError(code or 'above-user-rate-limit', _MESSAGES['above-user-rate-limit'], e.code,
                               retriable=True, retry_after=retry) from None
        if code in _MESSAGES and code != 'unknown-error':
            raise AmbientError(code, _MESSAGES[code], e.code, retriable=False) from None
        if e.code >= 500 or code == 'unknown-error':
            raise AmbientError(code or 'server-error', f'Ambient Weather answered HTTP {e.code}. Trying again shortly.',
                               e.code, retriable=True) from None
        raise AmbientError(code or 'http-error', f'Ambient Weather answered HTTP {e.code}'
                           + (f' ({code})' if code else '') + '.', e.code) from None
    except (URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as e:
        reason = getattr(e, 'reason', None) or e
        raise AmbientError('unreachable', f'Couldn’t reach ambientweather.net ({_reason(reason)}).',
                           retriable=True) from None
    if len(raw) > MAX_BODY:
        raise AmbientError('too-large', 'Ambient Weather sent an unexpectedly large answer.', retriable=True)
    try:
        return json.loads(raw)
    except ValueError:
        raise AmbientError('bad-response', 'Ambient Weather sent something that isn’t JSON.', retriable=True) from None


def _reason(reason) -> str:
    text = str(reason) or reason.__class__.__name__
    if 'timed out' in text.lower():
        return 'timed out'
    return text[:120]


def _retry_after(value) -> float:
    try:
        return min(300.0, max(1.0, float(value)))
    except (TypeError, ValueError):
        return 5.0


def list_devices(app_key: str, api_key: str) -> List[dict]:
    """Every device on the account, each with its latest reading."""
    data = _get('/devices', app_key, api_key)
    if not isinstance(data, list):
        raise AmbientError('bad-response', 'Ambient Weather sent an unexpected answer.', retriable=True)
    return [d for d in data if isinstance(d, dict) and isinstance(d.get('macAddress'), str)]


def device_history(app_key: str, api_key: str, mac: str, end_ms: Optional[int] = None,
                   limit: int = HISTORY_LIMIT) -> List[dict]:
    """Past readings up to end_ms (default now), newest first."""
    params = {'limit': int(limit)}
    if end_ms is not None:
        params['endDate'] = int(end_ms)
    data = _get(f'/devices/{quote(mac, safe=":")}', app_key, api_key, params)   # colons raw, as in the docs
    if not isinstance(data, list):
        raise AmbientError('bad-response', 'Ambient Weather sent an unexpected answer.', retriable=True)
    return [r for r in data if isinstance(r, dict)]


def device_summary(device: dict) -> dict:
    """What the UI shows about a station: never its street address or exact
    coordinates (the docs ask apps not to show them)."""
    info = device.get('info') if isinstance(device.get('info'), dict) else {}
    coords = info.get('coords') if isinstance(info.get('coords'), dict) else {}
    last = device.get('lastData') if isinstance(device.get('lastData'), dict) else {}
    mac = device.get('macAddress', '')
    return {
        'mac': mac,
        'name': info.get('name') if isinstance(info.get('name'), str) else None,
        'location': coords.get('location') if isinstance(coords.get('location'), str) else None,
        'last_reading': reading_time(last),
    }


# ------------------------------------------------------------------ readings
class Field:
    __slots__ = ('key', 'group', 'sensor', 'measure', 'label', 'units', 'default', 'factor', 'description')

    def __init__(self, key, group, sensor, measure, label, units, default=True, factor=None, description=''):
        self.key = key
        self.group = group
        self.sensor = sensor
        self.measure = measure
        self.label = label
        self.units = units
        self.default = default
        self.factor = factor
        self.description = description

    def value(self, record: dict) -> Optional[float]:
        v = record.get(self.key)
        if isinstance(v, bool) or v is None:
            return None
        try:
            v = float(v)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(v):
            return None
        return round(v * self.factor, 2) if self.factor else v


def _catalog() -> List[Field]:
    F = Field
    out = [
        F('tempf', 'Outdoor', 'outdoor', 'temperature', 'Outdoor Temperature', '°F'),
        F('humidity', 'Outdoor', 'outdoor', 'humidity', 'Outdoor Humidity', '%'),
        F('feelsLike', 'Outdoor', 'outdoor', 'feels_like', 'Feels Like', '°F', description='Wind chill below 50 °F, heat index above 68 °F'),
        F('dewPoint', 'Outdoor', 'outdoor', 'dew_point', 'Dew Point', '°F'),
        F('tempinf', 'Indoor', 'indoor', 'temperature', 'Indoor Temperature', '°F', description='At the display console'),
        F('humidityin', 'Indoor', 'indoor', 'humidity', 'Indoor Humidity', '%', description='At the display console'),
        F('feelsLikein', 'Indoor', 'indoor', 'feels_like', 'Indoor Feels Like', '°F', default=False),
        F('dewPointin', 'Indoor', 'indoor', 'dew_point', 'Indoor Dew Point', '°F', default=False),
        F('windspeedmph', 'Wind', 'wind', 'speed', 'Wind Speed', 'mph'),
        F('windgustmph', 'Wind', 'wind', 'gust', 'Wind Gust', 'mph', description='Highest in the last 10 minutes'),
        F('maxdailygust', 'Wind', 'wind', 'max_gust_today', 'Max Gust Today', 'mph', default=False),
        F('winddir', 'Wind', 'wind', 'direction', 'Wind Direction', '°'),
        F('windspdmph_avg10m', 'Wind', 'wind', 'speed_avg10m', 'Wind Speed (10-min avg)', 'mph', default=False),
        F('winddir_avg10m', 'Wind', 'wind', 'direction_avg10m', 'Wind Direction (10-min avg)', '°', default=False),
        F('hourlyrainin', 'Rain', 'rain', 'rate', 'Rain Rate', 'in/hr', description='The rate now, not the last hour’s total'),
        F('dailyrainin', 'Rain', 'rain', 'today', 'Rain Today', 'in'),
        F('eventrainin', 'Rain', 'rain', 'event', 'Rain This Event', 'in', default=False),
        F('24hourrainin', 'Rain', 'rain', 'last_24h', 'Rain Last 24 Hours', 'in', default=False),
        F('weeklyrainin', 'Rain', 'rain', 'week', 'Rain This Week', 'in', default=False),
        F('monthlyrainin', 'Rain', 'rain', 'month', 'Rain This Month', 'in', default=False),
        F('yearlyrainin', 'Rain', 'rain', 'year', 'Rain This Year', 'in', default=False),
        F('baromrelin', 'Pressure', 'baro', 'pressure', 'Pressure', 'hPa', factor=INHG_TO_HPA,
          description='Relative (sea-level) pressure, converted from inHg'),
        F('baromabsin', 'Pressure', 'baro', 'absolute', 'Absolute Pressure', 'hPa', default=False, factor=INHG_TO_HPA,
          description='Station pressure, converted from inHg'),
        F('solarradiation', 'Sun', 'solar', 'radiation', 'Solar Radiation', 'W/m²'),
        F('uv', 'Sun', 'solar', 'uv', 'UV Index', 'UV'),
        F('pm25', 'Air quality', 'air', 'pm25', 'PM2.5', 'µg/m³'),
        F('pm25_24h', 'Air quality', 'air', 'pm25_24h', 'PM2.5 (24-h avg)', 'µg/m³', default=False),
        F('aqi_pm25', 'Air quality', 'air', 'aqi', 'Air Quality Index', 'AQI'),
        F('pm25_in', 'Air quality', 'indoor', 'pm25', 'Indoor PM2.5', 'µg/m³'),
        F('aqi_pm25_in', 'Air quality', 'indoor', 'aqi', 'Indoor AQI', 'AQI', default=False),
        F('co2', 'Air quality', 'indoor', 'co2', 'CO₂', 'ppm'),
        F('pm25_in_aqin', 'Air quality', 'aqin', 'pm25', 'AQIN PM2.5', 'µg/m³'),
        F('pm10_in_aqin', 'Air quality', 'aqin', 'pm10', 'AQIN PM10', 'µg/m³'),
        F('co2_in_aqin', 'Air quality', 'aqin', 'co2', 'AQIN CO₂', 'ppm'),
        F('aqi_pm25_aqin', 'Air quality', 'aqin', 'aqi', 'AQIN AQI', 'AQI', default=False),
        F('pm_in_temp_aqin', 'Air quality', 'aqin', 'temperature', 'AQIN Temperature', '°F', default=False),
        F('pm_in_humidity_aqin', 'Air quality', 'aqin', 'humidity', 'AQIN Humidity', '%', default=False),
        F('lightning_day', 'Lightning', 'lightning', 'today', 'Lightning Strikes Today', 'strikes'),
        F('lightning_hour', 'Lightning', 'lightning', 'last_hour', 'Lightning Strikes (last hour)', 'strikes'),
        F('lightning_distance', 'Lightning', 'lightning', 'distance', 'Lightning Distance', 'mi'),
    ]
    for n in range(1, 11):
        out.append(F(f'temp{n}f', 'Extra sensors', f'sensor{n}', 'temperature', f'Sensor {n} Temperature', '°F'))
        out.append(F(f'humidity{n}', 'Extra sensors', f'sensor{n}', 'humidity', f'Sensor {n} Humidity', '%'))
    for n in range(1, 11):
        out.append(F(f'soiltemp{n}', 'Soil', f'soil{n}', 'temperature', f'Soil {n} Temperature', '°F'))
        out.append(F(f'soilhum{n}', 'Soil', f'soil{n}', 'moisture', f'Soil {n} Moisture', '%'))
    for n in range(1, 9):
        out.append(F(f'leafwetness{n}', 'Soil', f'leaf{n}', 'wetness', f'Leaf {n} Wetness', '%', default=False))
    for n in range(1, 5):
        out.append(F(f'leak{n}', 'Leak', f'leak{n}', 'state', f'Leak Sensor {n}', '',
                     description='0 = OK, 1 = leak, 2 = offline'))
    out.append(F('battout', 'Battery', 'battery', 'outdoor', 'Outdoor Battery', '', default=False, description='1 = OK, 0 = low'))
    out.append(F('battin', 'Battery', 'battery', 'indoor', 'Console Battery', '', default=False, description='1 = OK, 0 = low'))
    for n in range(1, 11):
        out.append(F(f'batt{n}', 'Battery', 'battery', f'sensor{n}', f'Sensor {n} Battery', '', default=False,
                     description='1 = OK, 0 = low'))
    return out


CATALOG: List[Field] = _catalog()
FIELDS: Dict[str, Field] = {f.key: f for f in CATALOG}
GROUP_ORDER = ['Outdoor', 'Indoor', 'Wind', 'Rain', 'Pressure', 'Sun', 'Air quality', 'Lightning',
               'Extra sensors', 'Soil', 'Leak', 'Battery']


def present_fields(record: dict) -> List[Field]:
    """The catalog's fields this reading has a value for, in catalog order."""
    return [f for f in CATALOG if f.value(record) is not None]


def reading_time(record: dict) -> Optional[float]:
    """A reading's time in seconds, from dateutc (ms)."""
    t = record.get('dateutc') if isinstance(record, dict) else None
    if isinstance(t, bool) or not isinstance(t, (int, float)) or not math.isfinite(t) or t <= 0:
        return None
    return t / 1000.0
