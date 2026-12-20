"""
Weather Underground source: utils/wunderground.py (the PWS API v2 client and
catalog) and timeseries/wunderground.py (config, polling, history), against
a fake api.weather.com on loopback with the documented response shapes
(observations/current, observations/all/1day, history/all) and The Weather
Company's error bodies.
"""
import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from utils import wunderground as wu

KEY = 'e1f10a1e78da46f5b10a1e78da96f525'
SID = 'KMTDAD123'
NOW = int(time.time() // 60 * 60)


def obs(epoch=NOW, temp=27.4, **over):
    """A current-conditions record as the docs show it."""
    r = {'stationID': SID, 'obsTimeUtc': '2026-12-20T15:00:00Z', 'obsTimeLocal': '2026-12-20 08:00:00',
         'neighborhood': 'Ashley Lake Rd', 'softwareType': 'WeatherLink Live 1.0', 'country': 'US',
         'solarRadiation': 211.0, 'lon': -114.6, 'realtimeFrequency': None, 'epoch': epoch, 'lat': 48.2,
         'uv': 1.0, 'winddir': 220, 'humidity': 81.0, 'qcStatus': 1,
         'imperial': {'temp': temp, 'heatIndex': temp, 'dewpt': 22.3, 'windChill': 21.0, 'windSpeed': 4.0,
                      'windGust': 9.0, 'pressure': 29.92, 'precipRate': 0.0, 'precipTotal': 0.02, 'elev': 3400.0}}
    r.update(over)
    return r


def hist(epoch, temp=20.0):
    """A history / rapid-history record (summaries over its interval)."""
    return {'stationID': SID, 'tz': 'America/Denver', 'obsTimeUtc': 'x', 'obsTimeLocal': 'x', 'epoch': epoch,
            'lat': 48.2, 'lon': -114.6, 'solarRadiationHigh': 50.0, 'uvHigh': 0.0, 'winddirAvg': 200,
            'humidityHigh': 90, 'humidityLow': 80, 'humidityAvg': 85, 'qcStatus': 1,
            'imperial': {'tempHigh': temp + 1, 'tempLow': temp - 1, 'tempAvg': temp, 'windspeedHigh': 6,
                         'windspeedLow': 0, 'windspeedAvg': 3, 'windgustHigh': 11, 'windgustLow': 2, 'windgustAvg': 5,
                         'dewptHigh': 15, 'dewptLow': 14, 'dewptAvg': 14.5, 'windchillHigh': 20, 'windchillLow': 18,
                         'windchillAvg': 19, 'heatindexHigh': 21, 'heatindexLow': 19, 'heatindexAvg': 20,
                         'pressureMax': 30.02, 'pressureMin': 30.00, 'pressureTrend': -0.01,
                         'precipRate': 0.0, 'precipTotal': 0.1}}


def local_date(back):
    return time.strftime('%Y%m%d', time.localtime(NOW - back * 86400))


class FakeWU:
    def __init__(self):
        self.key = KEY
        self.stations = {SID: {'current': obs(), 'today': [], 'days': {}}}
        self.requests = []
        self.fail = []
        self.bare_history = False
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), self._handler())
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

    def _handler(self):
        fake = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, status, body=None, headers=None):
                raw = body if isinstance(body, bytes) else (b'' if body is None else json.dumps(body).encode())
                self.send_response(status)
                if raw:
                    self.send_header('Content-Type', 'application/json')
                for k, v in (headers or {}).items():
                    self.send_header(k, v)
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                if raw:
                    self.wfile.write(raw)

            def _twc_error(self, status, code, message):
                self._send(status, {'metadata': {'transaction_id': 'x'}, 'success': False,
                                    'errors': [{'error': {'code': code, 'message': message}}]})

            def do_GET(self):
                u = urlparse(self.path)
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                fake.requests.append((u.path, q, dict(self.headers)))
                if fake.fail:
                    return self._send(*fake.fail.pop(0))
                if q.get('apiKey') != fake.key:
                    return self._twc_error(401, 'CDN-0001', 'Invalid apiKey.')
                st = fake.stations.get(q.get('stationId'))
                if u.path == '/v2/pws/observations/current':
                    if not st or not st['current']:
                        return self._send(204)
                    return self._send(200, {'observations': [st['current']]})
                if u.path == '/v2/pws/observations/all/1day':
                    return self._send(200, {'observations': st['today']} if st else None) if st else self._send(204)
                if u.path == '/v2/pws/history/all':
                    recs = (st or {}).get('days', {}).get(q.get('date'), [])
                    if not recs:
                        return self._send(204)
                    return self._send(200, recs[0] if fake.bare_history else {'observations': recs})
                return self._twc_error(404, 'NF', 'Not found')

        return H


