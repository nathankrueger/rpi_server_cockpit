"""
The weather forecast and "Predict from weather":

* utils/open_meteo.py against a fake Open-Meteo on loopback (the forecast,
  ensemble, previous-runs and place search APIs, their errors; never the place
  in a message);
* timeseries/forecast.py: the places (their file, ids never used again, the
  first version's file, names, a change by hand), and each one's forecast (the
  poll schedule, the outlook: the leading model carried on by the ensemble,
  the ensemble widened to the measured misses, the check against the station,
  or without one against itself and its own past as the outside);
* timeseries/thermal.py (Newton's law of cooling fitted: known time
  constants recovered, disturbances dropped, the gain cap) and steady_fit
  (a setup change, long ago or within the last days);
* timeseries/weather.py on a made-up building whose true future is known (a
  space following the outside, one inside another, a cold snap, already
  below, the outside itself, a camper away and back, waiting states), and at
  which place: with and without a station, the one suggested, one removed;
* the routes.
"""
import re
import json
import math
import os
import random
import stat
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

HOUR = 3600.0
DAY = 86400.0
NOW_H = 497222                      # epoch hours
NOW = NOW_H * HOUR + 1200           # 20 minutes into the hour
LAT, LON = 39.7, -105.2


# ------------------------------------------------------------------ fixtures
@pytest.fixture
def an(timeseries_pkg):
    from timeseries import analysis
    return analysis


@pytest.fixture
def th(timeseries_pkg):
    from timeseries import thermal
    return thermal


@pytest.fixture
def wx(timeseries_pkg):
    from timeseries import weather
    return weather


@pytest.fixture
def fmod(timeseries_pkg):
    from timeseries import forecast
    yield forecast
    forecast.set_places(None)


