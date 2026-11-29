"""Route-level tests for backend fixes (service control, CSRF guard, devices,
server config, stocks, weather)."""
import io
import json

import pytest


# --- Cross-site write guard -------------------------------------------------

def test_cross_site_post_is_refused(client):
    resp = client.post('/api/control/anything', json={'action': 'start'},
                       headers={'Sec-Fetch-Site': 'cross-site'})
    assert resp.status_code == 403
    assert resp.get_json()['success'] is False


@pytest.mark.parametrize('site', ['same-origin', 'same-site', 'none', None])
def test_same_origin_and_non_browser_posts_pass_guard(client, site):
    headers = {'Sec-Fetch-Site': site} if site else {}
    resp = client.post('/api/control/__no_such_service__', json={'action': 'start'},
                       headers=headers)
    # Reaches the route (unknown service), i.e. not blocked by the guard.
    assert resp.status_code == 400
    assert resp.get_json()['error'] == 'Invalid service'


def test_cross_site_get_is_allowed(client):
    resp = client.get('/api/services', headers={'Sec-Fetch-Site': 'cross-site'})
    assert resp.status_code == 200


# --- Service control --------------------------------------------------------

@pytest.fixture
def fake_service(monkeypatch):
    import routes.services_api as services_api
    calls = []

    def fake_control(name, action, on_start_callback=None, on_stop_callback=None):
        calls.append((name, action))
        return True, ''

    monkeypatch.setattr(services_api, 'get_service_config',
                        lambda sid: {'id': sid, 'service_name': f'{sid}.service'} if sid == 'svc' else None)
    monkeypatch.setattr(services_api, 'control_service', fake_control)
    return calls


@pytest.mark.parametrize('action', ['start', 'stop', 'restart'])
def test_control_accepts_start_stop_restart(client, fake_service, action):
    resp = client.post('/api/control/svc', json={'action': action})
    assert resp.status_code == 200
    assert resp.get_json() == {'success': True, 'error': ''}
    assert fake_service == [('svc.service', action)]


@pytest.mark.parametrize('body', [{'action': 'reload'}, {}, [], None])
def test_control_rejects_bad_bodies_with_400(client, fake_service, body):
    if body is None:
        resp = client.post('/api/control/svc', data='not json', content_type='text/plain')
    else:
        resp = client.post('/api/control/svc', json=body)
    assert resp.status_code == 400
    assert fake_service == []


def test_control_service_restart_runs_systemctl_and_start_callback(monkeypatch):
    import utils.service_utils as service_utils
    argv = []

    class Result:
        returncode = 0
        stderr = ''

    monkeypatch.setattr(service_utils, '_run', lambda cmd, **kw: argv.append(cmd) or Result())
    started = []
    ok, err = service_utils.control_service('foo.service', 'restart',
                                            on_start_callback=started.append)
    assert (ok, err) == (True, '')
    assert argv == [['sudo', 'systemctl', 'restart', 'foo.service']]
    assert started == ['foo.service']


def test_control_service_refuses_unknown_action(monkeypatch):
    import utils.service_utils as service_utils
    monkeypatch.setattr(service_utils, '_run', lambda *a, **k: pytest.fail('must not run'))
    ok, err = service_utils.control_service('foo.service', 'mask')
    assert ok is False and 'Invalid action' in err


# --- Top CPU processes ------------------------------------------------------

def test_top_processes_skip_own_ps_sampler():
    from utils.system_utils import _parse_top_processes
    me = 4242
    out = (
        f" 9001  {me} 100.0 ps\n"          # our sampler -> dropped
        "  777     1  55.5 Web Content\n"   # comm with a space
        "  888   500  12.0 ps\n"            # someone else's ps -> kept
        "  999     1   1.0 python3\n"
    )
    procs = _parse_top_processes(out, 5, me)
    assert [p['pid'] for p in procs] == [777, 888, 999]
    assert procs[0] == {'name': 'Web Content', 'pid': 777, 'cpu_percent': 55.5}


def test_top_processes_respects_n_after_filtering():
    from utils.system_utils import _parse_top_processes
    out = " 1 7 99.0 ps\n 2 1 5.0 a\n 3 1 4.0 b\n 4 1 3.0 c\n"
    assert [p['name'] for p in _parse_top_processes(out, 2, 7)] == ['a', 'b']


# --- Devices ----------------------------------------------------------------

RAW_ART = 'http://192.168.1.50:11000/Artwork?service=Tidal&id=1&followRedirects=1'


def test_split_client_status_hides_device_address():
    from utils.device_types import split_client_status
    client_copy, raw = split_client_status('living room', {'image': RAW_ART, 'title': 'x'})
    assert raw == RAW_ART
    assert client_copy['title'] == 'x'
    assert client_copy['image'].startswith('/api/device/living%20room/art?k=')
    assert '192.168' not in client_copy['image']
    # Same art -> same key; different art -> different key (frontend cache key).
    assert split_client_status('living room', {'image': RAW_ART})[0]['image'] == client_copy['image']
    assert split_client_status('living room', {'image': RAW_ART + 'x'})[0]['image'] != client_copy['image']
    assert split_client_status('d', {'image': None}) == ({'image': None}, None)