@pytest.fixture
def fake(monkeypatch):
    f = FakeWU()
    monkeypatch.setattr(wu, 'API_BASE', f.base)
    monkeypatch.setattr(wu, 'MIN_INTERVAL_S', 0)
    yield f
    f.close()


@pytest.fixture
def source(fake, timeseries_env, tmp_path):
    from timeseries import sources, wunderground
    client, db = timeseries_env
    reg = sources.SourceRegistry(lambda: db, directory=str(tmp_path / 'sources'))
    os.makedirs(reg.directory)
    src = wunderground.WundergroundSource(lambda: db, reg._path('wunderground'), source_id='wunderground')
    src.sleep = lambda s: None
    src.clock = lambda: NOW
    reg._sources['wunderground'] = src
    sources.set_registry(reg)
    yield src, db, client
    sources.set_registry(None)


SUGGESTED = [f.key for f in wu.CATALOG if f.default]      # what the picker ticks to start with


def _connect(src, sid='kmtdad123', pick=True):
    """Key + station, and (unless pick=False) the picker's suggested readings for it."""
    return src.update({'api_key': KEY, 'stations': {sid: {'fields': SUGGESTED} if pick else {}}})


def _no_secrets(text):
    assert KEY not in text and 'apiKey=' not in text and '127.0.0.1' not in text


# ------------------------------------------------------------------ the client
def test_current_sends_the_documented_parameters(fake):
    o = wu.current(KEY, SID)
    assert o['imperial']['temp'] == 27.4
    path, q, headers = fake.requests[-1]
    assert path == '/v2/pws/observations/current'
    assert q == {'stationId': SID, 'format': 'json', 'units': 'e', 'numericPrecision': 'decimal', 'apiKey': KEY}
    assert headers.get('User-Agent') == 'cockpit-dashboard'


def test_no_report_in_the_last_hour_is_none(fake):
    fake.stations[SID]['current'] = None
    assert wu.current(KEY, SID) is None                       # 204
    fake.fail.append((200, b'Data Expired'))
    assert wu.current(KEY, SID) is None                       # the docs' "Data Expired" message


@pytest.mark.parametrize('answer, code, auth, retriable', [
    ((401, {'errors': [{'error': {'code': 'CDN-0001', 'message': 'Invalid apiKey.'}}]}), 'key-invalid', True, False),
    ((403, {}), 'forbidden', True, False),
    ((404, {}), 'not-found', False, False),
    ((500, {}), 'server-error', False, True),
    ((502, b'<html>bad gateway</html>'), 'server-error', False, True),
    ((400, {'errors': [{'error': {'code': 'X', 'message': 'Invalid date.'}}]}), 'http-error', False, False),
])
def test_errors_carry_a_code_and_never_the_key(fake, answer, code, auth, retriable):
    fake.fail.append(answer)
    with pytest.raises(wu.WuError) as e:
        wu.current(KEY, SID)
    assert (e.value.code, e.value.auth, e.value.retriable) == (code, auth, retriable)
    _no_secrets(e.value.message)
    if answer[0] in (401, 400):
        assert answer[1]['errors'][0]['error']['message'] in e.value.message   # their reason, quoted


def test_rate_limit_and_unreachable(fake):
    fake.fail.append((429, {}, {'Retry-After': '42'}))
    with pytest.raises(wu.WuError) as e:
        wu.current(KEY, SID)
    assert e.value.retriable and e.value.retry_after == 42
    fake.close()
    with pytest.raises(wu.WuError) as e:
        wu.current(KEY, SID)
    assert e.value.code == 'unreachable' and e.value.retriable
    _no_secrets(e.value.message)


