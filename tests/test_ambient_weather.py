"""
Ambient Weather Network source: utils/ambient_weather.py (the client and the
catalog) and timeseries/ambient.py (config, polling, history, the routes),
against a fake Ambient Weather API on loopback with the real API's shapes and
errors (github.com/ambient-weather/api-docs).
"""
import json
import os
import stat
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from utils import ambient_weather as awn

APP, API = 'app-key-1234', 'api-key-5678'
MAC = '00:0E:C6:20:0F:7B'
NOW_MS = int(time.time() // 60 * 60 * 1000)


def reading(t_ms, **over):
    r = {'dateutc': t_ms, 'tempf': 41.2, 'humidity': 55, 'tempinf': 68.9, 'humidityin': 38,
         'baromrelin': 29.92, 'baromabsin': 25.4, 'windspeedmph': 3.4, 'windgustmph': 6.9,
         'winddir': 212, 'hourlyrainin': 0, 'dailyrainin': 0.05, 'weeklyrainin': 0.4,
         'solarradiation': 120.5, 'uv': 1, 'feelsLike': 39.0, 'dewPoint': 26.1, 'battout': 1,
         'date': '2026-12-20T15:00:00.000Z'}
    r.update(over)
    return r


def device(mac=MAC, last=None, name='Kalispell PWS'):
    return {'macAddress': mac, 'lastData': last if last is not None else reading(NOW_MS),
            'info': {'name': name, 'coords': {'address': '123 Secret Rd, Kalispell, MT', 'location': 'Kalispell',
                                              'coords': {'lat': 48.2, 'lon': -114.3}, 'elevation': 900}}}


class FakeAWN:
    """The parts of rt.ambientweather.net/v1 the dashboard uses."""

    def __init__(self):
        self.devices = [device()]
        self.history = {}           # mac -> [records]
        self.requests = []          # (path, query dict)
        self.fail = []              # queued (status, body, headers) answers
        self.app_key, self.api_key = APP, API
        handler = self._handler()
        self.server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}/v1'
        threading.Thread(target=self.server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()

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
                if not q.get('apiKey'):
                    return self._send(401, {'error': 'apiKey-missing'})
                if not q.get('applicationKey'):
                    return self._send(401, {'error': 'applicationKey-missing'})
                if q['applicationKey'] == fake.api_key:
                    return self._send(401, {'error': 'You are using an apiKey as your applicationKey. '
                                                     'Please create an applicationKey.'})
                if q['applicationKey'] != fake.app_key:
                    return self._send(401, {'error': 'applicationKey-invalid'})
                if q['apiKey'] != fake.api_key:
                    return self._send(401, {'error': 'apiKey-invalid'})
                if u.path == '/v1/devices':
                    return self._send(200, fake.devices)
                if u.path.startswith('/v1/devices/'):
                    mac = unquote(u.path[len('/v1/devices/'):])
                    if mac not in fake.history and mac not in [d['macAddress'] for d in fake.devices]:
                        return self._send(404, {'error': 'device-not-found'})
                    end = int(q.get('endDate', 10 ** 15))
                    limit = int(q.get('limit', 288))
                    recs = sorted((r for r in fake.history.get(mac, []) if r['dateutc'] <= end),
                                  key=lambda r: -r['dateutc'])
                    return self._send(200, recs[:limit])
                return self._send(404, {'error': 'not-found'})

        return H


@pytest.fixture
def fake(monkeypatch):
    f = FakeAWN()
    monkeypatch.setattr(awn, 'API_BASE', f.base)
    monkeypatch.setattr(awn, 'MIN_INTERVAL_S', 0)
    yield f
    f.close()


@pytest.fixture
def source(fake, timeseries_env, tmp_path):
    """(AmbientSource "ambient" on a temp config + temp DB, listed in a temp
    source list so the routes reach it; db; client with the routes)."""
    from timeseries import ambient, sources
    client, db = timeseries_env
    reg = sources.SourceRegistry(lambda: db, directory=str(tmp_path / 'sources'))
    os.makedirs(reg.directory)
    src = ambient.AmbientSource(lambda: db, reg._path('ambient'), source_id='ambient')
    src.sleep = lambda s: None
    reg._sources['ambient'] = src
    sources.set_registry(reg)
    yield src, db, client
    sources.set_registry(None)


SUGGESTED = [f.key for f in awn.CATALOG if f.default]     # what the picker ticks to start with


def _connect(src, pick=True):
    """Keys, and (unless pick=False) the picker's suggested readings for the station."""
    body = {'application_key': APP, 'api_key': API}
    if pick:
        body['devices'] = {MAC: {'fields': SUGGESTED}}
    return src.update(body)


def _no_secrets(text, fake=None):
    for secret in (APP, API):
        assert secret not in text
    assert '127.0.0.1' not in text and 'apiKey=' not in text


# ------------------------------------------------------------------ the client
def test_list_devices_sends_both_keys_and_a_user_agent(fake):
    devs = awn.list_devices(APP, API)
    assert [d['macAddress'] for d in devs] == [MAC]
    path, q, headers = fake.requests[-1]
    assert path == '/v1/devices' and q['applicationKey'] == APP and q['apiKey'] == API
    assert headers.get('User-Agent') == 'cockpit-dashboard'


@pytest.mark.parametrize('answer, code, auth, retriable', [
    ((401, {'error': 'apiKey-invalid'}), 'apiKey-invalid', True, False),
    ((401, {'error': 'applicationKey-invalid'}), 'applicationKey-invalid', True, False),
    ((401, {'error': 'You are using an apiKey as your applicationKey. Please...'}), 'apiKey-as-applicationKey', True, False),
    ((401, {'error': 'not-authorized'}), 'not-authorized', False, False),
    ((404, {'error': 'device-not-found'}), 'device-not-found', False, False),
    ((500, {'error': 'unknown-error'}), 'unknown-error', False, True),
    ((503, b'<html>bad gateway</html>'), 'server-error', False, True),
    ((418, {}), 'http-error', False, False),
])
def test_errors_carry_a_code_and_never_the_keys(fake, answer, code, auth, retriable):
    fake.fail.append(answer)
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.code == code
    assert e.value.auth is auth
    assert e.value.retriable is retriable
    _no_secrets(e.value.message)
    _no_secrets(str(e.value))


def test_rate_limit_honors_retry_after(fake):
    fake.fail.append((429, {'error': 'above-user-rate-limit'}, {'Retry-After': '7'}))
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.retriable and e.value.retry_after == 7 and not e.value.auth
    fake.fail.append((429, {'error': 'above-app-rate-limit'}, {'Retry-After': 'soon'}))
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.retry_after == 5
    fake.fail.append((429, {}, {'Retry-After': '99999'}))
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.retry_after == 300


def test_garbage_and_unreachable(fake, monkeypatch):
    fake.fail.append((200, b'not json'))
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.code == 'bad-response' and e.value.retriable
    fake.fail.append((200, {'error': 'x'}))
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.code == 'bad-response'
    fake.close()
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices(APP, API)
    assert e.value.code == 'unreachable' and e.value.retriable
    _no_secrets(e.value.message)


def test_missing_keys_never_make_a_request(fake):
    with pytest.raises(awn.AmbientError) as e:
        awn.list_devices('', API)
    assert e.value.auth
    assert fake.requests == []


def test_throttle_spaces_requests_with_one_key(fake, monkeypatch):
    monkeypatch.setattr(awn, 'MIN_INTERVAL_S', 0.25)
    t0 = time.monotonic()
    awn.list_devices(APP, API)
    awn.list_devices(APP, API)
    assert time.monotonic() - t0 >= 0.25


def test_history_asks_for_a_day_before_end_date(fake):
    fake.history[MAC] = [reading(NOW_MS - i * 300_000) for i in range(400)]
    recs = awn.device_history(APP, API, MAC, end_ms=NOW_MS - 3_600_000)
    path, q, _h = fake.requests[-1]
    assert path == f'/v1/devices/{MAC}' and q['limit'] == '288' and q['endDate'] == str(NOW_MS - 3_600_000)
    assert len(recs) == 288 and recs[0]['dateutc'] == NOW_MS - 3_600_000


def test_catalog_ids_are_unique_and_values_convert():
    pairs = [(f.sensor, f.measure) for f in awn.CATALOG]
    assert len(pairs) == len(set(pairs))
    assert len(awn.FIELDS) == len(awn.CATALOG)
    assert {f.group for f in awn.CATALOG} <= set(awn.GROUP_ORDER)
    assert awn.FIELDS['baromrelin'].value({'baromrelin': 29.92}) == 1013.21
    assert awn.FIELDS['tempf'].value({'tempf': True}) is None
    assert awn.FIELDS['tempf'].value({'tempf': float('nan')}) is None
    assert awn.FIELDS['tempf'].value({'tempf': 'n/a'}) is None
    assert awn.FIELDS['tempf'].value({'tempf': 0}) == 0
    assert awn.reading_time({'dateutc': 1_700_000_000_000}) == 1_700_000_000
    assert awn.reading_time({'dateutc': True}) is None


def test_summary_never_shows_the_address_or_coordinates():
    s = awn.device_summary(device())
    assert s == {'mac': MAC, 'name': 'Kalispell PWS', 'location': 'Kalispell', 'last_reading': NOW_MS / 1000}
    assert 'Secret' not in json.dumps(s) and '48.2' not in json.dumps(s)


# ------------------------------------------------------------------ the source
def test_nothing_runs_without_keys(source, fake):
    src, db, _c = source
    assert src.poll_once() is None
    st = src.status()
    assert st['state'] == 'off' and not st['configured'] and st['devices'] == []
    assert fake.requests == []


def test_connecting_tries_the_keys_and_keeps_them_private(source, fake):
    src, db, _c = source
    st = _connect(src)
    assert fake.requests and fake.requests[0][0] == '/v1/devices'
    assert st['configured'] and st['enabled'] and st['keys'] == {'application_key': True, 'api_key': True}
    _no_secrets(json.dumps(st))
    mode = stat.S_IMODE(os.stat(src.config_path).st_mode)
    assert mode == 0o600
    saved = json.load(open(src.config_path))
    assert saved['application_key'] == APP and saved['api_key'] == API and saved['enabled'] is True


def test_keys_it_refuses_are_not_saved(source, fake):
    from timeseries.ambient import SourceError
    src, db, _c = source
    with pytest.raises(SourceError) as e:
        src.update({'application_key': APP, 'api_key': 'wrong-key'})
    assert e.value.status == 400 and 'API key' in str(e.value)
    assert not os.path.exists(src.config_path)
    with pytest.raises(SourceError) as e:
        src.update({'application_key': API, 'api_key': API})
    assert 'Application key field has an API key' in str(e.value)
    with pytest.raises(SourceError):
        src.update({'application_key': 'has space', 'api_key': API})
    with pytest.raises(SourceError):
        src.update({'enabled': True})          # no keys yet


def test_a_blank_key_keeps_the_saved_one(source, fake):
    src, db, _c = source
    _connect(src)
    fake.api_key = 'api-key-NEW'
    src.update({'api_key': 'api-key-NEW', 'application_key': ''})
    saved = json.load(open(src.config_path))
    assert saved['application_key'] == APP and saved['api_key'] == 'api-key-NEW'


def test_a_poll_records_the_default_readings_as_a_node(source, fake):
    src, db, _c = source
    _connect(src)
    assert src.poll_once() == 60
    meta = {m['id']: m for m in db.list_external_timeseries()}
    t = meta['kalispell_pws_outdoor_temperature']
    assert t['name'] == 'Kalispell PWS Outdoor Temperature' and t['units'] == '°F'
    assert t['category'] == 'Weather' and t['gateway'] == 'ambient-weather'
    assert t['node'] == 'Kalispell PWS' and t['node_id'] == MAC
    assert t['tags'][:2] == ['Kalispell PWS', 'ambient weather']
    assert meta['kalispell_pws_baro_pressure']['units'] == 'hPa'
    assert db.query_latest('kalispell_pws_baro_pressure', 1)[0]['value'] == 1013.21
    assert db.query_latest('kalispell_pws_indoor_temperature', 1)[0]['value'] == 68.9
    assert db.query_latest('kalispell_pws_outdoor_temperature', 1)[0]['timestamp'] == NOW_MS / 1000
    # off by default: batteries, weekly rain, absolute pressure
    for sid in ('kalispell_pws_battery_outdoor', 'kalispell_pws_rain_week', 'kalispell_pws_baro_absolute'):
        assert sid not in meta
    # nothing the station doesn't report
    assert 'kalispell_pws_air_pm25' not in meta


def test_an_unchanged_reading_is_not_written_again(source, fake, monkeypatch):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    calls = []
    real = db.insert_datapoints_batch
    monkeypatch.setattr(db, 'insert_datapoints_batch', lambda rows: (calls.append(rows), real(rows)))
    src.poll_once()
    assert calls == []
    fake.devices = [device(last=reading(NOW_MS + 60_000, tempf=42.0))]
    src.poll_once()
    assert len(calls) == 1
    assert db.query_latest('kalispell_pws_outdoor_temperature', 1)[0]['value'] == 42.0


def test_picked_readings_replace_the_defaults(source, fake):
    from timeseries.ambient import SourceError
    src, db, _c = source
    _connect(src)
    st = src.update({'devices': {MAC: {'fields': ['tempf', 'battout', 'tempf']}}})
    assert json.load(open(src.config_path))['devices'][MAC]['fields'] == ['tempf', 'battout']
    dev = st['devices'][0] if st['devices'] else None
    src.poll_once()
    st = src.status()
    dev = st['devices'][0]
    rec = {f['key']: f['recording'] for f in dev['fields']}
    assert rec['tempf'] and rec['battout'] and not rec['humidity']
    assert dev['recording'] == 2
    ids = {m['id'] for m in db.list_external_timeseries()}
    assert ids == {'kalispell_pws_outdoor_temperature', 'kalispell_pws_battery_outdoor'}
    with pytest.raises(SourceError):
        src.update({'devices': {MAC: {'fields': ['tempf', 'rm -rf']}}})
    src.update({'devices': {MAC: {'fields': None}}})
    assert MAC not in json.load(open(src.config_path))['devices']


def test_status_lists_the_station_and_its_readings(source, fake):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    st = src.status()
    assert st['state'] == 'ok'
    dev = st['devices'][0]
    assert dev['mac'] == MAC and dev['name'] == 'Kalispell PWS' and dev['location'] == 'Kalispell'
    assert dev['node'] == 'Kalispell PWS'
    f = {x['key']: x for x in dev['fields']}
    assert f['baromrelin']['value'] == 1013.21 and f['baromrelin']['units'] == 'hPa'
    assert f['tempf']['series_id'] == 'kalispell_pws_outdoor_temperature'
    assert f['battout']['recording'] is False and f['battout']['default'] is False
    assert 'Secret' not in json.dumps(st)
    _no_secrets(json.dumps(st))


def test_a_taken_name_gets_a_number(source, fake):
    src, db, _c = source
    db.register_external_timeseries('kalispell_pws_bme_temperature', 'Kalispell PWS Temperature', '°F',
                                    tags=['Kalispell PWS', 'bme', 'lora'], node='Kalispell PWS', node_id='ab01-3')
    _connect(src)
    src.poll_once()
    ids = {m['id'] for m in db.list_external_timeseries()}
    assert 'kalispell_pws_2_outdoor_temperature' in ids


def test_a_rename_in_the_data_dialog_is_followed(source, fake, tmp_path):
    from timeseries.maintenance import Maintenance
    src, db, _c = source
    _connect(src)
    src.poll_once()
    m = Maintenance(db.db_path, str(tmp_path / 'j.jsonl'), str(tmp_path / 'b.db'))
    plan = m.plan_rename('Kalispell PWS', 'Backyard')
    assert not plan['problems']
    m.execute_rename(plan, 'op1')
    fake.devices = [device(last=reading(NOW_MS + 60_000, tempf=43.5))]
    src.poll_once()
    ids = {x['id'] for x in db.list_external_timeseries()}
    assert 'backyard_outdoor_temperature' in ids
    assert not any(i.startswith('weather_station') for i in ids)
    rows = db.query_range('backyard_outdoor_temperature', 0, time.time() + 3600)
    assert [r['value'] for r in rows] == [41.2, 43.5]
    assert src.status()['devices'][0]['node'] == 'Backyard'


def test_a_deleted_node_registers_again(source, fake):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    for x in db.list_external_timeseries():
        db.delete_external_timeseries(x['id'])
    fake.devices = [device(last=reading(NOW_MS + 60_000))]
    src.poll_once()
    assert 'kalispell_pws_outdoor_temperature' in {x['id'] for x in db.list_external_timeseries()}


@pytest.mark.parametrize('answer, delay, state', [
    ((401, {'error': 'apiKey-invalid'}), 600, 'error'),
    ((429, {'error': 'above-user-rate-limit'}, {'Retry-After': '12'}), 12, 'error'),
    ((500, {'error': 'unknown-error'}), 60, 'error'),
])
def test_poll_failures_wait_and_show(source, fake, answer, delay, state):
    src, db, _c = source
    _connect(src)
    fake.fail.append(answer)
    assert src.poll_once() == delay
    st = src.status()
    assert st['state'] == state and st['error']['message']
    _no_secrets(json.dumps(st))
    assert src.poll_once() == 60 and src.status()['state'] == 'ok'


def test_turning_off_and_forgetting(source, fake):
    src, db, _c = source
    _connect(src)
    src.poll_once()
    st = src.update({'enabled': False})
    assert st['state'] == 'off' and st['configured'] and st['devices'] == []
    n = len(fake.requests)
    assert src.poll_once() is None and len(fake.requests) == n
    st = src.update({'forget': True})
    saved = json.load(open(src.config_path))
    assert 'api_key' not in saved and 'application_key' not in saved and saved['enabled'] is False
    assert not st['configured']


def test_a_broken_config_file_is_never_overwritten(source, fake):
    from timeseries.ambient import SourceError
    src, db, _c = source
    with open(src.config_path, 'w') as f:
        f.write('{"api_key": oops')
    st = src.status()
    assert st['config_error'] and 'valid JSON' in st['config_error'] and st['state'] == 'off'
    with pytest.raises(SourceError) as e:
        _connect(src)
    assert e.value.status == 409
    assert open(src.config_path).read() == '{"api_key": oops'


# ------------------------------------------------------------------ history
def _wait_backfill(src, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        b = src.status()['backfill']
        if b and not b['running']:
            return b
        time.sleep(0.02)
    raise AssertionError('history job never finished')


def test_history_pages_back_by_the_oldest_record(source, fake):
    src, db, _c = source
    src.clock = lambda: NOW_MS / 1000
    fake.history[MAC] = [reading(NOW_MS - i * 300_000, tempf=float(i)) for i in range(5 * 288)]   # 5 days
    _connect(src)
    src.poll_once()
    job = src.start_backfill(2)
    assert job['running'] and job['total'] == 2
    b = _wait_backfill(src)
    assert b['error'] is None and b['done'] == 2
    hist = [q for p, q, _h in fake.requests if p.startswith('/v1/devices/')]
    ends = [int(q['endDate']) for q in hist]
    assert ends == sorted(ends, reverse=True) and len(set(ends)) == len(ends)
    assert len(hist) == 3      # 288 + 288 records, then one past the 2-day mark
    rows = db.query_range('kalispell_pws_outdoor_temperature', 0, NOW_MS / 1000 + 1)
    times = [r['timestamp'] for r in rows]
    assert len(times) == len(set(times)) == 2 * 288 + 1     # every 5 min for 2 days, both ends
    assert min(times) == (NOW_MS - 2 * 86400_000) / 1000
    assert b['samples'] > 0


def test_thirty_minute_history_takes_fewer_requests(source, fake):
    src, db, _c = source
    src.clock = lambda: NOW_MS / 1000
    fake.history[MAC] = [reading(NOW_MS - i * 1_800_000) for i in range(48 * 10)]   # 10 days
    _connect(src)
    src.poll_once()
    src.start_backfill(7)
    b = _wait_backfill(src)
    assert b['error'] is None and b['done'] == 7
    hist = [q for p, q, _h in fake.requests if p.startswith('/v1/devices/')]
    assert len(hist) == 2      # 288 × 30 min = 6 days a request
    rows = db.query_range('kalispell_pws_outdoor_temperature', 0, NOW_MS / 1000 + 1)
    assert len(rows) == 7 * 48 + 1


def test_history_stops_where_the_station_began(source, fake):
    src, db, _c = source
    src.clock = lambda: NOW_MS / 1000
    fake.history[MAC] = [reading(NOW_MS - i * 300_000) for i in range(100)]
    _connect(src)
    src.poll_once()
    src.start_backfill(30)
    b = _wait_backfill(src)
    assert b['error'] is None and b['done'] == 30
    assert len([p for p, _q, _h in fake.requests if p.startswith('/v1/devices/')]) == 2


def test_history_retries_a_hiccup_and_reports_a_refusal(source, fake):
    src, db, _c = source
    src.clock = lambda: NOW_MS / 1000
    fake.history[MAC] = [reading(NOW_MS - i * 300_000) for i in range(3 * 288)]
    _connect(src)
    src.poll_once()
    fake.fail.append((500, {'error': 'unknown-error'}))
    src.start_backfill(1)
    b = _wait_backfill(src)
    assert b['error'] is None and b['samples'] > 0
    fake.fail.extend([(401, {'error': 'apiKey-invalid'})])
    src.start_backfill(1)
    b = _wait_backfill(src)
    assert b['error'] and 'API key' in b['error']
    _no_secrets(b['error'])


def test_history_refuses_bad_requests(source, fake):
    from timeseries.ambient import SourceError
    src, db, _c = source
    with pytest.raises(SourceError):
        src.start_backfill(3)                    # not connected
    _connect(src)
    for bad in (0, 366, True, '7', None, 2.5):
        with pytest.raises(SourceError):
            src.start_backfill(bad)
    with pytest.raises(SourceError) as e:
        src.start_backfill(3)                    # no station seen yet
    assert e.value.status == 409
    src.poll_once()
    gate = threading.Event()
    real = src._history_page
    src._history_page = lambda *a: (gate.wait(5), real(*a))[1]
    src.start_backfill(1)
    with pytest.raises(SourceError) as e:
        src.start_backfill(1)
    assert e.value.status == 409
    gate.set()
    _wait_backfill(src)


# ------------------------------------------------------------------ routes
def test_routes(source, fake):
    src, db, client = source
    r = client.get('/api/sources/ambient')
    assert r.status_code == 200 and r.get_json()['state'] == 'off'
    r = client.post('/api/sources/ambient/test', json={'application_key': APP, 'api_key': 'nope'})
    assert r.status_code == 400 and 'API key' in r.get_json()['error']
    r = client.post('/api/sources/ambient/test', json={'application_key': APP, 'api_key': API})
    assert r.status_code == 200
    assert r.get_json()['devices'][0]['mac'] == MAC and r.get_json()['devices'][0]['fields'] > 10
    assert not os.path.exists(src.config_path)          # testing saves nothing
    r = client.put('/api/sources/ambient', json={'application_key': APP, 'api_key': 'nope'})
    assert r.status_code == 400
    r = client.put('/api/sources/ambient', json={'application_key': APP, 'api_key': API})
    assert r.status_code == 200 and r.get_json()['configured']
    _no_secrets(r.get_data(as_text=True))
    src.poll_once()
    r = client.get('/api/sources/ambient')
    _no_secrets(r.get_data(as_text=True))
    assert r.get_json()['devices'][0]['node'] == 'Kalispell PWS'          # the station's own name
    r = client.post('/api/sources/ambient/backfill', json={'days': 1})
    assert r.status_code == 409 and 'Choose the readings' in r.get_json()['error']
    r = client.put('/api/sources/ambient', json={'devices': {MAC: {'fields': ['tempf']}}})
    assert r.status_code == 200 and r.get_json()['devices'][0]['setup']
    r = client.post('/api/sources/ambient/backfill', json={'days': 'lots'})
    assert r.status_code == 400
    r = client.post('/api/sources/ambient/backfill', json={'days': 1})
    assert r.status_code == 200 and r.get_json()['backfill']['total'] == 1
    _wait_backfill(src)
    r = client.put('/api/sources/ambient', data='nope', content_type='application/json')
    assert r.status_code == 400
    r = client.put('/api/sources/ambient', json={'enabled': False}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403
    assert json.load(open(src.config_path))['enabled'] is True