@pytest.mark.parametrize('value,expected', [
    (30, 30.0), ('42', 42.0), (12.5, 12.5),
    (True, None), ('abc', None), (None, None), (float('nan'), None), ([], None),
])
def test_parse_command_value(value, expected):
    from utils.device_types import parse_command_value
    assert parse_command_value(value) == expected


def test_relative_artwork_path_cannot_switch_host():
    from utils.bluos_utils import _normalize_image
    assert _normalize_image('@evil.example/x.jpg', 'player', 11000) == \
        'http://player:11000/@evil.example/x.jpg?followRedirects=1'
    assert _normalize_image('/Artwork?x=1', 'player', 11000) == \
        'http://player:11000/Artwork?x=1&followRedirects=1'


@pytest.fixture
def fake_device(monkeypatch):
    import routes.devices_api as devices_api
    import app_state
    commands = []
    monkeypatch.setattr(devices_api, 'get_device_config',
                        lambda did: {'id': did, 'type': 'bluos', 'host': 'h'} if did == 'dev' else None)
    monkeypatch.setattr(devices_api, 'run_command',
                        lambda dev, action, value: commands.append((action, value)) or True)
    monkeypatch.setattr(devices_api, 'get_status_for',
                        lambda dev: {'state': 'play', 'playing': True, 'image': RAW_ART})
    monkeypatch.setitem(app_state.device_status_cache, 'dev', {})
    monkeypatch.setitem(app_state.device_art_urls, 'dev', None)
    return commands


def test_device_command_returns_and_caches_address_free_status(client, fake_device):
    import app_state
    resp = client.post('/api/device/dev/command', json={'action': 'volume', 'value': '20'})
    assert resp.status_code == 200
    status = resp.get_json()['status']
    assert status['image'].startswith('/api/device/dev/art?k=')
    assert status['online'] is True
    assert fake_device == [('volume', 20.0)]
    assert app_state.device_status_cache['dev']['image'] == status['image']
    assert app_state.device_art_urls['dev'] == RAW_ART

    snapshot = client.get('/api/devices/status').get_json()
    assert '192.168' not in json.dumps(snapshot)


@pytest.mark.parametrize('value', ['loud', True, None])
def test_device_command_rejects_bad_values_with_400(client, fake_device, value):
    resp = client.post('/api/device/dev/command', json={'action': 'volume', 'value': value})
    assert resp.status_code == 400
    assert fake_device == []


@pytest.mark.parametrize('content_type,status', [
    ('image/jpeg', 200), ('image/png; charset=binary', 200),
    ('text/html', 502), ('application/javascript', 502),
])
def test_art_proxy_only_relays_images(client, fake_device, monkeypatch, content_type, status):
    import app_state
    import routes.devices_api as devices_api
    fetched = []
    monkeypatch.setitem(app_state.device_art_urls, 'dev', RAW_ART)
    monkeypatch.setattr(devices_api.bluos_utils, 'fetch_artwork',
                        lambda url: fetched.append(url) or (b'BYTES', content_type))
    resp = client.get('/api/device/dev/art?k=whatever')
    assert resp.status_code == status
    assert fetched == [RAW_ART]
    if status == 200:
        assert resp.data == b'BYTES'
        assert resp.headers['X-Content-Type-Options'] == 'nosniff'


def test_art_proxy_404_without_art(client, fake_device):
    assert client.get('/api/device/dev/art').status_code == 404


def test_fetch_artwork_rejects_non_http_and_oversize(monkeypatch):
    from utils import bluos_utils
    with pytest.raises(ValueError):
        bluos_utils.fetch_artwork('file:///etc/passwd')

    class Resp(io.BytesIO):
        headers = {'Content-Type': 'image/jpeg'}

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(bluos_utils.urllib.request, 'urlopen',
                        lambda req, timeout: Resp(b'x' * 11))
    with pytest.raises(ValueError):
        bluos_utils.fetch_artwork('http://h/a.jpg', max_bytes=10)
    assert bluos_utils.fetch_artwork('http://h/a.jpg', max_bytes=11) == (b'x' * 11, 'image/jpeg')


# --- Server config ----------------------------------------------------------

def test_server_config_update_is_all_or_nothing(client, monkeypatch):
    import app_state
    import routes.system_api as system_api
    saved = []
    monkeypatch.setattr(app_state, 'server_config', dict(app_state.SERVER_CONFIG_DEFAULTS))
    monkeypatch.setattr(system_api, 'save_server_config', saved.append)

    resp = client.post('/api/server_config',
                       json={'system_stats_interval': 5, 'service_status_interval': 9999})
    assert resp.status_code == 400
    assert app_state.server_config['system_stats_interval'] == 2.0  # untouched
    assert saved == []

    resp = client.post('/api/server_config', json={'system_stats_interval': True})
    assert resp.status_code == 400

    resp = client.post('/api/server_config',
                       json={'system_stats_interval': 5, 'internet_check_interval': 10})
    assert resp.get_json() == {'success': True,
                               'updated': {'system_stats_interval': 5.0, 'internet_check_interval': 10.0}}
    assert app_state.server_config['system_stats_interval'] == 5.0
    assert len(saved) == 1