def test_history_reads_wrapped_and_bare_answers(fake):
    fake.stations[SID]['days'][local_date(1)] = [hist(NOW - 86400)]
    assert len(wu.history_day(KEY, SID, local_date(1))) == 1
    assert fake.requests[-1][1]['date'] == local_date(1)
    fake.bare_history = True
    assert wu.history_day(KEY, SID, local_date(1))[0]['epoch'] == NOW - 86400
    assert wu.history_day(KEY, SID, local_date(5)) == []         # 204: no data that day


def test_catalog_matches_ambient_weather_ids_and_converts():
    from utils import ambient_weather as awn
    awn_ids = {(f.sensor, f.measure) for f in awn.CATALOG}
    for key in ('temp', 'humidity', 'dewpt', 'windSpeed', 'windGust', 'winddir', 'precipRate', 'precipTotal',
                'pressure', 'solarRadiation', 'uv'):
        f = wu.FIELDS[key]
        assert (f.sensor, f.measure) in awn_ids, key           # same series ids as an AWN station
    o, h = obs(), hist(NOW)
    assert wu.FIELDS['pressure'].value(o) == 1013.21
    assert wu.FIELDS['pressure'].value(h, past=True) == round(30.01 * wu.INHG_TO_HPA, 2)
    assert wu.FIELDS['temp'].value(h, past=True) == 20.0
    assert wu.FIELDS['windGust'].value(h, past=True) == 11
    assert wu.FIELDS['humidity'].value(h, past=True) == 85
    assert wu.FIELDS['temp'].value({'imperial': {'temp': None}}) is None
    assert wu.normalize_station_id(' kmtkalis335 ') == 'KMTKALIS335'
    assert wu.normalize_station_id('KMT KALIS') is None and wu.normalize_station_id('K/../x') is None


def test_summary_never_shows_coordinates():
    s = wu.station_summary(obs(), SID)
    assert s == {'id': SID, 'name': 'Ashley Lake Rd', 'location': None, 'software': 'WeatherLink Live 1.0',
                 'last_reading': float(NOW)}
    assert '48.2' not in json.dumps(s)


# ------------------------------------------------------------------ the source
def test_nothing_runs_without_a_key(source, fake):
    src, db, _c = source
    assert src.poll_once() is None
    assert src.status()['state'] == 'off'
    assert fake.requests == []


def test_connecting_checks_the_key_against_the_station(source, fake):
    src, db, _c = source
    st = _connect(src)
    assert [r[0] for r in fake.requests] == ['/v2/pws/observations/current']
    assert st['configured'] and st['enabled'] and st['stations'] == [SID]      # id normalized
    _no_secrets(json.dumps(st))
    assert stat.S_IMODE(os.stat(src.config_path).st_mode) == 0o600
    assert json.load(open(src.config_path)) == {'type': 'wunderground', 'api_key': KEY, 'enabled': True,
                                                'stations': {SID: {'fields': SUGGESTED}}}


def test_refusals_save_nothing(source, fake):
    from timeseries.station_source import SourceError
    src, db, _c = source
    with pytest.raises(SourceError) as e:
        src.update({'api_key': 'wrong'})
    assert 'station ID too' in str(e.value)                    # a key alone can't be checked
    with pytest.raises(SourceError) as e:
        src.update({'api_key': 'wrong', 'stations': {SID: {}}})
    assert 'doesn’t accept that API key' in str(e.value) and e.value.status == 400
    with pytest.raises(SourceError) as e:
        src.update({'api_key': KEY, 'stations': {'KNOSUCH1': {}}})
    assert 'hasn’t reported in the last hour' in str(e.value)
    with pytest.raises(SourceError):
        src.update({'api_key': KEY, 'stations': {'not an id': {}}})
    assert not os.path.exists(src.config_path)


def test_a_poll_records_the_station_as_a_node(source, fake):
    src, db, _c = source
    _connect(src)
    assert src.poll_once() == 120
    meta = {m['id']: m for m in db.list_external_timeseries()}
    t = meta['kmtdad123_outdoor_temperature']
    assert t['name'] == 'KMTDAD123 Outdoor Temperature' and t['units'] == '°F'      # named after the station
    assert (t['gateway'], t['node'], t['node_id'], t['category']) == ('wunderground', SID, SID, 'Weather')
    assert db.query_latest('kmtdad123_baro_pressure', 1)[0]['value'] == 1013.21
    assert db.query_latest('kmtdad123_outdoor_temperature', 1)[0]['timestamp'] == NOW
    assert 'kmtdad123_outdoor_wind_chill' not in meta     # off by default
    dev = src.status()['devices'][0]
    assert (dev['id'], dev['name'], dev['software'], dev['node'], dev['missing']) == \
        (SID, 'Ashley Lake Rd', 'WeatherLink Live 1.0', SID, False)
    assert {f['key']: f['recording'] for f in dev['fields']}['windChill'] is False


