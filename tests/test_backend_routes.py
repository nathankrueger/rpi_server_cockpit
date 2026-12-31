"""Route-level tests for backend fixes (service control, CSRF guard, devices,
server config, stocks, weather)."""
import io
import json
from datetime import date, datetime, time, timedelta
from urllib.parse import parse_qs, urlsplit
from zoneinfo import ZoneInfo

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

    def fake_control(name, action, on_start_callback=None, on_stop_callback=None, user=False):
        assert user is False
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


def test_device_command_returns_and_caches_address_free_status(client, fake_device, monkeypatch):
    import app_state
    from utils.onlookers import Onlookers
    there = Onlookers()
    monkeypatch.setattr('routes.devices_api.onlookers', there)
    client.post('/api/device/dev/command', json={'action': 'volume', 'value': '20'})
    assert app_state.device_status_cache['dev'] == {}, 'nobody looks: nobody would keep it up to date'
    fake_device.clear()
    there.look()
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


class _Yahoo:
    """Yahoo's chart endpoint for one made-up symbol: a close a weekday (none on
    `closed`), dearer by 1 each time, stamped at the open like the real one."""

    def __init__(self, first, last, closed=(), tz='America/New_York'):
        self.tz, self.asked = tz, []
        self.closes, day, price = {}, first, 100.0
        while day <= last:
            if day.weekday() < 5 and day not in closed:
                self.closes[day] = price
                price += 1
            day += timedelta(days=1)

    def __call__(self, req, timeout):
        q = {k: v[0] for k, v in parse_qs(urlsplit(req.full_url).query).items()}
        self.asked.append(q['interval'])
        bars = []
        for day, close in self.closes.items():
            at = datetime.combine(day, time(9, 30), ZoneInfo(self.tz)).timestamp()
            if q['interval'] == '1d':
                bars.append((at, close))
            else:   # three a day: the last one isn't quite the official close
                bars += [(at, close - 0.5), (at + 3600, None), (at + 7200, close - 0.1)]
        bars = [b for b in bars if int(q['period1']) <= b[0] <= int(q['period2'])]
        return _JsonResp({'chart': {'result': [{
            'meta': {'exchangeTimezoneName': self.tz}, 'timestamp': [int(t) for t, _ in bars],
            'indicators': {'quote': [{'close': [c for _, c in bars]}]}}]}})


@pytest.fixture
def yahoo(client, monkeypatch):
    """ask(now, body, closed) -> (the symbol's answer, its fake Yahoo)."""
    import routes.external_api as external_api

    def ask(now, body, first=date(2015, 1, 1), closed=()):
        now = datetime.fromisoformat(now).replace(tzinfo=ZoneInfo('America/New_York'))

        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return now.astimezone(tz)
        # The latest close: today's once the market has opened
        last = now.date() if now.time() >= time(9, 30) else now.date() - timedelta(days=1)
        fake = _Yahoo(first, last, closed)
        monkeypatch.setattr(external_api, 'datetime', Clock)
        monkeypatch.setattr(external_api.urllib.request, 'urlopen', fake)
        resp = client.post('/api/stocks/daily-change', json=dict({'symbols': ['X']}, **body))
        assert resp.status_code == 200
        return resp.get_json()['data']['X'], fake
    return ask


@pytest.mark.parametrize('key, start, intervals', [
    ('1w', '2026-12-23', ['1d', '5m']), ('1m', '2026-11-30', ['1d', '1h']), ('6m', '2026-06-30', ['1d']),
    ('1y', '2025-12-30', ['1d']), ('5y', '2021-12-30', ['1d']), ('10y', '2016-12-30', ['1d'])])
def test_stock_range_is_from_the_close_on_the_calendar_date(yahoo, key, start, intervals):
    """As stock apps count it: 6M on Dec 30 is since the close on Jun 30 (it was
    182 days to the hour, so the start moved on at each morning's open)."""
    got, fake = yahoo('2026-12-30 18:00', {'range': key})
    base = fake.closes[date.fromisoformat(start)]
    latest = fake.closes[date(2026, 12, 30)] - (0.1 if len(intervals) > 1 else 0)
    assert got['base_date'] == start and got['base_price'] == base
    assert got['cumulative_return'][0] == 0
    assert got['cumulative_return'][-1] == pytest.approx((latest / base - 1) * 100, abs=1e-3)
    assert fake.asked == intervals
    assert len(got['indices']) == len(got['date_labels']) == len(got['cumulative_return']) == got['displayed_points']


def test_stock_range_holds_still_while_the_market_is_shut(yahoo):
    """Same price, same figure: after the close, at night, over the weekend."""
    seen = [yahoo(now, {'range': '6m'})[0] for now in
            ('2026-12-18 16:30', '2026-12-18 23:59', '2026-12-19 12:00', '2026-12-20 20:00', '2026-12-21 09:00')]
    assert {g['base_date'] for g in seen} == {'2026-06-18'}
    assert len({g['cumulative_return'][-1] for g in seen}) == 1
    assert yahoo('2026-12-21 09:30', {'range': '6m'})[0]['base_date'] == '2026-06-19'  # Jun 21 is a Sunday


def test_stock_range_starts_before_a_day_the_market_was_shut(yahoo):
    shut = {date(2026, 11, 26), date(2026, 12, 25)}
    got, _ = yahoo('2026-12-26 12:00', {'range': '1m'}, closed=shut)     # to Thu Dec 24
    assert got['base_date'] == '2026-11-24'
    got, _ = yahoo('2027-01-01 12:00', {'range': '1w'}, closed=shut | {date(2027, 1, 1)})  # to Thu Dec 31
    assert got['base_date'] == '2026-12-24'
    assert got['date_labels'][:2] == ['12/24', '12/28']     # its close, then the next day's prices


def test_stock_younger_than_the_range_starts_at_its_first_close(yahoo):
    got, _ = yahoo('2026-12-30 18:00', {'range': '5y'}, first=date(2026, 3, 2))
    assert got['base_date'] == '2026-03-02' and got['cumulative_return'][0] == 0


def test_stock_days_still_work_for_a_page_loaded_before(yahoo):
    assert yahoo('2026-12-30 18:00', {'days': 182})[0]['base_date'] == '2026-07-01'
    assert yahoo('2026-12-30 18:00', {'days': 0}, first=date(2024, 1, 2))[0]['base_date'] == '2024-01-02'
    got, _ = yahoo('2026-12-30 18:00', {'range': '1y', 'max_points': 50})
    assert got['displayed_points'] == 50 and got['raw_points'] > 200 and got['cumulative_return'][0] == 0


def test_months_before_clamps_to_a_shorter_month():
    from routes.external_api import months_before
    assert months_before(date(2026, 8, 31), 6) == date(2026, 2, 28)
    assert months_before(date(2028, 8, 31), 6) == date(2028, 2, 29)
    assert months_before(date(2028, 2, 29), 12) == date(2027, 2, 28)
    assert months_before(date(2026, 1, 15), 1) == date(2025, 12, 15)
    assert months_before(date(2026, 12, 30), 120) == date(2016, 12, 30)


@pytest.mark.parametrize('body', [{'symbols': 'AAPL'}, {'symbols': ['A'], 'days': 'x'},
                                  {'symbols': ['A'], 'max_points': 0}, {'symbols': ['A'], 'range': '2w'},
                                  {'symbols': ['A'], 'range': ['6m']}])
def test_stock_rejects_bad_params(client, body):
    assert client.post('/api/stocks/daily-change', json=body).status_code == 400
