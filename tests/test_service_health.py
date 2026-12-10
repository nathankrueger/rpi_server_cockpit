"""
Service health (`health_url`): a unit systemd reports as running, but whose own
health check says it isn't doing its job, shows as degraded.

  * normalize / fetch_health / evaluate (utils/service_health.py) against a real
    local HTTP server: the contract, unsupported endpoints, unreachable checks
    and the start-up grace period.
  * The real dashboard (index.html) and Monitor (monitor.html) in headless
    Chromium with a degraded service in /api/status: amber tile, the problem in
    place of "Running", section summary, header chip, tab title, details
    subtitle, group card, Monitor's services glance.
"""
import http.server
import json
import socket
import threading
import time

import pytest

from utils import service_health as sh
from tests.test_layout import CHROMIUM, FIXTURES, _render_dashboard
from tests.test_sortable import _assert_all, _render, _run

NOW = 1_800_000_000.0


# ------------------------------------------------------------------ normalize
def test_normalize_valid():
    h = sh.normalize({'ok': False, 'summary': '  Radio\n disconnected ', 'since': NOW - 60,
                      'detail': 'No  FT232H\tfound', 'radio': {'connected': False}}, NOW)
    assert h == {'ok': False, 'summary': 'Radio disconnected', 'since': NOW - 60, 'checked': NOW,
                 'detail': 'No FT232H found'}


@pytest.mark.parametrize('payload', [None, [], 'ok', {'ok': 'yes'}, {'ok': 1}, {'summary': 'x', 'ok': 0}])
def test_normalize_rejects_off_contract(payload):
    assert sh.normalize(payload, NOW) is None


def test_normalize_unknown_and_missing_fields():
    assert sh.normalize({'ok': None}, NOW) == {'ok': None, 'summary': '', 'since': None, 'checked': NOW}
    assert sh.normalize({}, NOW)['ok'] is None  # no "ok" at all reads as unknown


@pytest.mark.parametrize('since', [True, '1700000000', -5, 0, NOW + 3600])
def test_normalize_drops_nonsense_since(since):
    assert sh.normalize({'ok': False, 'since': since}, NOW)['since'] is None


def test_normalize_clamps_small_clock_skew_and_caps_text():
    h = sh.normalize({'ok': False, 'summary': 'x' * 500, 'detail': 'y' * 5000, 'since': NOW + 100}, NOW)
    assert h['since'] == NOW  # a few seconds ahead: clamped, not "for -1m"
    assert len(h['summary']) == sh.MAX_SUMMARY and len(h['detail']) == sh.MAX_DETAIL


# ------------------------------------------------------------------ fetch_health
class _Handler(http.server.BaseHTTPRequestHandler):
    routes = {}

    def do_GET(self):
        status, body = self.routes.get(self.path, (404, b'{"error": "not found"}'))
        if status == 'hang':
            time.sleep(2)
            status, body = 200, b'{"ok": true}'
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass  # the client gave up (timeout / size cap), as intended

    def log_message(self, *a):
        pass


@pytest.fixture(scope='module')
def server():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Handler)
    _Handler.routes = {
        '/ok': (200, json.dumps({'ok': False, 'summary': 'Radio disconnected', 'since': 1}).encode()),
        '/gone': (404, b'{}'),
        '/method': (405, b''),
        '/boom': (500, b'{"error": "x"}'),
        '/garbage': (200, b'<html>not json</html>'),
        '/huge': (200, b'{"ok": true, "pad": "' + b'x' * (sh.MAX_BODY + 10) + b'"}'),
        '/slow': ('hang', b''),
    }
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()


def _closed_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def test_fetch_health(server):
    assert sh.fetch_health(server + '/ok') == ('ok', {'ok': False, 'summary': 'Radio disconnected', 'since': 1})
    assert sh.fetch_health(server + '/gone') == ('unsupported', None)
    assert sh.fetch_health(server + '/method') == ('unsupported', None)
    assert sh.fetch_health(server + '/boom') == ('unreachable', 'HTTP 500')
    assert sh.fetch_health(server + '/garbage')[0] == 'unreachable'
    assert sh.fetch_health(server + '/huge') == ('unreachable', 'response too large')
    assert sh.fetch_health(f'http://127.0.0.1:{_closed_port()}/api/health')[0] == 'unreachable'
    t0 = time.monotonic()
    assert sh.fetch_health(server + '/slow', timeout=0.3)[0] == 'unreachable'
    assert time.monotonic() - t0 < 1.5


# ------------------------------------------------------------------ evaluate
SVC = [{'id': 'gateway', 'health_url': 'http://x/api/health'}, {'id': 'plain'}]


def _fetcher(result):
    calls = []

    def fetch(url):
        calls.append(url)
        return result
    fetch.calls = calls
    return fetch