def test_unchanged_readings_are_not_rewritten(source, fake, monkeypatch):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    calls = []
    real = db.insert_datapoints_batch
    monkeypatch.setattr(db, 'insert_datapoints_batch', lambda rows: (calls.append(rows), real(rows)))
    src.poll_once()
    assert calls == []
    fake.stations[SID]['current'] = obs(NOW + 120, temp=26.0)
    src.poll_once()
    assert len(calls) == 1 and db.query_latest('kmtdad123_outdoor_temperature', 1)[0]['value'] == 26.0


def test_a_quiet_station_is_marked_not_an_error(source, fake):
    src, db, _c = source
    _connect(src)
    fake.stations[SID]['current'] = None
    assert src.poll_once() == 120
    st = src.status()
    assert st['state'] == 'ok' and st['devices'][0]['missing'] is True


@pytest.mark.parametrize('answer, delay', [
    ((401, {}), 600),
    ((429, {}, {'Retry-After': '90'}), 90),
    ((500, {}), 120),
])
def test_poll_failures_wait_and_show(source, fake, answer, delay):
    src, db, _c = source
    _connect(src)
    fake.fail.append(answer)
    assert src.poll_once() == delay
    st = src.status()
    assert st['state'] == 'error' and st['error']['message'].startswith(SID)
    _no_secrets(json.dumps(st))
    assert src.poll_once() == 120 and src.status()['state'] == 'ok'


def test_picks_stations_and_their_limit(source, fake):
    from timeseries.station_source import SourceError
    src, db, _c = source
    _connect(src)
    src.update({'stations': {SID: {'fields': ['temp', 'windChill']}}})
    src.poll_once()
    assert {m['id'] for m in db.list_external_timeseries()} == {
        'kmtdad123_outdoor_temperature', 'kmtdad123_outdoor_wind_chill'}
    with pytest.raises(SourceError):
        src.update({'stations': {SID: {'fields': ['temp', 'bogus']}}})
    for n in range(3):
        fake.stations[f'KMTX{n}'] = {'current': obs(stationID=f'KMTX{n}'), 'today': [], 'days': {}}
        src.update({'stations': {f'KMTX{n}': {}}})
    assert src.poll_seconds() == 480                          # 4 stations: still ~720 requests a day
    fake.stations['KMTX9'] = {'current': obs(), 'today': [], 'days': {}}
    with pytest.raises(SourceError) as e:
        src.update({'stations': {'KMTX9': {}}})
    assert 'Up to 4 stations' in str(e.value)
    st = src.update({'stations': {'KMTX0': None, 'KMTX1': None, 'KMTX2': None}})
    assert st['stations'] == [SID]
    st = src.update({'stations': {SID: None}})
    assert not st['enabled'] and not st['configured']         # no station left: off
    st = src.update({'stations': {SID: {}}})                  # a station again, with the saved key: on
    assert st['enabled'] and st['configured']
    src.update({'enabled': False})
    st = src.update({'stations': {'KMTX0': {}}})              # but adding one to a paused source keeps it paused
    assert not st['enabled']


def test_a_name_taken_in_id_form_gets_a_number(source, fake):
    src, db, _c = source
    # "kmtdad-123" isn't "KMTDAD123", but both would be kmtdad123_… ids
    db.register_external_timeseries('kmtdad_123_outdoor_temperature', 'kmtdad-123 Outdoor Temperature',
                                    '°F', tags=['kmtdad-123'], gateway='ambient-weather',
                                    node='kmtdad-123', node_id='C8:C9:A3:16:AB:24')
    db.register_external_timeseries('kmtdad123_bme_temperature', 'kmtdad123 Temperature', '°F',
                                    tags=['kmtdad123'], node='kmtdad123', node_id='ab01-3')
    _connect(src)
    src.poll_once()
    assert 'kmtdad123_2_outdoor_temperature' in {m['id'] for m in db.list_external_timeseries()}
    assert src.status()['devices'][0]['node'] == 'KMTDAD123 2'