class Series:
    """A DB stand-in: {series id: [(time, value)]}, read as means like query_means()."""

    def __init__(self, data):
        self.data = data

    def query_means(self, sid, start, end, width):
        out = {}
        for t, v in self.data.get(sid, []):
            if start <= t <= end:
                out.setdefault(int(t // width), []).append((t, v))
        return [(sum(t for t, _ in b) / len(b), sum(v for _, v in b) / len(b)) for _, b in sorted(out.items())]


def words(parts):
    return ''.join(p if isinstance(p, str) else '#' for p in parts)


# ------------------------------------------------------------------ a fake Open-Meteo
def truth_c(t):
    """The made-up outside, °C, at an instant."""
    return 2 + 5 * math.sin(2 * math.pi * t / DAY) + 3 * math.sin(2 * math.pi * t / (5 * DAY))


class FakeOpenMeteo:
    """api.open-meteo.com/v1/forecast, ensemble-api…/v1/ensemble,
    previous-runs-api…/v1/forecast and geocoding-api…/v1/search, on one
    loopback server under /api, /ens, /prev and /geo. NBM runs 11 days (and
    only west of 0°), ECMWF and GFS are 3 °C warm; the ensemble's mean is 2 °C
    warm, its runs ±1 and ±0.5 around it; a forecast made N days ahead was
    LEAD_OFF × N °C warm."""
    LEAD_OFF = 0.5
    SPREAD = (-1.0, -0.5, 0.0, 0.5, 1.0)

    def __init__(self, now):
        self.now = now
        self.requests = []
        self.fail = []              # queued (status, body, headers)
        handler = self._handler()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def hours(self, days):
        start = int(self.now // DAY * DAY)
        return [start + i * HOUR for i in range(days * 24)]

    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body, headers=None):
                raw = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.requests.append((u.path, q, dict(self.headers)))
                if fake.fail:
                    return self._send(*fake.fail.pop(0))
                if u.path == '/geo/v1/search':
                    return self._send(200, {'generationtime_ms': 1, **({'results': [
                        {'name': 'Golden', 'admin1': 'Colorado', 'country': 'United States', 'latitude': 39.75554, 'longitude': -105.2211},
                        {'name': 'Golden', 'country': 'Canada', 'latitude': 51.29808, 'longitude': -116.96311},
                        {'name': 'Nowhere', 'latitude': None}]} if q['name'] == 'golden' else {})})
                if q.get('timeformat') != 'unixtime' or q.get('timezone') != 'GMT':
                    return self._send(400, {'error': True, 'reason': 'expected unixtime GMT'})
                if u.path == '/api/v1/forecast':
                    times = fake.hours(int(q['forecast_days']))
                    models = q['models'].split(',')
                    hourly = {'time': times}
                    for m in models:
                        if m == 'ncep_nbm_conus' and float(q['longitude']) > 0:
                            continue                                    # it doesn't cover the place
                        if m == 'ncep_nbm_conus':
                            vals = [truth_c(t) if t < fake.now + 11 * DAY else None for t in times]
                        else:
                            vals = [truth_c(t) + 3 for t in times]
                        hourly['temperature_2m' if len(models) == 1 else f'temperature_2m_{m}'] = vals
                    return self._send(200, {'latitude': 39.7, 'longitude': -105.2, 'elevation': 1655.0, 'hourly': hourly})
                if u.path == '/ens/v1/ensemble':
                    times = fake.hours(int(q['forecast_days']))
                    hourly = {'time': times}
                    for i, d in enumerate(fake.SPREAD):
                        key = 'temperature_2m' if i == 0 else f'temperature_2m_member{i:02d}'
                        hourly[key] = [truth_c(t) + 2 + d for t in times]
                    return self._send(200, {'latitude': 39.7, 'longitude': -105.2, 'hourly': hourly})
                if u.path == '/prev/v1/forecast' and q['models'] == 'ncep_nbm_conus' and float(q['longitude']) > 0:
                    return self._send(400, {'error': True, 'reason': 'No data is available for this location'})
                if u.path == '/prev/v1/forecast':
                    import calendar
                    import time as _t
                    a = calendar.timegm(_t.strptime(q['start_date'], '%Y-%m-%d'))
                    b = calendar.timegm(_t.strptime(q['end_date'], '%Y-%m-%d')) + DAY
                    times = [a + i * HOUR for i in range(int((b - a) // HOUR))]
                    hourly = {'time': times}
                    for name in q['hourly'].split(','):
                        lead = int(name.rsplit('day', 1)[1]) if 'previous_day' in name else 0
                        hourly[name] = [truth_c(t) + fake.LEAD_OFF * lead for t in times]
                    return self._send(200, {'latitude': 39.7, 'longitude': -105.2, 'hourly': hourly})
                return self._send(404, {'error': True, 'reason': 'Not found'})
        return H


@pytest.fixture
def meteo(timeseries_pkg, monkeypatch):
    from utils import open_meteo as om
    fake = FakeOpenMeteo(NOW)
    monkeypatch.setattr(om, 'API', fake.base + '/api/v1')
    monkeypatch.setattr(om, 'ENSEMBLE_API', fake.base + '/ens/v1')
    monkeypatch.setattr(om, 'PREVIOUS_API', fake.base + '/prev/v1')
    monkeypatch.setattr(om, 'GEOCODING_API', fake.base + '/geo/v1')
    yield fake
    fake.close()


def station_readings(days=70):
    """The station's outdoor readings, °F, every hour up to now."""
    out = []
    t = NOW_H * HOUR - days * DAY
    while t <= NOW:
        out.append((t, truth_c(t) * 1.8 + 32))
        t += HOUR
    return out


STATION = {'id': 'out', 'name': 'Outdoor Temperature', 'units': '°F'}


def places(fmod, tmp_path, clock=None, data=None, locate=None, candidates=None, metas=None):
    metas = metas or {'out': STATION, 'hum': {'id': 'hum', 'name': 'Humidity', 'units': '%'}}
    clock = clock or (lambda: NOW)
    db = Series(data if data is not None else {'out': station_readings()})
    return fmod.Places(lambda: db, config_path=str(tmp_path / 'forecast.json'), clock=clock,
                       meta=metas.get, locate=locate or (lambda sid: None),
                       candidates=candidates or (lambda: [dict(STATION, station=True)]))


HOME = {'name': 'Home', 'series': 'out', 'latitude': LAT, 'longitude': LON}
CABIN = {'name': 'Cabin', 'latitude': 44.1, 'longitude': -121.3}


# ------------------------------------------------------------------ Open-Meteo client
def test_client_reads_each_api(meteo, timeseries_pkg):
    from utils import open_meteo as om
    got = om.forecast(LAT, LON, models=(om.NBM, om.ECMWF), days=16)
    assert set(got['models']) == {om.NBM, om.ECMWF} and len(got['times']) == 16 * 24
    assert got['elevation'] == 1655.0
    nbm = got['models'][om.NBM]
    assert nbm[0] == pytest.approx(truth_c(got['times'][0])) and nbm[-1] is None
    path, q, headers = meteo.requests[-1]
    assert q['models'] == 'ncep_nbm_conus,ecmwf_ifs025' and q['hourly'] == 'temperature_2m'
    assert q['latitude'] == '39.7' and q['forecast_days'] == '16'
    assert headers['User-Agent'] == 'cockpit-dashboard'
    one = om.forecast(LAT, LON, models=(om.GFS,), days=2)          # one model: plain temperature_2m
    assert list(one['models']) == [om.GFS] and len(one['models'][om.GFS]) == 48
    ens = om.ensemble(LAT, LON, days=15)
    assert len(ens['members']) == len(FakeOpenMeteo.SPREAD) and len(ens['times']) == 15 * 24
    prev = om.previous_runs(LAT, LON, om.NBM, '2026-11-01', '2026-11-03')
    assert sorted(prev['leads']) == list(range(8)) and len(prev['times']) == 72
    assert prev['leads'][3][0] == pytest.approx(truth_c(prev['times'][0]) + 1.5)


@pytest.mark.parametrize('status, body, headers, code, retriable, retry_after', [
    (429, {'error': True, 'reason': 'Too many'}, {'Retry-After': '120'}, 'rate-limited', True, 120),
    (429, {}, {}, 'rate-limited', True, 60),
    (503, b'down', {}, 'server-error', True, None),
    (400, {'error': True, 'reason': 'Latitude must be in range of -90 to 90°. Given: 39.7.'}, {}, 'refused', False, None),
    (200, b'not json', {}, 'bad-response', True, None),
    (200, {'nothing': 1}, {}, 'bad-response', True, None),
])
def test_client_errors(meteo, timeseries_pkg, status, body, headers, code, retriable, retry_after):
    from utils import open_meteo as om
    meteo.fail.append((status, body, headers))
    with pytest.raises(om.OpenMeteoError) as e:
        om.forecast(LAT, LON)
    assert e.value.code == code and e.value.retriable == retriable
    if retry_after:
        assert e.value.retry_after == retry_after
    assert '127.0.0.1' not in e.value.message and 'latitude=' not in e.value.message


def test_client_unreachable_never_names_the_place(timeseries_pkg, monkeypatch):
    from utils import open_meteo as om
    monkeypatch.setattr(om, 'API', 'http://127.0.0.1:9/v1')
    with pytest.raises(om.OpenMeteoError) as e:
        om.forecast(LAT, LON)
    assert e.value.code == 'unreachable' and e.value.retriable
    assert '39.7' not in e.value.message and '127.0.0.1' not in e.value.message


def test_check_location(timeseries_pkg):
    from utils import open_meteo as om
    assert om.check_location('39.7', -105.2) == (39.7, -105.2)
    for lat, lon in ((91, 0), (0, -181), ('x', 0), (True, 0), (None, 0), (float('nan'), 0)):
        with pytest.raises(ValueError):
            om.check_location(lat, lon)


def test_client_searches_places(meteo, timeseries_pkg):
    from utils import open_meteo as om
    got = om.search('golden')
    assert got == [{'name': 'Golden', 'region': 'Colorado', 'country': 'United States', 'latitude': 39.8, 'longitude': -105.2},
                   {'name': 'Golden', 'region': '', 'country': 'Canada', 'latitude': 51.3, 'longitude': -117.0}]
    assert om.search('zzzz') == []
    meteo.fail.append((200, b'[1]', {}))
    with pytest.raises(om.OpenMeteoError):
        om.search('golden')


# ------------------------------------------------------------------ the places
def test_no_places_is_off_and_asks_nothing(fmod, tmp_path, meteo):
    svc = places(fmod, tmp_path)
    st = svc.status()
    assert st['places'] == [] and st['candidates'][0]['id'] == 'out' and st['config_error'] is None
    assert svc.list() == [] and svc.get('first') is None and not meteo.requests
    assert not os.path.exists(svc.config_path)


def test_create_checks_and_keeps_it_private(fmod, tmp_path):
    from timeseries.station_source import SourceError
    svc = places(fmod, tmp_path, locate=lambda sid: (39.73456, -105.22345) if sid == 'out' else None)
    for body, why in (({'name': 'Home', 'series': 'out'}, 'Enter the location'),
                      (dict(HOME, name='  '), 'Give the place a name'),
                      (dict(HOME, name='x' * 41), 'up to 40'),
                      (dict(HOME, series='gone'), 'No such series'),
                      (dict(HOME, series='hum'), 'isn’t a temperature'),
                      ({'name': 'Home', 'from_station': True}, 'outdoor temperature first'),
                      (dict(HOME, latitude=95), 'between'),
                      (dict(HOME, enabled='yes'), 'true or false'),
                      ('nope', 'JSON object')):
        with pytest.raises(SourceError, match=why):
            svc.create(body)
    assert not os.path.exists(svc.config_path)
    home = svc.create({'name': ' Home ', 'series': 'out', 'from_station': True})
    st = home.status()
    # the station's place to a tenth of a degree, nothing finer, on disk or in the status
    assert (st['name'], st['latitude'], st['longitude'], st['place']) == ('Home', 39.7, -105.2, 'station')
    raw = open(svc.config_path).read()
    assert '39.73' not in raw and '105.22' not in raw
    assert stat.S_IMODE(os.stat(svc.config_path).st_mode) == 0o600
    # one that's typed no finer either
    st = svc.update(home.id, {'latitude': 47.123456, 'longitude': '-113.5678'}).status()
    assert (st['latitude'], st['longitude'], st['place']) == (47.1, -113.6, 'typed')
    assert '47.12' not in open(svc.config_path).read()
    assert st['series'] == 'out' and st['series_name'] == 'Outdoor Temperature' and st['units'] == '°F'
    st = svc.update(home.id, {'enabled': False}).status()
    assert st['state'] == 'off' and not st['enabled'] and st['name'] == 'Home'
    assert svc.update('nope', {'enabled': True}) is None and svc.remove('nope') is False


def test_several_places(fmod, tmp_path):
    from timeseries.station_source import SourceError
    svc = places(fmod, tmp_path)
    home, cabin = svc.create(HOME), svc.create(CABIN)
    assert [p['name'] for p in svc.status()['places']] == ['Home', 'Cabin'] and home.id != cabin.id
    assert svc.get(home.id) is home and svc.get(cabin.id) is cabin                  # the same ones, not new each time
    with pytest.raises(SourceError, match='already a place called home'):
        svc.create(dict(CABIN, name='home'))
    with pytest.raises(SourceError, match='already the outside at Home'):
        svc.update(cabin.id, {'series': 'out'})
    assert svc.update(cabin.id, {'name': 'Cabin'}) is cabin                         # its own name isn't taken
    before = svc.version()
    st = svc.update(cabin.id, {'name': 'Lake'}).status()
    assert st['name'] == 'Lake' and st['latitude'] == 44.1 and svc.version() != before
    # a place without a series: in the units the temperatures here are recorded in
    assert st['series'] is None and st['units'] == '°F'
    # removed: gone and stopped, and its id isn't used again
    ids = {home.id, cabin.id}
    assert svc.remove(home.id) and home._stopped.is_set() and [p.id for p in svc.list()] == [cabin.id]
    for _ in range(5):
        p = svc.create(HOME)
        assert p.id not in ids
        ids.add(p.id)
        svc.remove(p.id)
    svc.remove(cabin.id)
    assert not os.path.exists(svc.config_path) and svc.list() == []


def test_most_places(fmod, tmp_path, monkeypatch):
    from timeseries.station_source import SourceError
    monkeypatch.setattr(fmod, 'MAX_PLACES', 2)
    svc = places(fmod, tmp_path)
    svc.create(HOME)
    svc.create(CABIN)
    with pytest.raises(SourceError, match='At most 2'):
        svc.create(dict(CABIN, name='Third'))


def test_the_first_versions_file_is_a_place(fmod, tmp_path):
    """One place, its settings at the top level: read as one, with an id that
    stays, and written the new way by its first change."""
    svc = places(fmod, tmp_path)
    with open(svc.config_path, 'w') as f:
        json.dump({'series': 'out', 'latitude': 39.7123, 'longitude': -105.2, 'place': 'station'}, f)
    [st] = svc.status()['places']
    assert (st['id'], st['name'], st['latitude'], st['place'], st['series']) == ('first', 'Home', 39.7, 'station', 'out')
    assert 'places' not in json.load(open(svc.config_path))
    cabin = svc.create(CABIN)
    assert [p.id for p in svc.list()] == ['first', cabin.id]
    raw = json.load(open(svc.config_path))
    assert [e['id'] for e in raw['places']] == ['first', cabin.id] and raw['places'][0]['latitude'] == 39.7123
    svc.update('first', {'name': 'Farm'})
    assert svc.config('first')['name'] == 'Farm' and svc.config('first')['series'] == 'out'


def test_changed_by_hand(fmod, tmp_path):
    svc = places(fmod, tmp_path)
    home = svc.create(HOME)
    with open(svc.config_path, 'w') as f:
        json.dump({'places': [{'name': 'Barn', 'latitude': 1, 'longitude': 2}, 'junk', {'id': home.id, 'latitude': 'x'}]}, f)
    barn, again = svc.list()
    assert barn.id == 'place-1' and barn.config()['name'] == 'Barn' and again is home
    assert not again.status()['configured'] and again.status()['state'] == 'off'
    assert again.poll_once() is None


def test_station_without_a_place(fmod, tmp_path):
    from timeseries.station_source import SourceError
    svc = places(fmod, tmp_path)
    with pytest.raises(SourceError, match='doesn’t say where'):
        svc.create({'name': 'Home', 'series': 'out', 'from_station': True})


def test_broken_config_is_kept(fmod, tmp_path):
    from timeseries.station_source import SourceError
    svc = places(fmod, tmp_path)
    home = svc.create(HOME)
    with open(svc.config_path, 'w') as f:
        f.write('{nope')
    assert 'isn’t valid JSON' in svc.status()['config_error']
    assert svc.list() == [home] and not home._stopped.is_set()           # what's running goes on
    for change in (lambda: svc.create(CABIN), lambda: svc.update(home.id, {'enabled': False}), lambda: svc.remove(home.id)):
        with pytest.raises(SourceError) as e:
            change()
        assert e.value.status == 409
    assert open(svc.config_path).read() == '{nope'


def test_started_places_poll_and_stop(fmod, tmp_path, meteo):
    """Started: one that's there, one added later, each on its own thread."""
    import time
    svc = places(fmod, tmp_path)
    home = svc.create(HOME)
    svc.start()
    cabin = svc.create(CABIN)
    until = time.time() + 10
    while time.time() < until and not all(p.status()['state'] == 'ok' for p in (home, cabin)):
        time.sleep(0.02)
    assert home.status()['state'] == cabin.status()['state'] == 'ok'
    assert {q['latitude'] for path, q, _ in meteo.requests if path == '/api/v1/forecast'} == {'39.7', '44.1'}
    thread = cabin._thread
    svc.remove(cabin.id)
    thread.join(5)
    assert not thread.is_alive() and home._thread.is_alive()
    svc.stop()
    home._thread.join(5)
    assert not home._thread.is_alive()


def test_poll_schedule(fmod, tmp_path, meteo):
    now = [NOW]
    all_ = places(fmod, tmp_path, clock=lambda: now[0])
    svc = all_.create(HOME)
    paths = lambda: [p for p, _, _ in meteo.requests]          # noqa: E731
    delay = svc.poll_once()
    assert sorted(paths()) == ['/api/v1/forecast', '/ens/v1/ensemble', '/prev/v1/forecast']
    assert delay == pytest.approx(3 * HOUR)
    st = svc.status()
    assert st['state'] == 'ok' and st['ensemble']['members'] == 5
    assert st['forecast']['models'] == ['ncep_nbm_conus', 'ecmwf_ifs025', 'gfs_seamless']
    # how far off NBM was, in the series' units: LEAD_OFF °C per day ahead
    leads = {l['day']: l for l in st['verification']['leads']}
    assert sorted(leads) == list(range(8))
    for day, l in leads.items():
        assert l['bias'] == pytest.approx(FakeOpenMeteo.LEAD_OFF * day * 1.8, abs=0.02)
        assert l['rmse'] == pytest.approx(FakeOpenMeteo.LEAD_OFF * day * 1.8, abs=0.02)
    meteo.requests.clear()
    now[0] += HOUR
    svc.poll_once()
    assert paths() == []
    now[0] += 2 * HOUR                                   # 3 h: the forecast again
    svc.poll_once()
    assert paths() == ['/api/v1/forecast']
    meteo.requests.clear()
    now[0] += 3 * HOUR                                   # 6 h: and the ensemble
    svc.poll_once()
    assert sorted(paths()) == ['/api/v1/forecast', '/ens/v1/ensemble']
    meteo.requests.clear()
    all_.update(svc.id, {'latitude': 47.0, 'longitude': -113.0})  # somewhere else: everything again
    svc.poll_once()
    assert sorted(paths()) == ['/api/v1/forecast', '/ens/v1/ensemble', '/prev/v1/forecast']
    assert meteo.requests[0][1]['latitude'] == '47.0'


def test_poll_errors_wait_and_recover(fmod, tmp_path, meteo):
    svc = places(fmod, tmp_path).create(HOME)
    meteo.fail.append((429, {'error': True, 'reason': 'slow down'}, {'Retry-After': '90'}))
    assert svc.poll_once() == 90
    st = svc.status()
    assert st['state'] == 'error' and st['error']['code'] == 'rate-limited'
    assert '39.7' not in json.dumps(st['error'])
    meteo.fail.append((500, b'', {}))
    assert svc.poll_once() == svc.RETRY_S
    svc.poll_once()
    st = svc.status()
    assert st['state'] == 'ok' and st['error'] is None


def test_no_outlook_until_it_knows_how_sure_it_is(fmod, tmp_path, meteo, monkeypatch):
    """The forecast lands before the ensemble and the check against the station:
    an answer in between would be sure of itself (and was kept for 5 minutes)."""
    svc = places(fmod, tmp_path).create(HOME)
    seen = []
    for name in ('ensemble', 'previous_runs'):
        real = getattr(fmod.om, name)
        monkeypatch.setattr(fmod.om, name, lambda *a, _real=real, **k: (seen.append((svc.outlook('°F'), svc.version)), _real(*a, **k))[1])
    before = svc.version
    svc.poll_once()
    assert [o for o, _ in seen] == [None, None] and before < seen[0][1] < seen[1][1] < svc.version
    assert svc.outlook('°F')['members'] and svc.outlook('°F')['verification']
    # the ensemble refused: the forecast alone, without runs
    other = places(fmod, tmp_path).list()[0]
    monkeypatch.setattr(fmod.om, 'ensemble', lambda *a, **k: (_ for _ in ()).throw(fmod.om.OpenMeteoError('server-error', 'no', retriable=True)))
    other.poll_once()
    assert other.outlook('°F')['center'] and other.outlook('°F')['members'] == []


def test_outlook_carries_nbm_on_and_widens_the_runs(fmod, tmp_path, meteo):
    svc = places(fmod, tmp_path).create(HOME)
    svc.poll_once()
    o = svc.outlook('°F')
    assert o['models'][:2] == ['ncep_nbm_conus', 'ensemble'] and o['series'] == 'out'
    assert o['times'][-1] >= NOW + 14 * DAY
    # NBM as it comes, then the ensemble's mean shifted to meet it: the truth all the way
    for t, c in zip(o['times'], o['center']):
        assert c == pytest.approx(truth_c(t) * 1.8 + 32, abs=1e-6)
    # each run's difference from the mean, widened to the measured miss for its day ahead
    spread = math.sqrt(sum(d * d for d in FakeOpenMeteo.SPREAD) / len(FakeOpenMeteo.SPREAD))
    for t_i, t in enumerate(o['times']):
        day = max(0, int((t - NOW) // DAY))
        want = FakeOpenMeteo.LEAD_OFF * min(day, 7)
        factor = min(svc.MAX_WIDEN, max(1.0, want / spread))
        for m, d in zip(o['members'], FakeOpenMeteo.SPREAD):
            if m[t_i] is not None:              # past the ensemble's 15 days
                assert m[t_i] - o['center'][t_i] == pytest.approx(d * factor * 1.8, abs=1e-6)
    assert sum(v is not None for v in o['members'][0]) >= 14 * 24
    assert o['sigma'][4] == pytest.approx(2.0 * 1.8, abs=0.02)
    c = svc.outlook('°C')
    assert c['center'][0] == pytest.approx(truth_c(c['times'][0]))


def test_without_a_station_its_own_past_is_the_outside(fmod, tmp_path, meteo):
    svc = places(fmod, tmp_path, data={}).create(CABIN)
    svc.poll_once()
    path, q, _ = next(r for r in meteo.requests if r[0] == '/prev/v1/forecast')
    assert q['models'] == 'ncep_nbm_conus' and q['latitude'] == '44.1'
    o = svc.outlook('°F')
    # hour by hour from before anything learned from needs, to the end of this one
    times = [t for t, _ in o['past']]
    assert times[0] <= NOW - (fmod.HISTORY_DAYS - 1) * DAY and NOW < times[-1] <= NOW + HOUR
    assert all(b - a == HOUR for a, b in zip(times, times[1:]))
    assert all(v == pytest.approx(truth_c(t) * 1.8 + 32) for t, v in o['past'])
    # how far off: against what it said on the day
    leads = {l['day']: l['rmse'] for l in o['verification']['leads']}
    assert leads[0] == 0 and leads[4] == pytest.approx(2.0 * 1.8, abs=0.02)
    st = svc.status()
    assert st['units'] == '°F' and st['verification']['series'] is None and st['verification']['leads'][1]['rmse'] == 0.9
    assert svc.outlook('°C')['past'][0][1] == pytest.approx(truth_c(times[0]))


def test_the_past_covers_what_an_analysis_reads(fmod, wx):
    assert fmod.HISTORY_DAYS >= wx.WARMUP_DAYS + wx.LEARN_DAYS[1] + 1


def test_a_station_added_or_dropped_is_checked_first(fmod, tmp_path, meteo):
    all_ = places(fmod, tmp_path)
    svc = all_.create(CABIN)
    svc.poll_once()
    assert svc.outlook('°F')['past']
    all_.update(svc.id, {'series': 'out'})
    assert svc.outlook('°F') is None                     # not yet: how far off it is there isn't known
    meteo.requests.clear()
    svc.poll_once()
    assert [p for p, _, _ in meteo.requests] == ['/prev/v1/forecast']
    o = svc.outlook('°F')
    assert o['past'] is None and o['series'] == 'out' and svc.status()['verification']['series'] == 'out'


def test_where_nbm_doesnt_reach_ecmwf_leads(fmod, tmp_path, meteo):
    svc = places(fmod, tmp_path, data={}).create({'name': 'London', 'latitude': 51.5, 'longitude': 0.1})
    svc.poll_once()
    assert svc.status()['state'] == 'ok' and svc.status()['forecast']['models'][0] == 'ecmwf_ifs025'
    assert [q['models'] for p, q, _ in meteo.requests if p == '/prev/v1/forecast'] == ['ecmwf_ifs025']
    o = svc.outlook('°C')
    assert o['models'][0] == 'ecmwf_ifs025' and o['past']
    for t, c in zip(o['times'], o['center']):            # as it comes, 3 °C warm: what a space there is fitted to is too
        assert c == pytest.approx(truth_c(t) + 3)


def test_outlook_without_nbm_uses_what_there_is(fmod, tmp_path):
    svc = places(fmod, tmp_path).create(HOME)
    times = [NOW_H * HOUR + i * HOUR for i in range(48)]
    svc._forecast = {'fetched_at': NOW, 'times': times, 'models': {'gfs_seamless': [10.0] * 48}}
    svc._state['last_ok'] = NOW
    svc._verify = {'computed_at': NOW, 'days': 60, 'series': 'out', 'model': 'gfs_seamless', 'leads': []}
    o = svc.outlook('°C')
    assert o['models'] == ['gfs_seamless'] and o['center'] == [10.0] * 48 and o['members'] == []


# ------------------------------------------------------------------ thermal
def wiggly(n, seed=3):
    """An outside that moves the way weather does: days, fronts, a drift."""
    rng = random.Random(seed)
    out, walk = [], 0.0
    for i in range(n):
        walk += rng.gauss(0, 0.6)
        walk *= 0.995
        out.append(30 + 10 * math.sin(2 * math.pi * i / 24) + 6 * math.sin(2 * math.pi * i / 130) + walk)
    return out


def test_response_is_newtons_law(th):
    x = [0.0] + [1.0] * 48
    y = th.response(x, 10.0)
    for k in (1, 5, 10, 30):
        assert y[k] == pytest.approx(1 - math.exp(-k / 10.0))
    assert th.response([5.0, 5.0], 3.0) == [5.0, 5.0]             # starts settled


def test_fit_recovers_known_parts(th):
    x = wiggly(24 * 60)
    rng = random.Random(1)
    true = [0.5 * a + 0.3 * b + 5 for a, b in zip(th.response(x, 8.0), th.response(x, 336.0))]
    y = [v + rng.gauss(0, 0.05) for v in true]
    m = th.fit(x, y)
    assert m.taus[0] == pytest.approx(8.0, rel=0.15) and m.taus[1] == 336.0
    assert m.gain == pytest.approx(0.8, abs=0.05) and m.rmse < 0.08
    assert th.PHI_RANGE[0] <= m.phi <= th.PHI_RANGE[1]
    assert m.miss_sigma(0) == 0 and m.miss_sigma(1) < m.miss_sigma(48) <= m.rmse
    pred, states = m.run(x)
    assert max(abs(a - b) for a, b in zip(pred[24 * 30:], true[24 * 30:])) < 0.15
    # carried on from its states = run over the whole
    tail, _ = m.run(x[-10:], m.run(x[:-10])[1])
    assert tail == pytest.approx(pred[-10:])


def test_fit_drops_disturbances(th):
    x = wiggly(24 * 30)
    y = [0.7 * v + 3 for v in th.response(x, 12.0)]
    for i in range(300, 306):                       # a door left open for six hours
        y[i] += 12
    y[100] = None
    m = th.fit(x, y)
    assert m.dropped >= 6 and m.taus[0] == pytest.approx(12.0, rel=0.1) and m.gain == pytest.approx(0.7, abs=0.03)


def test_gain_cap_and_too_little(th):
    x = wiggly(24 * 20)
    y = [1.8 * v - 20 for v in th.response(x, 5.0)]
    assert th.fit(x, y).gain == pytest.approx(1.8, abs=0.05)
    capped = th.fit(x, y, max_gain=1.2)
    assert capped is None or capped.gain <= 1.2 + 1e-9
    assert th.fit(x, [None] * (len(x) - 10) + y[-10:]) is None


def test_hourly_and_filled(th):
    assert th.hourly([(10 * HOUR + 1800, 1.0), (12 * HOUR + 5, 3.0), (99 * HOUR, 9.0)], 10, 4) == [1.0, None, 3.0, None]
    assert th.filled([None, 1.0, None, 3.0, None]) == [1.0, 1.0, 2.0, 3.0, 3.0]
    assert th.filled([None, None]) is None


def test_steady_fit_finds_an_old_change(th, wx):
    x = wiggly(24 * 60)
    change = 24 * 40
    y = [0.6 * v + (35 if i >= change else 15) for i, v in enumerate(th.response(x, 10.0))]
    m, cut = wx.steady_fit(x, y, 0, 'F')
    assert change <= cut <= change + 24
    assert m.gain == pytest.approx(0.6, abs=0.05) and m.rmse < 0.1


def test_steady_fit_follows_a_change_within_two_weeks(th, wx):
    x = wiggly(24 * 60)
    change = 24 * 52 + 12                           # the heater went off seven and a half days ago
    y = [0.6 * v + (35 if i >= change else 50) for i, v in enumerate(th.response(x, 10.0))]
    m, cut = wx.steady_fit(x, y, 0, 'F')
    assert cut >= 24 * 53
    pred, _ = m.run(x)
    last = [abs(pred[i] - y[i]) for i in range(len(y) - 48, len(y))]
    assert max(last) < 1.0


# ------------------------------------------------------------------ the analysis
def g_out(tau_h, snap=None):
    """The made-up outside, °F, at an instant (in epoch hours)."""
    k = tau_h - NOW_H
    v = 25 + 12 * math.sin(2 * math.pi * k / 24) + 8 * math.sin(2 * math.pi * k / 144)
    return v - (snap(k) if snap else 0)


class World:
    """An outside, and spaces that follow it by Newton's law, by hour (hour
    means), from `days` back to two weeks ahead; readings every hour up to now."""

    def __init__(self, days=100, snap=None, seed=2):
        self.h0 = NOW_H - days * 24
        self.hours = list(range(self.h0, NOW_H + 15 * 24))
        self.snap = snap
        self.x = [(g_out(h, snap) + g_out(h + 1, snap)) / 2 for h in self.hours]
        self.rng = random.Random(seed)
        self.data = {'out': self.readings(self.x, 0.0)}
        self.metas = [dict(STATION)]

    def readings(self, values, noise):
        return [(h * HOUR + 1800, v + self.rng.gauss(0, noise)) for h, v in zip(self.hours, values)
                if h * HOUR + 1800 <= NOW]

    def space(self, sid, gain, tau, const, follows=None, change=None):
        from timeseries.thermal import response
        src = follows.truth if follows else self.x
        y = [gain * v + const for v in response(src, tau)]
        if change:
            at, before = change
            y = [v + (before - const if h < at else 0) for h, v in zip(self.hours, y)]
        sp = type('Space', (), {})()
        sp.truth = y
        self.data[sid] = self.readings(y, 0.08)
        self.metas.append({'id': sid, 'name': sid.title(), 'units': '°F'})
        return sp

    def outlook(self, spread=(-2.0, 0.0, 2.0)):
        times = [h * HOUR for h in range(NOW_H, NOW_H + 15 * 24)]
        center = [g_out(t / HOUR, self.snap) for t in times]
        return {'issued': NOW - 600, 'times': times, 'center': center,
                'members': [[c + d for c in center] for d in spread], 'sigma': {},
                'models': ['ncep_nbm_conus', 'ensemble'], 'series': 'out', 'verification': None}

    def truth_at(self, space, t):
        return space.truth[int(t // HOUR) - self.h0]

    def trip(self, space, sid, leave, back, at, tau):
        """The space goes away `leave` hours before now (no readings) and comes
        back `back` hours before now reading `at`, then settles back by its own
        time constant: the truth from then on, and the readings, follow."""
        b = NOW_H - back - self.h0
        off = at - space.truth[b]
        space.truth = [v + (off * math.exp(-(i - b) / tau) if i >= b else 0.0) for i, v in enumerate(space.truth)]
        gone = (NOW_H - leave) * HOUR, (NOW_H - back) * HOUR
        self.data[sid] = [(t, v) for t, v in self.readings(space.truth, 0.08) if not gone[0] <= t < gone[1]]


class FakePlaces:
    """[(settings, outlook)] in place of forecast.Places. One place, Home, by default."""

    def __init__(self, outlook=None, latitude=LAT, series='out', more=()):
        self._all = [(dict(id='first', name='Home', latitude=latitude, longitude=None if latitude is None else LON,
                           series=series, enabled=True, place='typed'), outlook), *more]

    def configs(self):
        return [c for c, _ in self._all]

    def config_error(self):
        return None

    def version(self):
        return 1

    def get(self, pid):
        out = next(o for c, o in self._all if c['id'] == pid)
        return type('P', (), {'outlook': staticmethod(lambda units, now=None: out)})


def elsewhere(name, outlook, series=None, enabled=True):
    return dict(id=name.lower(), name=name, latitude=44.1, longitude=-121.3, series=series, enabled=enabled, place='typed'), outlook


FREEZE = [{'op': 'below', 'value': 32.0, 'name': 'Closet freezing'}]


def ask(an, fmod, world, sid, params=None, outlook=True, svc=None, alerts=(), others=()):
    fmod.set_places(svc or FakePlaces(world.outlook() if outlook else None))
    meta = next(m for m in world.metas if m['id'] == sid)
    ctx = an.Context(Series(world.data), sid, meta, now=NOW, all_series=lambda: world.metas, alerts=list(alerts), others=list(others))
    return an.analyze(ctx, 'weather', params)


def near(res, t):
    """(time, value) of the chart's forecast point nearest t (it's every 2 hours)."""
    p = min(res['chart']['forecast'][1:], key=lambda p: abs(p[0] - t))
    assert abs(p[0] - t) <= HOUR
    return p[0], p[1]


def forecast_at(res, t):
    return near(res, t)[1]


def test_predicts_a_space_that_follows_the_outside(an, fmod):
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    r = ask(an, fmod, w, 'closet', {'window': '30'}, alerts=FREEZE)
    assert r['state'] == 'ok'
    for ahead in (24, 72, 120):
        t = (NOW_H + ahead) * HOUR + 1800
        t, v = near(r, t)
        assert v == pytest.approx(w.truth_at(closet, t), abs=0.4), ahead
    m = r['data']['model']
    assert m['gain'] == pytest.approx(0.6, abs=0.08) and m['rmse'] < 0.2
    assert words(r['headline']).startswith('Lowest ') and r['tone'] == 'ok'
    assert any('time' in p for p in r['headline'] if isinstance(p, dict))
    assert r['chart']['levels'] == [{'value': 32.0, 'label': 'Alert below'}]
    assert [s['label'] for s in r['stats']] == ['Now', 'Lowest, next 7 days', 'Chance below 32 °F', 'Model fit']
    assert not any('alert' in words(n) for n in r['notes'])             # the chart's line says it
    first = r['chart']['forecast'][0]
    assert first[0] == round(NOW) and first[1] == pytest.approx(w.data['closet'][-1][1], abs=0.01)
    lows = {int(p[0] // HOUR): p for p in r['chart']['band'][1:]}
    for h_, (t, lo, hi) in lows.items():
        assert lo <= forecast_at(r, t) <= hi
    assert r['chart']['marks'][0]['label'] == 'Lowest'


def test_a_cold_snap_crosses_freezing(an, fmod):
    snap = lambda k: 0 if k < 24 else 35 * min(1.0, (k - 24) / 24)      # noqa: E731
    w = World(snap=snap)
    closet = w.space('closet', 0.6, 12.0, 30.0)
    r = ask(an, fmod, w, 'closet', alerts=FREEZE)
    truly = next(h for h in range(NOW_H, NOW_H + 15 * 24) if closet.truth[h - w.h0] < 32)
    crossing = r['data']['alerts'][0]['crossing']
    assert abs(crossing - (truly * HOUR + 1800)) <= 4 * HOUR
    assert words(r['headline']) == 'Below 32 °F from #' and r['tone'] == 'bad'
    assert r['data']['alerts'][0]['chance'] > 0.95
    assert r['chart']['marks'] == [{'t': crossing, 'label': 'Below 32 °F', 'value': 32.0, 'alert': True, 'tone': 'bad'}]
    # without the alert it's the same forecast, and nothing about 32
    plain = ask(an, fmod, w, 'closet')
    assert plain['chart']['forecast'] == r['chart']['forecast'] and '32' not in words(plain['headline'])
    assert plain['chart']['levels'] == [] and not any(m.get('alert') for m in plain['chart']['marks'])


def test_without_the_runs_it_claims_no_chance(an, fmod):
    w = World()
    w.space('closet', 0.6, 12.0, 30.0)
    r = ask(an, fmod, w, 'closet', alerts=FREEZE, svc=FakePlaces(dict(w.outlook(), members=[])))
    assert words(r['headline']).startswith('Lowest ') and 'chance' not in words(r['headline']) and r['tone'] == 'info'
    assert [s['label'] for s in r['stats']] == ['Now', 'Lowest, next 7 days', 'Highest, next 7 days', 'Model fit']
    assert r['chart']['band'] == [] and r['data']['alerts'][0]['chance'] is None
    assert any('couldn’t be fetched' in words(n) for n in r['notes'])


def test_already_below(an, fmod):
    w = World()
    w.space('closet', 0.6, 12.0, 2.0)
    r = ask(an, fmod, w, 'closet', {'window': '14'}, alerts=FREEZE)
    assert words(r['headline']).startswith('Below 32 °F now') and r['tone'] == 'bad'
    assert r['chart']['marks'][0]['label'] == 'Lowest' and not r['chart']['marks'][0].get('alert')


def test_no_alert_just_a_forecast(an, fmod):
    w = World()
    w.space('closet', 0.6, 12.0, 30.0)
    r = ask(an, fmod, w, 'closet', {'window': '14', 'below': 50})       # an old setting: ignored
    assert [f['name'] for f in r['fields']] == ['place', 'window'] and 'below' not in r['params']
    assert r['chart']['levels'] == [] and r['tone'] == 'info'
    assert words(r['headline']).startswith('Lowest ') and 'chance' not in words(r['headline'])
    assert [s['label'] for s in r['stats']] == ['Now', 'Lowest, next 7 days', 'Highest, next 7 days', 'Model fit']
    assert words(r['notes'][-1]).startswith('No alert on this series')


def test_its_alerts_whichever_way(an, fmod):
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    high = max(closet.truth[NOW_H - w.h0:NOW_H - w.h0 + 7 * 24])
    hot = {'op': 'above', 'value': round(high - 3), 'name': 'Too warm'}
    far = {'op': 'below', 'value': 0.0, 'name': 'Deep freeze'}
    r = ask(an, fmod, w, 'closet', alerts=[far, hot])
    # the one it reaches leads; the other is still a line
    assert words(r['headline']).startswith(f'Above {hot["value"]:g} °F from') and r['tone'] in ('bad', 'warn')
    assert {l['label'] for l in r['chart']['levels']} == {'Alert above', 'Alert below'}
    assert [m['label'] for m in r['chart']['marks']] == [f'Above {hot["value"]:g} °F']
    assert [s['label'] for s in r['stats']][1:3] == ['Highest, next 7 days', f'Chance above {hot["value"]:g} °F']
    r = ask(an, fmod, w, 'closet', alerts=[far])
    assert words(r['headline']).startswith('Lowest ') and r['tone'] == 'ok'
    assert next(s for s in r['stats'] if s['label'] == 'Chance below 0 °F')['value'] == ['Under 1%']


def test_the_outside_itself(an, fmod):
    w = World(days=10)
    r = ask(an, fmod, w, 'out')
    assert r['chart']['levels'] == [] and r['tone'] == 'info'
    assert words(r['headline']).startswith('Lowest ') and 'chance' not in words(r['headline'])
    assert [s['label'] for s in r['stats']] == ['Now', 'Lowest, next 7 days', 'Highest, next 7 days']
    assert r['fields'] == []
    t, v = near(r, (NOW_H + 30) * HOUR + 1800)
    h = int(t // HOUR)
    assert v == pytest.approx((g_out(h) + g_out(h + 1)) / 2, abs=0.01)
    r = ask(an, fmod, w, 'out', alerts=[{'op': 'below', 'value': 20.0, 'name': 'Hard frost'}])
    assert r['chart']['levels'] == [{'value': 20.0, 'label': 'Alert below'}]


def test_a_space_inside_another_from_the_outside(an, fmod):
    """A closet in a shop: learned from the outside directly, the shop's layer
    taken up by its time constants (going through the shop was no better)."""
    w = World(days=160)
    shop = w.space('shop', 0.8, 6.0, 10.0)
    closet = w.space('closet', 0.7, 20.0, 8.0, follows=shop)
    r = ask(an, fmod, w, 'closet', {'via': 'shop'})                  # a setting it no longer has: ignored
    assert 'via' not in r['params'] and [f['name'] for f in r['fields']] == ['place', 'window']
    for ahead in (24, 72, 120):
        t = (NOW_H + ahead) * HOUR + 1800
        t, v = near(r, t)
        assert v == pytest.approx(w.truth_at(closet, t), abs=0.5), ahead
    assert words(r['notes'][1]).startswith('Learned from its readings: it follows a change outside')


def test_relearns_after_the_heater_changes(an, fmod):
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0, change=(NOW_H - 20 * 24, 55.0))
    r = ask(an, fmod, w, 'closet')
    assert abs(r['data']['since'] - (NOW_H - 20 * 24) * HOUR) <= 1.5 * DAY
    assert any(words(n).startswith('Learned from #') for n in r['notes'])
    t, v = near(r, (NOW_H + 72) * HOUR + 1800)
    assert v == pytest.approx(w.truth_at(closet, t), abs=0.5)


def test_learns_from_exactly_the_days_asked(an, fmod):
    """A number is that many days, with a note when they span a change; blank
    is as far back as it has behaved the same. The chart shows all of it."""
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0, change=(NOW_H - 9 * 24, 45.0))
    truth = lambda r: near(r, (NOW_H + 72) * HOUR + 1800)               # noqa: E731
    shown = lambda r: (NOW - r['chart']['history'][0][0]) / DAY         # noqa: E731
    auto = ask(an, fmod, w, 'closet')
    assert int(auto['placeholders']['window']) in (7, 8, 9)
    r = ask(an, fmod, w, 'closet', {'window': 8})
    assert r['data']['since'] == (NOW_H - 8 * 24) * HOUR and 'placeholders' not in r
    t, v = truth(r)
    assert v == pytest.approx(w.truth_at(closet, t), abs=0.6)
    assert shown(r) == pytest.approx(8, abs=0.2)
    r = ask(an, fmod, w, 'closet', {'window': 25})                      # spans the change: done, and said
    assert r['data']['since'] == (NOW_H - 25 * 24) * HOUR
    said = next(words(n) for n in r['notes'] if words(n).startswith('It behaved differently before #'))
    assert re.search(r'the last [6789] days leaves that out', said), said
    assert shown(r) == pytest.approx(25, abs=0.3) and len(r['chart']['history']) <= 361
    assert len(r['chart']['fit']) > 250 and r['data']['model']['rmse'] > auto['data']['model']['rmse']
    r = ask(an, fmod, w, 'closet', {'window': 3})
    assert any('less than a week' in words(n) for n in r['notes'])
    assert shown(r) == pytest.approx(3, abs=0.2)
    for bad in (2, 91, 'x'):
        with pytest.raises(an.AnalysisError) as e:
            ask(an, fmod, w, 'closet', {'window': bad})
        assert e.value.field == 'window'


def test_away_there_is_no_forecast(an, fmod):
    """A camper on the road: no readings for more than AWAY_H, so nothing to
    start from, and it may not be where the forecast is for."""
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    w.trip(closet, 'closet', leave=50, back=-1, at=40.0, tau=12.0)       # left two days ago, not back
    r = ask(an, fmod, w, 'closet')
    assert r['state'] == 'waiting' and r['tone'] == 'idle' and not r['chart']
    assert words(r['headline']) == 'No readings since #'
    since = r['headline'][1]['time']
    assert NOW - 51 * HOUR < since < NOW - 49 * HOUR
    assert 'the forecast is for Home' in words(r['notes'][0])
    # a few hours' silence (a radio hiccup) still forecasts
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    w.data['closet'] = [(t, v) for t, v in w.data['closet'] if t < NOW - 4 * HOUR]
    assert ask(an, fmod, w, 'closet')['state'] == 'ok'


def test_back_from_a_trip_settles_at_its_own_pace(an, fmod):
    """Back 3 hours ago after ten days on the road, 25 °F warmer than the shop
    would have it: the forecast starts there and settles back as the space
    does (hours), not as an everyday miss fades (days), and two weeks counts
    the hours it read."""
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    w.trip(closet, 'closet', leave=10 * 24 + 3, back=3, at=closet.truth[NOW_H - 3 - w.h0] + 25, tau=12.0)
    r = ask(an, fmod, w, 'closet')
    assert r['state'] == 'ok'
    first = r['chart']['forecast'][0]
    assert first[1] == pytest.approx(w.data['closet'][-1][1], abs=0.01)
    for ahead in (12, 24, 48, 96):
        t, v = near(r, (NOW_H + ahead) * HOUR + 1800)
        assert v == pytest.approx(w.truth_at(closet, t), abs=1.0), ahead
    m = r['data']['model']
    assert m['gain'] == pytest.approx(0.6, abs=0.08) and m['rmse'] < 0.3
    assert any(words(n).startswith('Reading again since # after # without') for n in r['notes'])


def test_settling_after_a_trip_isnt_learned_from(an, fmod):
    """Back four days ago, warm: the hours it spent settling are off the model
    by far more than its everyday miss, so the outlier rule leaves them out and
    the fit is the space's own."""
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    w.trip(closet, 'closet', leave=9 * 24, back=4 * 24, at=closet.truth[NOW_H - 96 - w.h0] + 25, tau=12.0)
    r = ask(an, fmod, w, 'closet')
    m = r['data']['model']
    # the tail of a 25 °F return stays under the outlier line a while: a looser fit, the same space
    assert r['state'] == 'ok' and m['gain'] == pytest.approx(0.6, abs=0.08) and m['rmse'] < 0.5 and m['dropped'] >= 12
    assert any(words(n).startswith(f'Left out {m["dropped"]} hours') for n in r['notes'])
    # each of them is on the chart, at its reading, and all from after it was back
    left = r['chart']['left_out']
    actual = {int(t // HOUR): v for t, v in w.data['closet']}
    points = [(t, v) for t, v in left if v is not None]
    stretches = 1 + sum(v is None for _, v in left)
    assert m['dropped'] < len(points) <= m['dropped'] + 2 * stretches       # joined to the readings beside them
    assert all(t >= NOW - 97 * HOUR for t, _ in left) and left[-1][1] is not None
    assert all(v == pytest.approx(actual[int(t // HOUR)], abs=0.5) for t, v in points)
    solid = {t for t, v in r['chart']['history'] if v is not None}
    assert len({t for t, _ in points} - solid) == m['dropped']              # solid or dotted, never both
    # and no line is drawn across the days it was away
    for line in (r['chart']['history'], left):
        for (a, u), (b, v) in zip(line, line[1:]):
            assert u is None or v is None or not (a < NOW - 100 * HOUR < b)
    assert not any(words(n).startswith('Reading again') for n in r['notes'])      # four days ago isn't just back
    for ahead in (24, 72):
        t, v = near(r, (NOW_H + ahead) * HOUR + 1800)
        assert v == pytest.approx(w.truth_at(closet, t), abs=0.5), ahead


@pytest.mark.parametrize('days', [30, 90])
def test_every_reading_is_drawn(an, fmod, days):
    """Thinned out or not, each reading is on the solid or the dotted line, up to
    the last one before a silence; only the silence itself is a gap."""
    w = World(days=160)
    closet = w.space('closet', 0.6, 12.0, 30.0)
    w.trip(closet, 'closet', leave=261, back=220, at=closet.truth[NOW_H - 220 - w.h0] + 20, tau=12.0)
    r = ask(an, fmod, w, 'closet', {'window': days})
    drawn = set()
    for line in (r['chart']['history'], r['chart']['left_out']):
        for (a, u), (b, v) in zip(line, line[1:]):
            if u is not None and v is not None:
                drawn |= set(range(int(a // HOUR), int(b // HOUR) + 1))
    read = {int(t // HOUR) for t, _ in w.data['closet'] if t >= r['data']['since']}
    assert r['chart']['left_out'] and read <= drawn
    assert not any(NOW_H - 260 <= h < NOW_H - 221 for h in drawn)


def test_two_lines(wx):
    S = [1.0]
    draw = lambda seen, left=(), thin=1, first=0: wx.two_lines(seen, first, left, thin)          # noqa: E731
    assert draw(S * 4) == ([0, 1, 2, 3], [])
    assert draw(S * 8, thin=3) == ([0, 3, 6, 7], [])                     # the latest always
    assert draw(S * 5, left=[2]) == ([0, 1, -2, 3, 4], [1, 2, 3])        # dotted, joined on both sides
    assert draw(S * 5, left=[0, 1]) == ([2, 3, 4], [0, 1, 2])
    assert draw(S * 5, left=[4]) == ([0, 1, 2, 3], [3, 4])
    assert draw(S * 3 + [None] * 7 + S * 3) == ([0, 1, 2, -3, 10, 11, 12], [])                   # a silence
    assert draw(S * 3 + [None] * 5 + S * 2) == ([0, 1, 2, 8, 9], [])                             # a short one
    assert draw(S * 3 + [None] * 7 + S * 3, left=[10, 11]) == ([0, 1, 2, -3, 12], [10, 11, 12])  # back, settling
    assert draw(S * 10, left=[2, 6], thin=4) == ([0, 1, -2, 3, 5, -6, 7, 9], [1, 2, 3, -4, 5, 6, 7])
    assert draw([None] * 4) == ([], []) and draw(S * 4, first=2) == ([2, 3], [])


def test_readings_with_no_outside_to_compare_are_shown(an, fmod):
    w = World()
    w.space('closet', 0.6, 12.0, 30.0)
    a, b = (NOW_H - 120) * HOUR, (NOW_H - 100) * HOUR
    w.data['out'] = [(t, v) for t, v in w.data['out'] if not a <= t < b]      # the station was down 20 hours
    r = ask(an, fmod, w, 'closet')
    assert any('none from outside' in words(n) for n in r['notes'])
    left = {int(t // HOUR) - NOW_H for t, v in r['chart']['left_out'] if v is not None}
    assert set(range(-120, -100)) <= left


def test_returns_and_back(wx):
    y = [None] * 30 + [1.0] * 10 + [None] * 8 + [2.0] * 40 + [None] * 3 + [3.0] * 5
    assert wx.returns_in(y) == [(48, 9)]                 # not the start, not the 3-hour gap
    assert wx._back([1.0, None, 1.0, None, 1.0], 2) == 2 and wx._back([None, 1.0], 5) == 0


def test_waits_and_refusals(an, fmod):
    w = World(days=10)
    w.space('closet', 0.6, 12.0, 30.0)
    with pytest.raises(an.AnalysisError, match='Add a place'):
        ask(an, fmod, w, 'closet', svc=FakePlaces(latitude=None))
    with pytest.raises(an.AnalysisError, match='outdoor temperature at Home is gone'):
        ask(an, fmod, w, 'closet', svc=FakePlaces(series='nope'))
    r = ask(an, fmod, w, 'closet', outlook=False)
    assert r['state'] == 'waiting' and words(r['headline']) == 'Waiting for the first weather forecast'
    w.data['closet'] = w.data['closet'][-72:]                     # three days of readings
    r = ask(an, fmod, w, 'closet')
    assert r['state'] == 'waiting' and r['summary'] == ['Learning']
    w.metas.append({'id': 'volts', 'name': 'Volts', 'units': 'V'})
    with pytest.raises(an.AnalysisError, match='needs a temperature'):
        ask(an, fmod, w, 'volts')


# ------------------------------------------------------------------ at which place
def past_of(world, off=0.0):
    """The world's outside as a model's own past, hour by hour to the end of this one."""
    return [(h * HOUR, g_out(h, world.snap) + off) for h in range(world.h0, NOW_H + 2)]


def test_a_place_without_a_station(an, fmod):
    """No thermometer outdoors: learned from the weather model's own past there,
    which runs 5 °F warm, as its forecast does, so it doesn't matter."""
    w = World(days=160)
    closet = w.space('closet', 0.6, 12.0, 30.0)
    del w.data['out']
    o = dict(w.outlook(), series=None, past=past_of(w, 5.0))
    o['center'] = [c + 5 for c in o['center']]
    o['members'] = [[v + 5 for v in m] for m in o['members']]
    o['verification'] = {'days': 60, 'leads': [{'day': d, 'n': 1, 'bias': 0, 'rmse': 0.5 * d} for d in range(8)]}
    r = ask(an, fmod, w, 'closet', svc=FakePlaces(o, series=None))
    assert r['state'] == 'ok' and r['data']['outside_series'] is None and r['data']['place'] == 'first'
    for ahead in (24, 72, 120):
        t, v = near(r, (NOW_H + ahead) * HOUR + 1800)
        assert v == pytest.approx(w.truth_at(closet, t), abs=0.4), ahead
    note = words(r['notes'][0])
    assert 'for Home' in note and 'no thermometer outdoors there' in note
    assert 'off by ±0.5 °F a day ahead and ±3.5 °F a week ahead, against what it said on the day itself (the last 60 days)' in note
    # a hole in that past isn't bridged as if it were an hour
    o['past'] = [p for p in o['past'] if not NOW - 200 * HOUR < p[0] < NOW - 180 * HOUR]
    r = ask(an, fmod, w, 'closet', svc=FakePlaces(o, series=None))
    assert any('none from outside' in words(n) for n in r['notes'])
    r = ask(an, fmod, w, 'closet', svc=FakePlaces(dict(o, past=[]), series=None))
    assert r['state'] == 'waiting' and words(r['headline']) == 'No past temperatures for Home yet'


def test_the_place_is_the_one_picked(an, fmod):
    """Two places with different weather: the space is fitted to, and forecast
    from, the one it's at, and the answer says which."""
    w = World()
    closet = w.space('closet', 0.6, 12.0, 30.0)
    wrong = dict(w.outlook(), past=[(h * HOUR, 60.0 + 10 * math.sin(h / 5)) for h in range(w.h0, NOW_H + 2)], series=None)
    svc = FakePlaces(w.outlook(), more=[elsewhere('Cabin', wrong)])
    r = ask(an, fmod, w, 'closet', {'place': 'first'}, svc=svc)
    assert r['data']['place'] == 'first' and words(r['summary']).endswith(' · Home') and 'for Home' in words(r['notes'][0])
    t, v = near(r, (NOW_H + 72) * HOUR + 1800)
    assert v == pytest.approx(w.truth_at(closet, t), abs=0.4)
    place = r['fields'][0]
    assert [(o['value'], o['label']) for o in place['options']] == [('first', 'Home'), ('cabin', 'Cabin')] and place['keep']
    try:
        other = ask(an, fmod, w, 'closet', {'place': 'cabin'}, svc=svc)
    except an.AnalysisError:
        other = {}
    assert other.get('state') != 'ok' or other['data']['model']['rmse'] > 5 * r['data']['model']['rmse']
    # just one place: nothing to tell apart
    assert 'Home' not in words(ask(an, fmod, w, 'closet')['summary'])


def test_a_place_that_was_removed_is_refused(an, fmod):
    w = World()
    w.space('closet', 0.6, 12.0, 30.0)
    with pytest.raises(an.AnalysisError, match='has been removed') as e:
        ask(an, fmod, w, 'closet', {'place': 'gone'})
    # with what else there is, to pick from
    assert e.value.field == 'place' and [f['name'] for f in e.value.fields] == ['place', 'window']
    svc = FakePlaces(w.outlook(), more=[elsewhere('Cabin', None, enabled=False)])
    r = ask(an, fmod, w, 'closet', {'place': 'cabin'}, svc=svc)
    assert r['state'] == 'waiting' and words(r['headline']) == 'The forecast for Cabin is paused'


def test_the_outside_of_a_place_is_at_that_place(an, fmod):
    w = World(days=10)
    w.data['cabin_out'], cold = [(t, v - 20) for t, v in w.data['out']], w.outlook()
    w.metas.append({'id': 'cabin_out', 'name': 'Cabin Outdoor', 'units': '°F'})
    cold['center'] = [c - 20 for c in cold['center']]
    svc = FakePlaces(w.outlook(), more=[elsewhere('Cabin', cold, series='cabin_out')])
    r = ask(an, fmod, w, 'cabin_out', {'place': 'first'}, svc=svc)
    assert r['data']['place'] == 'cabin' and r['fields'] == [] and words(r['summary']).endswith(' · Cabin')
    h = int(near(r, (NOW_H + 30) * HOUR + 1800)[0] // HOUR)
    assert forecast_at(r, h * HOUR + 1800) == pytest.approx((g_out(h) + g_out(h + 1)) / 2 - 20, abs=0.01)


def test_the_place_suggested(an, fmod):
    """Where another sensor of the same site was said to be; a site is a radio
    gateway, or one weather station (a service's stations can be anywhere)."""
    w = World()
    for sid, gateway, node_id in (('closet', 'pi', 'r1'), ('shop', 'pi', 'r2'), ('lake', 'lake-pi', 'r1'),
                                  ('cabin_out', 'ambient-weather', 'MAC2'), ('cabin_in', 'ambient-weather', 'MAC2'), ('home_in', 'ambient-weather', 'MAC1')):
        w.data[sid] = w.data['out']
        w.metas.append({'id': sid, 'name': sid, 'units': '°F', 'gateway': gateway, 'node_id': node_id})
    w.metas[0].update(gateway='ambient-weather', node_id='MAC1')                       # 'out', Home's
    svc = FakePlaces(w.outlook(), more=[elsewhere('Cabin', w.outlook(), series='cabin_out'), elsewhere('Lake', dict(w.outlook(), past=past_of(w)))])

    def suggested(sid, *others):
        r = ask(an, fmod, w, sid, svc=svc, others=[{'series_id': s, 'params': p} for s, p in others])
        assert r['params']['place'] == r['fields'][0]['default'] == r['data']['place']
        return r['params']['place']
    assert suggested('closet') == 'first'                                             # nothing to go on: the first
    assert suggested('closet', ('shop', {'place': 'cabin'})) == 'cabin'
    assert suggested('closet', ('shop', {'place': 'cabin'}), ('shop', {'place': 'lake'})) == 'lake'      # the last
    assert suggested('closet', ('lake', {'place': 'lake'}), ('shop', {}), ('shop', {'place': 'gone'})) == 'first'
    assert suggested('cabin_in') == 'cabin' and suggested('home_in') == 'first'       # its station's outdoors is there
    assert suggested('home_in', ('cabin_in', {'place': 'lake'})) == 'first'           # the same service, another station


def test_kept_settings(an):
    f = an.Field('at', 'At', default='a', options=[{'value': 'a', 'label': 'A'}], keep=True)
    assert an.clean_params([f], {}) == {'at': 'a'} and f.to_dict()['keep'] is True
    with pytest.raises(an.AnalysisError, match='that choice is gone') as e:
        an.clean_params([f], {'at': 'z'})
    assert e.value.field == 'at'
    loose = an.Field('at', 'At', default='a', options=[{'value': 'a', 'label': 'A'}])
    assert an.clean_params([loose], {'at': 'z'}) == {'at': 'a'} and 'keep' not in loose.to_dict()


def test_threshold_text(wx):
    assert wx._level(32.0, '°F') == '32 °F' and wx._level(4.5, '°C') == '4.5 °C' and wx._level(-0.04, '°C') == '0 °C'


# ------------------------------------------------------------------ routes
@pytest.fixture
def routes_env(fmod, timeseries_env, tmp_path):
    from timeseries import sources
    client, db = timeseries_env
    reg = sources.SourceRegistry(lambda: db, directory=str(tmp_path / 'sources')).load()
    sources.set_registry(reg)
    svc = places(fmod, tmp_path)
    fmod.set_places(svc)
    yield client, svc
    sources.set_registry(None)


def test_routes(routes_env, meteo):
    client, svc = routes_env
    st = client.get('/api/places').get_json()
    assert st['places'] == [] and st['candidates'][0]['id'] == 'out'
    assert client.get('/api/sources').get_json()['forecasts']['places'] == []
    r = client.post('/api/places', json=dict(HOME, latitude=95))
    assert r.status_code == 400 and 'between' in r.get_json()['error']
    r = client.post('/api/places', data='nope', content_type='application/json')
    assert r.status_code == 400
    r = client.post('/api/places', json=HOME)
    home = r.get_json()
    assert r.status_code == 201 and home['configured'] and home['series'] == 'out'
    cabin = client.post('/api/places', json=CABIN).get_json()
    assert [p['name'] for p in client.get('/api/sources').get_json()['forecasts']['places']] == ['Home', 'Cabin']
    url = f'/api/places/{cabin["id"]}'
    r = client.put(url, json={'enabled': False}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403 and svc.config(cabin['id'])['enabled']
    r = client.put(url, json={'name': 'Lake'})
    assert r.status_code == 200 and r.get_json()['name'] == 'Lake'
    assert client.put(url, json={'name': 'Home'}).status_code == 400
    assert client.delete(url).status_code == 200 and client.delete(url).status_code == 404
    assert client.put(url, json={'enabled': True}).status_code == 404
    r = client.get('/api/places/search?q=golden').get_json()
    assert r['results'][0] == {'name': 'Golden', 'region': 'Colorado', 'country': 'United States', 'latitude': 39.8, 'longitude': -105.2}
    assert client.get('/api/places/search?q=x').status_code == 400
    meteo.fail.append((503, b'', {}))
    r = client.get('/api/places/search?q=golden')
    assert r.status_code == 502 and 'Open-Meteo' in r.get_json()['error']


def test_routes_ask_about_a_place(routes_env, an, monkeypatch):
    """What the page sends: `others` reach the analysis (and are part of the
    question), a removed place comes back with the fields to pick another."""
    from timeseries import analysis_routes
    client, svc = routes_env
    db = analysis_routes._ts.timeseries_db
    db.register_external_timeseries('out', 'Station Outdoor Temperature', '°F', gateway='ambient-weather', node='Station', node_id='m1')
    db.register_external_timeseries('closet_t', 'Closet Temperature', '°F', gateway='pi', node='Closet', node_id='r1')
    db.register_external_timeseries('shop_t', 'Shop Temperature', '°F', gateway='pi', node='Shop', node_id='r2')
    home, cabin = svc.create(HOME), svc.create(CABIN)
    analysis_routes.invalidate()
    ask_ = lambda **item: client.post('/api/timeseries/analyze', json={'items': [dict({'type': 'weather', 'series_id': 'closet_t'}, **item)]}).get_json()['results'][0]  # noqa: E731
    assert ask_()['params']['place'] == home.id and ask_()['state'] == 'waiting'
    assert ask_(others=[{'series_id': 'shop_t', 'params': {'place': cabin.id}}, 'junk', {'series_id': 3}])['params']['place'] == cabin.id
    assert ask_(others='junk')['params']['place'] == home.id
    client.delete(f'/api/places/{cabin.id}')
    r = ask_(params={'place': cabin.id})
    assert 'removed' in r['error'] and r['field'] == 'place' and [o['label'] for o in r['fields'][0]['options']] == ['Home']
    assert ask_()['params']['place'] == home.id