def test_evaluate_passes_health_through_and_skips_services_without_url():
    fetch = _fetcher(('ok', {'ok': False, 'summary': 'Radio disconnected', 'since': NOW - 10}))
    units = {'gateway': {'running': True, 'since': NOW - 1000}, 'plain': {'running': True}}
    out = sh.evaluate(SVC, units, NOW, {}, fetch=fetch)
    assert out == {'gateway': {'ok': False, 'summary': 'Radio disconnected', 'since': NOW - 10, 'checked': NOW}}
    assert fetch.calls == ['http://x/api/health']


def test_evaluate_ignores_stopped_units_and_forgets_their_failures():
    fetch = _fetcher(('unreachable', 'refused'))
    first_failure = {'gateway': NOW - 500}
    assert sh.evaluate(SVC, {'gateway': {'running': False}}, NOW, first_failure, fetch=fetch) == {}
    assert sh.evaluate(SVC, {}, NOW, first_failure, fetch=fetch) == {}
    assert fetch.calls == [] and first_failure == {}


def test_evaluate_unsupported_endpoint_shows_nothing():
    first_failure = {'gateway': NOW - 500}
    out = sh.evaluate(SVC, {'gateway': {'running': True, 'since': NOW - 1000}}, NOW, first_failure,
                      fetch=_fetcher(('unsupported', None)))
    assert out == {} and first_failure == {}


def test_evaluate_unreachable_after_grace_keeps_first_failure_as_since():
    units = {'gateway': {'running': True, 'since': NOW - 30}}
    first_failure = {}
    fetch = _fetcher(('unreachable', 'Connection refused'))
    # Just started: may not be listening yet
    assert sh.evaluate(SVC, units, NOW, first_failure, fetch=fetch) == {}
    assert first_failure == {}
    later = NOW + sh.HEALTH_GRACE_S
    out = sh.evaluate(SVC, units, later, first_failure, fetch=fetch)
    assert out['gateway']['ok'] is False
    assert out['gateway']['summary'] == sh.UNREACHABLE_SUMMARY
    assert out['gateway']['since'] == later and out['gateway']['detail'] == 'Connection refused'
    # Still failing a pass later: `since` is when the run of failures began
    out = sh.evaluate(SVC, units, later + 10, first_failure, fetch=fetch)
    assert out['gateway']['since'] == later and out['gateway']['checked'] == later + 10
    # Recovers: the failure run is forgotten
    sh.evaluate(SVC, units, later + 20, first_failure, fetch=_fetcher(('ok', {'ok': True})))
    assert first_failure == {}


def test_evaluate_unknown_uptime_is_not_given_grace():
    out = sh.evaluate(SVC, {'gateway': {'running': True}}, NOW, {}, fetch=_fetcher(('unreachable', 'x')))
    assert out['gateway']['summary'] == sh.UNREACHABLE_SUMMARY


def test_evaluate_off_contract_body_counts_as_unreachable():
    out = sh.evaluate(SVC, {'gateway': {'running': True, 'since': NOW - 1000}}, NOW, {},
                      fetch=_fetcher(('ok', {'ok': 'sure'})))
    assert out['gateway']['summary'] == sh.UNREACHABLE_SUMMARY
    assert out['gateway']['detail'] == 'invalid health response'


def test_shipped_gateway_config_has_a_local_health_url():
    """The base config's gateway points at the gateway's own /api/health on this box."""
    import pathlib
    cfg = json.loads((pathlib.Path(__file__).resolve().parent.parent / 'config' / 'service_config.json').read_text())
    gw = next(s for s in cfg['services'] if s['id'] == 'gateway')
    assert gw['health_url'] == 'http://localhost:5001/api/health'


# ------------------------------------------------------------------ dashboard UI
def _degraded_fixtures():
    fixtures = json.loads(json.dumps(FIXTURES))
    since = time.time() - (3 * 86400 + 4 * 3600 + 120)
    fixtures['/api/status']['beta']['health'] = {
        'ok': False, 'summary': 'Radio disconnected', 'since': since, 'checked': time.time(),
        'detail': 'FT232H not found'}
    # A healthy check, and a degraded group member that is also counted in its card
    fixtures['/api/status']['alpha']['health'] = {'ok': True, 'summary': 'Radio connected', 'since': None}
    fixtures['/api/status']['m3']['health'] = {'ok': False, 'summary': 'Not answering its health check',
                                               'since': time.time() - 300}
    # Stopped units never show health, even if a stale entry slipped through
    fixtures['/api/status']['m2']['health'] = {'ok': False, 'summary': 'Stale'}
    return fixtures