def test_nothing_is_recorded_until_readings_are_picked(source, fake):
    from timeseries.station_source import SourceError
    src, db, _c = source
    st = _connect(src, pick=False)
    src.poll_once()
    dev = src.status()['devices'][0]
    assert not dev['setup'] and dev['recording'] == 0 and not dev['node_fixed']
    assert dev['node'] == SID and dev['fields'] and not any(f['recording'] for f in dev['fields'])
    assert {f['key'] for f in dev['fields'] if f['default']} >= {'temp', 'humidity'}     # the suggestions
    assert db.list_external_timeseries() == []
    with pytest.raises(SourceError) as e:
        src.start_backfill(1)
    assert 'Choose the readings' in str(e.value)
    with pytest.raises(SourceError) as e:                    # names follow the node rules
        src.update({'stations': {SID: {'fields': ['temp'], 'node': 'Dad’s place!'}}})
    assert 'letters, digits' in str(e.value)
    st = src.update({'stations': {SID: {'fields': ['temp'], 'node': '  Dads   place '}}})
    assert st['devices'][0]['node'] == 'Dads place' and st['devices'][0]['setup']
    src.poll_once()
    assert [m['id'] for m in db.list_external_timeseries()] == ['dads_place_outdoor_temperature']
    assert src.status()['devices'][0]['node_fixed']
    with pytest.raises(SourceError) as e:                    # its series exist: renaming moves them
        src.update({'stations': {SID: {'node': 'Elsewhere'}}})
    assert 'rename it under Nodes' in str(e.value)
    st = src.update({'stations': {SID: {'fields': None}}})   # stop recording it
    assert not st['devices'][0]['setup'] and st['devices'][0]['recording'] == 0


def test_a_custom_name_that_is_another_nodes_is_refused(source, fake):
    from timeseries.station_source import SourceError
    src, db, _c = source
    db.register_external_timeseries('shop_bme_temperature', 'Shop Temperature', '°F',
                                    tags=['Shop'], node='Shop', node_id='ab01-4')
    _connect(src, pick=False)
    with pytest.raises(SourceError) as e:
        src.update({'stations': {SID: {'fields': ['temp'], 'node': 'shop'}}})
    assert 'already a node' in str(e.value)
    assert 'fields' not in json.load(open(src.config_path))['stations'][SID]   # nothing saved


def test_forget_and_pause(source, fake):
    src, db, _c = source
    _connect(src)
    st = src.update({'enabled': False})
    assert st['state'] == 'off' and st['devices'] == []
    n = len(fake.requests)
    assert src.poll_once() is None and len(fake.requests) == n
    st = src.update({'forget': True})
    saved = json.load(open(src.config_path))
    assert 'api_key' not in saved and saved['stations'] == {SID: {'fields': SUGGESTED}} and not st['configured']


