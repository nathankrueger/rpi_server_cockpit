"""
The Monitor page's weather tile (issue: "rain at 7 degrees?", 2026-12-23):

* utils/open_meteo.conditions() against a fake Open-Meteo on loopback: what's
  asked, NBM's values where it reaches and best_match's elsewhere, dates in the
  place's own zone;
* utils/local_weather.py: finding a town, a day's weather (its commonest kind,
  only if it's likely; no snow on a warm day), your own thermometer in place
  of the model's temperature, today's high and low part measured;
* Places.outside_near(): which place stands in for a town;
* the route, and the tile itself (real monitor.html in headless Chromium).
"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from tests import test_monitor_sensor_tiles as tiles
from tests.test_sortable import _assert_all, _run
from utils import local_weather as lw
from utils import open_meteo as om

HOUR = 3600
MIDNIGHT = 1798009200               # 2026-12-23 00:00 in Billings (UTC-7)
NOW = MIDNIGHT + 9 * HOUR + 120     # 9:02 AM
TOWNS = {
    'Billings, Montana': ('Billings', 'Montana', 'United States', 45.78329, -108.50069),
    'Billings, MT': ('Billings', 'Montana', 'United States', 45.78329, -108.50069),
    'Washington': ('Washington D.C.', 'District of Columbia', 'United States', 38.89511, -77.03637),
    'London': ('London', 'England', 'United Kingdom', 51.50853, -0.12574),
}


class Fake:
    """api.open-meteo.com/v1/forecast and the geocoder. NBM covers west of -60°."""

    def __init__(self):
        self.asked = []
        self.fail = None
        self.temps = [10 + h % 24 for h in range(72)]           # 10 at midnight .. 33 at 11 PM
        self.codes = [1] * 72
        self.chance = [5, 80, 50]
        self.current = {'temperature_2m': 14.4, 'apparent_temperature': 7.6, 'relative_humidity_2m': 87,
                        'weather_code': 1, 'is_day': 1, 'wind_speed_10m': 1.8, 'wind_direction_10m': 203}
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.asked.append((u.path, q))
                status, body = fake.fail or (200, fake.answer(u.path, q))
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), H)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

    def answer(self, path, q):
        if path == '/search':
            t = TOWNS.get(q['name'])
            return {'results': [dict(zip(('name', 'admin1', 'country', 'latitude', 'longitude'), t))]} if t else {}
        temps = self.temps
        hourly = {'temperature_2m': temps, 'weather_code': self.codes,
                  'is_day': [int(8 <= h % 24 < 17) for h in range(72)]}
        daily = {'temperature_2m_max': [max(temps[d * 24:d * 24 + 24]) for d in range(3)],
                 'temperature_2m_min': [min(temps[d * 24:d * 24 + 24]) for d in range(3)],
                 'precipitation_probability_max': self.chance}

        def named(columns):
            if float(q['longitude']) > -60:                     # one model only: plain names
                return columns
            return {**{f'{k}_ncep_nbm_conus': v for k, v in columns.items()},
                    **{f'{k}_best_match': [99] * len(v) for k, v in columns.items()}}
        return {'utc_offset_seconds': -7 * HOUR, 'current': dict(self.current, time=NOW // 900 * 900),
                'hourly': {'time': [MIDNIGHT + h * HOUR for h in range(72)], **named(hourly)},
                'daily': {'time': [MIDNIGHT + d * 24 * HOUR for d in range(3)], **named(daily)}}


@pytest.fixture
def meteo(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(om, 'API', fake.base)
    monkeypatch.setattr(om, 'GEOCODING_API', fake.base)
    monkeypatch.setattr(lw, '_thermometers', None)
    lw.find_place.cache_clear()
    yield fake
    lw.find_place.cache_clear()
    fake.server.shutdown()
    fake.server.server_close()


def station(latest=(NOW - 60, 14.5), today=()):
    return lambda lat, lon: {'name': 'Home', 'latitude': 45.8, 'longitude': -108.3,
                             'series_name': 'Outdoor Temperature', 'latest': latest, 'today': list(today)}


# ------------------------------------------------------------------ the client
def test_conditions(meteo):
    w = om.conditions(45.8, -108.5)
    path, q = meteo.asked[0]
    assert path == '/forecast'
    assert (q['latitude'], q['longitude'], q['models']) == ('45.8', '-108.5', 'ncep_nbm_conus,best_match')
    assert (q['temperature_unit'], q['wind_speed_unit'], q['timezone']) == ('fahrenheit', 'mph', 'auto')
    assert w['model'] == om.NBM
    assert w['now'] == {'temperature': 14.4, 'feels_like': 7.6, 'humidity': 87, 'code': 1, 'is_day': 1,
                        'wind_mph': 1.8, 'wind_from': 203}
    assert w['hours'][3] == {'t': MIDNIGHT + 3 * HOUR, 'temperature': 13, 'code': 1, 'is_day': 0}
    # its own days, not UTC's
    assert w['days'][0] == {'date': '2026-12-23', 'start': MIDNIGHT, 'high': 33, 'low': 10, 'chance': 5}
    assert [d['date'] for d in w['days']] == ['2026-12-23', '2026-12-24', '2026-12-25']


def test_conditions_where_nbm_doesnt_reach(meteo):
    w = om.conditions(51.5, -0.1)
    assert w['model'] == om.BEST and w['hours'][3]['temperature'] == 13 and w['days'][0]['high'] == 33


def test_conditions_from_an_odd_answer(meteo):
    meteo.fail = (200, {'current': {}, 'hourly': None})
    with pytest.raises(om.OpenMeteoError):
        om.conditions(45.8, -108.5)


# ------------------------------------------------------------------ the town
def test_find_place(meteo):
    assert lw.find_place('Billings, Montana') == {'label': 'Billings, Montana', 'latitude': 45.8, 'longitude': -108.5}
    assert lw.find_place('London')['label'] == 'London, England, United Kingdom'
    assert lw.find_place('123 Main St, Billings, MT')['label'] == 'Billings, Montana'     # by its town
    assert lw.find_place('Washington, DC')['label'] == 'Washington D.C., District of Columbia'
    asked = len(meteo.asked)
    lw.find_place('London')
    assert len(meteo.asked) == asked                                                         # remembered
    with pytest.raises(lw.UnknownPlace, match='zzqqx'):
        lw.find_place('zzqqx')


# ------------------------------------------------------------------ what the weather is
@pytest.mark.parametrize('code,temp,want', [
    (71, 47, 61), (75, 41, 65), (66, 45, 61), (86, 50, 81),         # snow and ice above 40 °F: rain
    (71, 38, 71), (66, 31, 66), (73, 7, 73), (61, 47, 61), (3, 60, 3), (None, 60, None), (71, None, 71),
])
def test_plausible(code, temp, want):
    assert lw.plausible(code, temp) == want


def look(codes, temps=30, chance=80):
    temps = temps if isinstance(temps, list) else [temps] * 24
    return lw._look({'chance': chance}, [{'code': c, 'temperature': t, 'is_day': int(8 <= i < 17)}
                                         for i, (c, t) in enumerate(zip(codes, temps))])


def test_a_days_weather():
    assert look([3] * 8 + [1] * 9 + [3] * 7, chance=8) == 1             # its daytime sky, not the night's
    assert look([1] * 20 + [71] * 4, chance=20) == 1                    # snow, but hardly likely
    assert look([1] * 20 + [71] * 4, chance=80) == 71
    assert look([3] * 4 + [71] * 4 + [73] * 10 + [75] * 2 + [3] * 4) == 73
    assert look([71] * 24, chance=5) is None                            # nothing else to say
    assert look([None] * 24) is None
    # Washington DC, 2026-12-24: 68 °F and rain until a cold front late in the evening
    front = [61] * 14 + [3] * 2 + [51, 55, 63, 55, 61, 61, 71, 71]
    assert look(front, [61 + i / 2 for i in range(16)] + [63, 61, 57, 54, 51, 49, 39, 38]) == 61


def test_the_tile_without_a_thermometer(meteo):
    w = lw.weather('Billings, Montana', now=NOW)
    assert (w['temperature'], w['feels_like'], w['condition']) == (14.4, 7.6, 'Mostly sunny')
    assert (w['humidity'], w['wind_dir'], w['is_day']) == (87, 'SSW', True)
    assert (w['location'], w['place'], w['thermometer']) == ('Billings, Montana', None, None)
    assert (w['high'], w['low']) == (33, 10) and len(w['forecast']) == 3
    assert 'National Blend' in w['forecast_by']
    json.dumps(w)


def test_night_words(meteo):
    meteo.current.update(is_day=0, weather_code=0)
    w = lw.weather('Billings, Montana', now=NOW)
    assert (w['condition'], w['is_day']) == ('Clear', False)


def test_your_own_thermometer(meteo):
    # 10-minute means since yesterday: 12.7 at the coldest today, 5 yesterday evening
    today = [(MIDNIGHT - 2 * HOUR, 5.0)] + [(MIDNIGHT + i * 600, 19.0) for i in range(48)] + \
        [(MIDNIGHT + 8 * HOUR, 12.7), (MIDNIGHT + 9 * HOUR, 14.4)]
    lw.use_thermometers(station(latest=(NOW - 60, 18.4), today=today))
    w = lw.weather('Billings, Montana', now=NOW)
    assert w['temperature'] == 18.4
    assert w['feels_like'] == pytest.approx(11.6)                       # the model's wind chill, from the real temperature
    assert (w['location'], w['place']) == ('Billings, Montana', 'Home')
    assert w['thermometer'] == {'name': 'Outdoor Temperature', 'at': NOW - 60}
    assert meteo.asked[-1][1]['longitude'] == '-108.3'                  # the forecast is for that spot
    # measured so far (12.7, not the 10 the forecast had for midnight), the forecast from here on
    assert (w['high'], w['low']) == (33, 12.7) == (w['forecast'][0]['high'], w['forecast'][0]['low'])
    assert (w['forecast'][1]['high'], w['forecast'][1]['low']) == (33, 10)


def test_a_quiet_thermometer_isnt_now(meteo):
    lw.use_thermometers(station(latest=(NOW - 3 * HOUR, 40.0)))
    w = lw.weather('Billings, Montana', now=NOW)
    assert (w['temperature'], w['thermometer'], w['place']) == (14.4, None, 'Home')
    lw.use_thermometers(station(latest=None))
    assert lw.weather('Billings, Montana', now=NOW)['temperature'] == 14.4


# ------------------------------------------------------------------ which place stands in
def test_outside_near(timeseries_env, tmp_path):
    from timeseries.forecast import Places
    _, db = timeseries_env
    for sid, c in (('home', 14.5), ('cabin', -10.0)):
        for i in range(30):
            db.insert_datapoint(sid, c + (i % 2), NOW - 60 * i)
    metas = {'home': {'name': 'Outdoor', 'units': '°F'}, 'cabin': {'name': 'Cabin Outdoor', 'units': '°C'}}
    p = Places(lambda: db, config_path=str(tmp_path / 'f.json'), clock=lambda: NOW, meta=metas.get)

    def write(*entries):
        (tmp_path / 'f.json').write_text(json.dumps({'places': list(entries)}))
    home = {'id': 'a', 'name': 'Home', 'latitude': 45.8, 'longitude': -108.3, 'series': 'home'}
    cabin = {'id': 'b', 'name': 'Cabin', 'latitude': 46.0, 'longitude': -108.5, 'series': 'cabin'}
    assert p.outside_near(45.8, -108.5) is None                         # no places at all
    write(cabin, home)
    got = p.outside_near(45.8, -108.5)
    assert (got['name'], got['series_name'], got['latest']) == ('Home', 'Outdoor', (NOW, 14.5))     # the nearer one
    assert 3 <= len(got['today']) <= 4 and all(14.5 <= v <= 15.5 for _, v in got['today'])
    write(cabin)
    assert p.outside_near(45.8, -108.5)['latest'] == (NOW, pytest.approx(14.0))                     # °C read as °F
    assert p.outside_near(48.2, -106.6) is None                         # hundreds of km away
    write(dict(home, enabled=False))
    assert p.outside_near(45.8, -108.5) is None
    write({k: v for k, v in home.items() if k != 'series'}, dict(cabin, series='deleted'))
    assert p.outside_near(45.8, -108.5) is None                         # nothing measured there


# ------------------------------------------------------------------ the route
def test_route(client, meteo):
    r = client.post('/api/weather', json={'location': ' Billings, Montana '})
    assert r.status_code == 200 and r.get_json()['success'] is True and r.get_json()['temperature'] == 14.4
    for body in ({}, {'location': ''}, {'location': '  '}, {'location': 5}, [1]):
        assert client.post('/api/weather', json=body).status_code == 400
    r = client.post('/api/weather', json={'location': 'zzqqx'})
    assert r.status_code == 404 and 'zzqqx' in r.get_json()['error']
    meteo.fail = (503, {})
    r = client.post('/api/weather', json={'location': 'Billings, Montana'})
    assert r.status_code == 502 and r.get_json()['success'] is False
    assert '45.8' not in r.get_json()['error'] and 'http:' not in r.get_json()['error']


# ------------------------------------------------------------------ the tile
UI = r"""
await wait(2500);
const text = (sel) => document.querySelector(sel).textContent;
const show = (w) => renderWeather(Object.assign({}, window.__W, w));
show({});
check('the temperature', text('.weather-temp') === '15°', text('.weather-temp'));
check('the condition', text('.weather-condition') === 'Mostly sunny');
check('your place and its town', text('#weather-location-text') === 'Home · Billings, Montana', text('#weather-location-text'));
const tip = () => document.querySelector('.weather-location').title;
check('the tooltip says where it comes from', /^Temperature: Outdoor Temperature, .*\d:\d\d.*\nForecast: NOAA’s National Blend of Models \(Open-Meteo\)$/.test(tip()), tip());
const kind = () => document.getElementById('weather-icon').dataset.kind;
check('sun behind a cloud', kind() === 'cloud-sun', kind());
const uses = Array.from(document.querySelectorAll('#weather-forecast use')).map(u => u.getAttribute('href'));
check('a day each', JSON.stringify(uses) === JSON.stringify(['#i-cloud-sun', '#i-cloud-snow', '#i-cloud-rain']), uses);
const kinds = {0: 'moon', 2: 'cloud-moon', 3: 'cloud', 45: 'cloud-fog', 61: 'cloud-rain', 66: 'cloud-snow', 82: 'cloud-rain', 86: 'cloud-snow', 95: 'cloud-lightning'};
for (const c in kinds) { show({weather_code: +c, is_day: false}); check('icon for ' + c, kind() === kinds[c], kind()); }
show({weather_code: null, condition: null});
check('nothing known about the sky', kind() === 'cloud' && text('.weather-condition') === '');
show({place: null, thermometer: null, forecast_by: 'Open-Meteo'});
check('a town alone', text('#weather-location-text') === 'Billings, Montana' && tip() === 'Forecast: Open-Meteo', tip());
// a town that can't be found says so, once
let asked = 0;
const before = window.fetch;
window.fetch = (url, opts) => String(url).includes('/api/weather')
  ? (asked++, Promise.resolve({ok: false, status: 404, text: () => Promise.resolve('{"error": "Couldn’t find “zz”."}')})) : before(url, opts);