DASHBOARD_TEST = r"""
const grid = document.getElementById('services-grid');
for (let i = 0; i < 40 && !document.getElementById('beta-status'); i++) await wait(50);
await wait(200);
const cls = id => (document.getElementById(id) || {}).className || '';
const text = id => (document.getElementById(id) || {}).textContent || '';

check('degraded tile shows the problem and how long, in place of Running',
  /^Radio disconnected for 3d 4h · 2(\.0)? MB/.test(text('beta-status')), text('beta-status'));
check('degraded status line is amber', cls('beta-status').includes('is-warn'), cls('beta-status'));
check('degraded dot is warn', cls('beta-indicator') === 'dot warn', cls('beta-indicator'));
check('degraded icon chip is warn, not ok', cls('beta-chip').includes('warn') && !/\bok\b/.test(cls('beta-chip')), cls('beta-chip'));
const tip = document.getElementById('beta-status').title;
check('tooltip carries the problem start and its detail', tip.startsWith('Radio disconnected since ') && tip.includes('FT232H not found'), tip);

check('a healthy check reads as Running', text('alpha-status').startsWith('Running') && cls('alpha-indicator') === 'dot ok'
  && !cls('alpha-status').includes('is-warn'), text('alpha-status'));
check('a stopped unit ignores health', text('m2-status') === 'Stopped' && cls('m2-indicator') === 'dot bad', text('m2-status'));

check('section summary counts degraded', text('services-summary') === '5 of 6 running · 1 stopped · 2 degraded', text('services-summary'));
const chip = document.getElementById('health-services');
check('header chip is warn and lists the degraded services', chip.className.includes('warn')
  && chip.title.includes('Beta: Radio disconnected for 3d 4h') && chip.title.includes('Media Three: Not answering'), chip.title);
check('tab title counts down and degraded', document.title.startsWith('⚠ 1 down, 2 degraded · Dashboard'), document.title);

const media = grid.querySelector('.group-card[data-group-kind="services"]');
check('group card counts its degraded member', media && media.classList.contains('has-down')
  && /2\/3 running · 1 degraded/.test(media.textContent), media && media.textContent);
const m3row = document.getElementById('m3-chip');
check('degraded row icon is warn', m3row && m3row.classList.contains('warn'), m3row && m3row.className);

// The service recovers: everything returns to normal
const st = JSON.parse(JSON.stringify(FIX['/api/status']));
delete st.beta.health; delete st.m3.health;
handleServiceStatusUpdate(st);
check('recovered tile reads Running again', text('beta-status').startsWith('Running') && cls('beta-indicator') === 'dot ok'
  && !cls('beta-status').includes('is-warn') && !cls('beta-chip').includes('warn'), text('beta-status'));
check('recovered summary drops degraded', text('services-summary') === '5 of 6 running · 1 stopped', text('services-summary'));
check('recovered title', document.title.startsWith('⚠ 1 down · Dashboard'), document.title);

// Nothing down, one degraded: the chip says so rather than an amber "6/6 services"
st.m2.running = true; delete st.m2.health; st.beta.health = {ok: false, summary: 'Radio disconnected', since: null};
handleServiceStatusUpdate(st);
check('all running but one degraded', text('services-summary') === 'All 6 running · 1 degraded'
  && chip.className.includes('warn') && chip.textContent.trim() === '1 service degraded'
  && text('beta-status').startsWith('Radio disconnected ·'), [text('services-summary'), chip.textContent, text('beta-status')]);

openDetails('svc', 'beta');
await wait(50);
check('details subtitle names the problem', text('modal-subtitle').includes('Radio disconnected'), text('modal-subtitle'));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_dashboard_shows_degraded_service(tmp_path):
    fixtures = _degraded_fixtures()
    test_js = 'const FIX = ' + json.dumps(fixtures) + ';\n' + DASHBOARD_TEST
    page = _render_dashboard(tmp_path, test_js, fixtures=fixtures)
    _assert_all(_run(page, 1440, 3000))


MONITOR_SEED = r"""
const baseFetch = window.fetch;
window.fetch = function (url, opts) {
  if (String(url).endsWith('/api/status')) return ok({
    a: {running: true, since: now - 3600, health: {ok: false, summary: 'Radio disconnected', since: now - 7200}},
    b: {running: false}, internet: true});
  return baseFetch(url, opts);
};
"""

MONITOR_TEST = r"""
const box = document.getElementById('service-indicators');
for (let i = 0; i < 40 && !box.querySelector('.glance-item'); i++) await wait(50);
const a = box.querySelector('[data-id="a"]');
check('degraded glance item is amber', a.classList.contains('is-warn') && !a.classList.contains('is-down')
  && a.querySelector('.dot').className === 'dot warn', a.className);
check('glance title names the problem', a.title === 'Alpha: running · Radio disconnected for 2h 0m · up 1h 0m', a.title);
const summary = document.getElementById('services-glance-summary');
check('glance summary counts degraded', summary.textContent === '1/2 running · 1 degraded' && summary.classList.contains('is-warn'),
  summary.textContent);
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_monitor_glance_shows_degraded_service(tmp_path):
    page = _render('monitor.html', MONITOR_SEED, MONITOR_TEST, tmp_path)
    _assert_all(_run(page, 1240, 1600))