# ------------------------------------------------------------------ history
def _wait(src, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        b = src.status()['backfill']
        if b and not b['running']:
            return b
        time.sleep(0.02)
    raise AssertionError('history job never finished')


def test_history_today_then_one_request_per_day(source, fake):
    src, db, _c = source
    fake.stations[SID]['today'] = [hist(NOW - 3600 * k, temp=25.0) for k in range(5, 0, -1)]
    for back in (1, 2, 3):
        fake.stations[SID]['days'][local_date(back)] = [hist(NOW - back * 86400 - 300 * k, temp=10.0 + back)
                                                        for k in range(12)]
    _connect(src)
    src.poll_once()
    job = src.start_backfill(3)
    assert job['total'] == 3
    b = _wait(src)
    assert b['error'] is None and b['done'] == 3
    paths = [(p, q.get('date')) for p, q, _h in fake.requests if p != '/v2/pws/observations/current']
    assert paths == [('/v2/pws/observations/all/1day', None), ('/v2/pws/history/all', local_date(1)),
                     ('/v2/pws/history/all', local_date(2))]
    rows = db.query_range('kmtdad123_outdoor_temperature', 0, NOW + 1)
    assert len(rows) == 5 + 12 + 12 + 1                      # today's 5, two past days, the live reading
    assert {r['value'] for r in rows} == {25.0, 11.0, 12.0, 27.4}
    gust = db.query_range('kmtdad123_wind_gust', NOW - 2 * 86400 - 4000, NOW - 2 * 86400 + 1)
    assert gust and gust[0]['value'] == 11                    # windgustHigh


def test_history_stops_after_a_quiet_week(source, fake):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    src.start_backfill(60)
    b = _wait(src)
    assert b['error'] is None and b['done'] == 60
    asked = [p for p, _q, _h in fake.requests if p != '/v2/pws/observations/current']
    assert len(asked) == 7                                    # today + 6 empty days, then it stops


def test_history_retries_and_reports(source, fake):
    src, db, _c = source
    fake.stations[SID]['today'] = [hist(NOW - 600)]
    _connect(src)
    src.poll_once()
    fake.fail.append((500, {}))
    src.start_backfill(1)
    b = _wait(src)
    assert b['error'] is None and b['samples'] > 0
    fake.fail.append((401, {}))
    src.start_backfill(1)
    b = _wait(src)
    assert 'doesn’t accept that API key' in b['error']
    _no_secrets(b['error'])


# ------------------------------------------------------------------ polling period, the day's requests
def test_the_polling_period(source, fake):
    from timeseries.station_source import SourceError
    src, db, _c = source
    _connect(src)
    p = src.status()['poll']
    assert p == {'minutes': 2, 'saved': None, 'default': 2, 'min': 1, 'max': 1440, 'per_day': 720,
                 'max_per_day': 1450, 'used_24h': 1}           # the connect's check
    st = src.update({'poll_minutes': 5})
    assert st['poll']['minutes'] == 5 and st['poll']['saved'] == 5 and st['poll']['per_day'] == 288
    assert src.poll_once() == 300
    assert src.update({'poll_minutes': 1})['poll']['per_day'] == 1440   # one station every minute: 1,440 ≤ 1,450
    for bad in (0, 1.5, '5', True, 2000):
        with pytest.raises(SourceError):
            src.update({'poll_minutes': bad})
    # a second station: every minute would be 2,880 a day, so the saved 1 is raised to 2
    fake.stations['KMTX0'] = {'current': obs(stationID='KMTX0'), 'today': [], 'days': {}}
    st = src.update({'stations': {'KMTX0': {}}})
    assert st['poll']['saved'] == 2 and st['poll']['min'] == 2 and st['poll']['per_day'] == 1440
    with pytest.raises(SourceError) as e:
        src.update({'poll_minutes': 1})
    assert 'Every 2 minutes at the fastest with 2 stations' in str(e.value) and '1,450' in str(e.value)
    st = src.update({'poll_minutes': None})
    assert st['poll']['saved'] is None and st['poll']['minutes'] == 4     # the default: 2 a station
    assert json.load(open(src.config_path)).get('poll_minutes') is None


def test_the_limit_is_one_constant(source, fake, monkeypatch):
    from timeseries.station_source import SourceError
    src, db, _c = source
    monkeypatch.setattr(wu, 'MAX_REQUESTS_PER_DAY', 100)
    _connect(src)
    p = src.status()['poll']
    assert p['min'] == 15 and p['minutes'] == 15 and p['max_per_day'] == 100      # 1440 / 100 → 15 minutes
    with pytest.raises(SourceError):
        src.update({'poll_minutes': 14})
    assert src.update({'poll_minutes': 15})['poll']['per_day'] == 96


def test_every_request_is_counted_and_remembered(source, fake):
    from timeseries import wunderground as wsrc
    src, db, _c = source
    _connect(src)
    for _ in range(3):
        src.poll_once()
    led = src._ledger(KEY)
    assert led.count() == 4 and led.count(('poll',)) == 3 and led.count(('check',)) == 1
    files = [f for f in os.listdir(os.path.dirname(src.config_path)) if f.endswith('.requests')]
    assert len(files) == 1 and KEY not in files[0]
    assert oct(os.stat(os.path.join(os.path.dirname(src.config_path), files[0])).st_mode & 0o777) == '0o600'
    # a restart reads them back; a day later they're gone
    again = wsrc.RequestLedger(led.path, lambda: NOW)
    assert again.count() == 4
    assert wsrc.RequestLedger(led.path, lambda: NOW + 86401).count() == 0
    # a refused key costs nothing and leaves nothing
    before = sorted(os.listdir(os.path.dirname(src.config_path)))
    from timeseries.station_source import SourceError
    with pytest.raises(SourceError):
        src.test('nope', SID)
    assert sorted(os.listdir(os.path.dirname(src.config_path))) == before


def test_polls_never_go_over_the_day(source, fake):
    src, db, _c = source
    _connect(src)
    led = src._ledger(KEY)
    led._times[:0] = [(NOW - 80000 + i, 'poll') for i in range(1449)]   # with the connect's check, a full day: the oldest frees at NOW + 6400
    n = len(fake.requests)
    delay = src.poll_once()
    assert len(fake.requests) == n and src.status()['state'] == 'error'
    assert src.status()['error']['code'] == 'daily-limit' and 6000 < delay <= 6400
    assert '1,450 requests a day' in src.status()['error']['message']


def test_history_only_uses_what_polling_leaves_and_waits_for_more(source, fake):
    src, db, _c = source
    fake.stations[SID]['today'] = [hist(NOW - 600)]
    for back in (1, 2):
        fake.stations[SID]['days'][local_date(back)] = [hist(NOW - back * 86400)]
    _connect(src)
    src.update({'poll_minutes': 2})                           # 720 polls a day: 730 left for history
    led = src._ledger(KEY)
    led._times[:0] = [(NOW - 86000 + i, 'history') for i in range(729)]   # one left; the oldest frees at NOW + 400
    clock = {'t': NOW}
    src.clock = lambda: clock['t']
    led.clock = src.clock
    waits = []

    def sleep(s):
        waits.append((s, src.status()['backfill']['waiting_until']))
        clock['t'] += s
    src.sleep = sleep
    src.start_backfill(3)
    b = _wait(src)
    assert b['error'] is None and b['done'] == 3
    asked = [p for p, _q, _h in fake.requests if p != '/v2/pws/observations/current']
    assert len(asked) == 3
    assert waits and all(s <= 60 for s, _u in waits) and waits[0][1] == pytest.approx(NOW + 400, abs=1)
    assert b.get('waiting_until') is None


def test_history_is_refused_when_polling_takes_the_whole_day(source, fake, monkeypatch):
    from timeseries.station_source import SourceError
    src, db, _c = source
    monkeypatch.setattr(wu, 'MAX_REQUESTS_PER_DAY', 1440)
    _connect(src)
    src.update({'poll_minutes': 1})                           # 1,440 of 1,440: nothing left
    with pytest.raises(SourceError) as e:
        src.start_backfill(3)
    assert 'Polling every 1 minute uses all 1,440' in str(e.value)
    src.update({'poll_minutes': 2})
    assert src.start_backfill(1)['running']
    _wait(src)


# ------------------------------------------------------------------ routes
def test_routes(source, fake):
    src, db, client = source
    assert client.get('/api/sources/wunderground').get_json()['state'] == 'off'
    assert client.get('/api/sources/nope').status_code == 404
    r = client.post('/api/sources/wunderground/test', json={'api_key': KEY, 'station_id': SID})
    assert r.status_code == 200 and r.get_json()['station']['name'] == 'Ashley Lake Rd'
    assert not os.path.exists(src.config_path)
    r = client.put('/api/sources/wunderground', json={'api_key': 'nope', 'stations': {SID: {}}})
    assert r.status_code == 400
    r = client.put('/api/sources/wunderground', json={'api_key': KEY, 'stations': {SID: {}}})
    assert r.status_code == 200 and r.get_json()['configured']
    _no_secrets(r.get_data(as_text=True))
    src.poll_once()
    _no_secrets(client.get('/api/sources/wunderground').get_data(as_text=True))
    r = client.post('/api/sources/wunderground/backfill', json={'days': 1})
    assert r.status_code == 409 and 'Choose the readings' in r.get_json()['error']
    r = client.put('/api/sources/wunderground', json={'stations': {SID: {'fields': ['temp']}}})
    assert r.status_code == 200 and r.get_json()['devices'][0]['setup']
    r = client.post('/api/sources/wunderground/backfill', json={'days': 1})
    assert r.status_code == 200
    _wait(src)
    r = client.put('/api/sources/wunderground', json={'enabled': False}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403