await updateWeather(true);
check('no such town', text('.weather-condition') === 'Couldn’t find “zz”.' && asked === 1, [text('.weather-condition'), asked]);
"""

ANSWER = {
    'success': True, 'location': 'Billings, Montana', 'place': 'Home', 'temperature': 14.5, 'feels_like': 7.7,
    'thermometer': {'name': 'Outdoor Temperature', 'at': NOW}, 'forecast_by': 'NOAA’s National Blend of Models',
    'condition': 'Mostly sunny', 'weather_code': 1, 'is_day': True, 'humidity': 87, 'wind_mph': 1.8, 'wind_dir': 'SSW',
    'high': 23.0, 'low': 12.7, 'forecast': [
        {'date': '2026-12-23', 'high': 23.0, 'low': 12.7, 'condition': 'Mostly sunny', 'weather_code': 1},
        {'date': '2026-12-24', 'high': 34.1, 'low': 23.1, 'condition': 'Snow', 'weather_code': 73},
        {'date': '2026-12-25', 'high': 40.1, 'low': 31.7, 'condition': 'Light rain', 'weather_code': 61}],
}


@pytest.mark.skipif(tiles.CHROMIUM is None, reason='chromium not installed')
def test_tile(tmp_path, monkeypatch):
    monkeypatch.setattr(tiles, 'TEST', f'window.__W = {json.dumps(ANSWER)};' + UI)
    _assert_all(_run(tiles._render(tmp_path), 1280, 1000))