# --- External APIs ----------------------------------------------------------

class _JsonResp(io.BytesIO):
    def __init__(self, payload):
        super().__init__(json.dumps(payload).encode())

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_stock_symbol_is_url_quoted(client, monkeypatch):
    import routes.external_api as external_api
    urls = []
    monkeypatch.setattr(external_api.urllib.request, 'urlopen',
                        lambda req, timeout: urls.append(req.full_url) or _JsonResp({'chart': {'result': []}}))
    resp = client.post('/api/stocks/daily-change',
                       json={'symbols': ['../../v1/x?evil=1#'], 'days': 7, 'max_points': None})
    assert resp.status_code == 200
    assert urls[0].startswith('https://query1.finance.yahoo.com/v8/finance/chart/..%2F..%2Fv1%2Fx%3Fevil%3D1%23?')


@pytest.mark.parametrize('body', [{'symbols': 'AAPL'}, {'symbols': ['A'], 'days': 'x'},
                                  {'symbols': ['A'], 'max_points': 0}])
def test_stock_rejects_bad_params(client, body):
    assert client.post('/api/stocks/daily-change', json=body).status_code == 400


J1 = {
    'current_condition': [{
        'temp_F': '50', 'FeelsLikeF': '47', 'humidity': '76', 'windspeedMiles': '7',
        'winddir16Point': 'SW', 'weatherCode': '113', 'weatherDesc': [{'value': 'Sunny'}],
        'observation_time': '02:46 PM',
    }],
    'nearest_area': [{'areaName': [{'value': 'Springfield'}], 'region': [{'value': 'Illinois'}],
                      'country': [{'value': 'United States of America'}]}],
    'weather': [
        {'date': '2026-11-29', 'maxtempF': '51', 'mintempF': '44',
         'astronomy': [{'sunrise': '07:41 AM', 'sunset': '03:56 PM'}],
         'hourly': [{'weatherCode': '113', 'weatherDesc': [{'value': 'Clear'}]}] * 4
                   + [{'weatherCode': '116', 'weatherDesc': [{'value': 'Partly cloudy'}]}]
                   + [{'weatherCode': '113', 'weatherDesc': [{'value': 'Clear'}]}] * 3},
        {'date': '2026-11-30', 'maxtempF': '48', 'mintempF': '40',
         'hourly': [{'weatherCode': '302', 'weatherDesc': [{'value': 'Moderate rain'}]}] * 8},
        {'date': '2026-12-01', 'maxtempF': '45.5', 'mintempF': '', 'hourly': []},
    ],
}


def test_weather_details_from_canned_j1():
    from routes.external_api import _weather_details
    d = _weather_details(J1)
    assert d == {
        'feels_like': 47.0, 'humidity': 76, 'wind_mph': 7.0, 'wind_dir': 'SW',
        'weather_code': 113,
        'is_day': None,  # no localObsDateTime: observation_time is UTC, not comparable
        'high': 51.0, 'low': 44.0,
        'forecast': [
            {'date': '2026-11-29', 'high': 51.0, 'low': 44.0, 'condition': 'Partly cloudy', 'weather_code': 116},
            {'date': '2026-11-30', 'high': 48.0, 'low': 40.0, 'condition': 'Moderate rain', 'weather_code': 302},
            {'date': '2026-12-01', 'high': 45.5, 'low': None, 'condition': None, 'weather_code': None},
        ],
    }


@pytest.mark.parametrize('local_obs,expected', [
    ('2026-11-29 02:46 PM', True), ('2026-11-29 05:10 PM', False), ('2026-11-29 06:00 AM', False),
    ('garbage', None),
])
def test_weather_is_day_from_local_observation(local_obs, expected):
    from routes.external_api import _weather_details
    payload = json.loads(json.dumps(J1))
    payload['current_condition'][0]['localObsDateTime'] = local_obs
    assert _weather_details(payload)['is_day'] is expected


def test_weather_details_tolerate_missing_sections():
    from routes.external_api import _weather_details
    d = _weather_details({'current_condition': [{}]})
    assert d['forecast'] == [] and d['high'] is None and d['is_day'] is None


def test_weather_route_keeps_old_keys_and_adds_new(client, monkeypatch):
    import routes.external_api as external_api
    monkeypatch.setattr(external_api.urllib.request, 'urlopen', lambda req, timeout: _JsonResp(J1))
    body = client.post('/api/weather', json={'location': 'Springfield'}).get_json()
    assert body['success'] is True
    assert body['temperature'] == 50.0 and body['condition'] == 'Sunny'
    assert body['location'] == 'Springfield, Illinois'
    assert body['feels_like'] == 47.0 and len(body['forecast']) == 3
