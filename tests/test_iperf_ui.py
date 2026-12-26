"""
The Speed test page (templates/iperf.html, static/iperf.js) and the ways to it.

The real page in headless Chromium, on a desktop and a phone, fed by the real
backend's own answers (iperf.nodes / iperf.runner on the made-up machines of
test_iperf.py) and a fake socket. See CLAUDE.md on why not the live app.
"""
import json
import re
import shutil

import jinja2
import pytest

from tests.test_iperf import MACHINES, WSL, Bench, World, client_says, ts_status
from tests.test_layout import FIXTURES, _render_dashboard
from tests.test_sortable import HELPERS, ROOT, STATIC, _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
pytestmark = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

STUB = """
<script>
(function () {
  window.__state = %(state)s;       // what the server knows
  window.__calls = [];
  const answers = {
    'GET /api/iperf': () => window.__state,
    'POST /api/iperf/look': () => ({nodes: __state.nodes, looking: __state.looking}),
    'POST /api/iperf/cancel': () => ({cancelled: true}),
    'DELETE /api/iperf/history': () => { __state.history = []; return {history: []}; },
    'POST /api/iperf/run': () => window.__run(),
    'GET /api/ui_state': () => ({revision: 0, values: {}, updated: {}}),
    'GET /api/timeseries/renames': () => ({renames: [], seq: 0}),
  };
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '').split('?')[0], method = (opts && opts.method) || 'GET';
    if (path.startsWith('/api/iperf') && method !== 'GET') __calls.push({method, path: decodeURIComponent(path), body: opts.body ? JSON.parse(opts.body) : null});
    const f = path.endsWith('/login') ? answers['POST /api/iperf/look'] : answers[method + ' ' + path];
    if (!f) return Promise.reject(new TypeError('offline harness: ' + method + ' ' + path));
    const body = JSON.parse(JSON.stringify(f())), status = body && body.__status || 200;
    return Promise.resolve({ok: status < 400, status: status, statusText: '', json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  };
  const handlers = {};
  const fake = {connected: true, disconnected: false, on(ev, fn) { (handlers[ev] = handlers[ev] || []).push(fn); return fake; },
    emit() { return fake; }, connect() { return fake; }};
  window.io = () => fake;
  window.__emit = (ev, data) => {
    if (ev === 'iperf_run') __state.run = data; else if (ev === 'iperf_nodes') Object.assign(__state, data);
    (handlers[ev] || []).forEach(fn => fn(JSON.parse(JSON.stringify(data))));
  };
  %(seed)s
})();
</script>
"""

PAGE_HELPERS = r"""
const $ = id => document.getElementById(id);
const text = id => $(id).textContent.trim();
const all = sel => Array.from(document.querySelectorAll(sel));
const checked = () => all('.iperf-adapter[aria-checked=true]').map(b => b.dataset.adapter).join();
const pick = (side, id) => { $('iperf-' + side).value = id; $('iperf-' + side).dispatchEvent(new Event('change')); };
const option = (name, value) => document.querySelector(`[data-option=${name}] [data-value="${value}"]`);
const last = () => __calls[__calls.length - 1];
const top = id => Math.round($(id).getBoundingClientRect().top + scrollY);
const fits = () => document.documentElement.scrollWidth <= innerWidth;
"""


def render(tmp_path, state, test_js, seed=''):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('iperf.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(), url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    html = re.sub(r'<script[^>]*socket\.io\.min\.js[^>]*></script>', '', html)
    html = html.replace('<head>', '<head>' + STUB % {'state': json.dumps(state), 'seed': seed} + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {PAGE_HELPERS} {test_js} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 1200));</script></body>', 1)
    page = tmp_path / 'iperf.html'
    page.write_text(html)
    return page


@pytest.fixture
def world(tmp_path):
    """This Pi, two machines, one on Tailscale that refuses the login."""
    d = tmp_path / 'server'
    d.mkdir()
    w = World(d, [{**MACHINES[0], 'display_name': '<b>Garage</b> Pi'}, MACHINES[1]], ts_status({'name': 'cabin', 'ip': '100.64.0.20'}))
    w.answers['100.64.0.20'] = (255, 'me@100.64.0.20: Permission denied (publickey).')
    return w


def state_of(world, run=None):
    return {'nodes': world.nodes.public(), 'looking': False, 'run': run, 'history': world.store.history()}


WIDTHS = pytest.mark.parametrize('width', [1280, 500], ids=['desktop', 'phone'])

SETUP_TEST = r"""
const phone = innerWidth < 760;
check('the first ready machine is the server', $('iperf-client').value === 'local' && $('iperf-server').value === 'rm:pi');
check('names are text, not HTML', $('iperf-server').selectedOptions[0].textContent === '<b>Garage</b> Pi' && !document.querySelector('.iperf-arena b b'));
check('the adapters traffic would use', checked() === 'wlan1,wlan1', checked());
check('says what each adapter is', /USB WiFi adapter.*wlan1.*MediaTek MT7921U.*WiFi 6 · 5 GHz · 80 MHz · −52 dBm · 961 Mbps link · USB 3 \(5 Gbps\)/.test(
  $('iperf-server-end').textContent), $('iperf-server-end').textContent);
check('and how each sends', /Congestion controlCUBICQueue disciplinenoqueueAddress192\.168\.1\.113iperf33\.12/.test($('iperf-server-end').textContent));
check('three of four ready', text('iperf-count') === '3 of 4 machines ready', text('iperf-count'));
check('ready to start', !$('iperf-go').disabled && text('iperf-why') === '');
check('no sideways scroll', fits(), document.documentElement.scrollWidth);
check('phone: the dial before the details; desktop: between the machines', phone
  ? top('iperf-dial') < top('iperf-client-end') && top('iperf-client-end') < top('iperf-server-end')
  : $('iperf-client-end').getBoundingClientRect().right < $('iperf-dial').getBoundingClientRect().left
    && $('iperf-dial').getBoundingClientRect().right < $('iperf-server-end').getBoundingClientRect().left);
// the needle rests at 135 degrees, on 0, whose number stands clear of it
const zero = all('.dial-ticks text')[0], angle = Math.atan2(zero.getAttribute('y') - 150, zero.getAttribute('x') - 150) * 180 / Math.PI;
check('dial marks', zero.textContent === '0' && all('.dial-ticks text').pop().textContent === '250');
check('the resting needle leaves the 0 readable', $('iperf-dial').style.getPropertyValue('--needle') === '135deg' && Math.abs(angle - 135) > 8, angle);

// one side's adapter decides what the other can use
document.querySelector('#iperf-server-end [data-adapter=wlan0]').click();
check('another adapter on one network: the other side stays', checked() === 'wlan1,wlan0', checked());
document.querySelector('#iperf-client-end [data-adapter=tailscale0]').click();
check('Tailscale takes both', checked() === 'tailscale0,tailscale0', checked());

pick('client', 'rm:mini');
check('another client starts from what suits it', checked().split(',')[1] === 'tailscale0' || checked() === 'wlx020000000130,wlan1', checked());
check('BBR only where the senders have it', !option('congestion', 'bbr') && !!option('congestion', 'cubic'));
option('direction', 'up').click();
check('only the mini sends now', !!option('congestion', 'bbr'));
option('congestion', 'bbr').click();
option('seconds', '20').click(); option('streams', '4').click();
check('one tile per direction, and the ping', all('.iperf-tile').length === 2);
option('direction', 'both').click();
check('an option that stopped fitting goes back', option('congestion', '').getAttribute('aria-pressed') === 'true');
pick('client', 'rm:pi');
check('the other side’s machine: they swap', $('iperf-client').value === 'rm:pi' && $('iperf-server').value === 'rm:mini');
$('iperf-swap').click();
check('and back', $('iperf-client').value === 'rm:mini' && $('iperf-server').value === 'rm:pi');

window.__run = () => ({__status: 409, error: 'A test is already running.'});
$('iperf-go').click(); await wait(50);
check('asks for exactly that', JSON.stringify(last()) === JSON.stringify({method: 'POST', path: '/api/iperf/run', body: {client: 'rm:mini', server: 'rm:pi',
  client_adapter: checked().split(',')[0], server_adapter: checked().split(',')[1], direction: 'both', seconds: 20, streams: 4, congestion: null}}), last());
check('a refusal says why and can be tried again', document.body.textContent.includes('A test is already running.') && !$('iperf-go').disabled);
check('kept for next time', JSON.parse(localStorage.getItem('cockpit.iperf.setup')).seconds === 20);
"""


@WIDTHS
def test_choosing(tmp_path, world, width):
    world.look()
    _assert_all(_run(render(tmp_path, state_of(world), SETUP_TEST), width, 1000))


RUN_TEST = r"""
const STEPS = %(steps)s;
await wait(100);
const chart = top('iperf-chart'), arena = document.querySelector('.iperf-arena').offsetHeight, opts = top('iperf-congestion');
let moved = [], swapped = 0;
const watch = new MutationObserver(ms => ms.forEach(m => m.removedNodes.forEach(n => { if (n.nodeType === 1) swapped++; })));
window.__run = () => STEPS[0];
$('iperf-go').click(); await wait(20);
check('says what it is waiting for', text('iperf-caption') === 'Signing in to <b>Garage</b> Pi…', text('iperf-caption'));
check('pickers, adapters and options are fixed during a test', $('iperf-client').disabled && $('iperf-swap').disabled
  && all('.iperf-adapter').every(b => b.disabled) && all('.iperf-options button').every(b => b.disabled));
check('Start became Stop', text('iperf-go') === 'Stop' && !$('iperf-go').disabled);
let peak = 0, mid = null, shrank = false, bars = [];
for (const run of STEPS) {
  __emit('iperf_run', run); await frame();
  const n = all('#iperf-chart i[data-v]').length, max = Number(all('.dial-ticks text').pop().textContent);
  bars.push(n);
  if (max < peak) shrank = true;
  peak = Math.max(peak, max);
  if (top('iperf-chart') !== chart || document.querySelector('.iperf-arena').offsetHeight !== arena) moved.push([run.state, n, top('iperf-chart') - chart, document.querySelector('.iperf-arena').offsetHeight - arena]);
  if (run.phases[0].samples.length === 5 && !mid) {
    mid = {n: text('iperf-number'), caption: text('iperf-caption'), flow: document.querySelector('.iperf-arena').dataset.flow, dir: $('iperf-dial').dataset.dir,
           up: +$('iperf-dial').style.getPropertyValue('--up'), needle: $('iperf-dial').style.getPropertyValue('--needle'), max};
    watch.observe(document.querySelector('.iperf-lower'), {childList: true, subtree: true});
  }
  if (run.phases[1].samples.length === 5) watch.disconnect();
}
check('live: the dial has the latest number', mid && mid.n === '234' && mid.caption === 'here → <b>Garage</b> Pi' && mid.flow === 'up' && mid.dir === 'up', mid);
check('its arc and needle agree', Math.abs(mid.up - 234 / mid.max) < 1e-6 && Math.abs(parseFloat(mid.needle) - (135 + 270 * 234 / mid.max)) < 0.01, mid);
check('a bar per half second', bars.every((n, i) => !i || n >= bars[i - 1]) && bars[bars.length - 1] === 20, bars);
check('bars and tiles are patched, never rebuilt', swapped === 0, swapped);
check('nothing on the page moves', !moved.length, moved);
check('the dial’s scale only grows during a test', !shrank && peak === 500, peak);
check('done', text('iperf-go') === 'Start' && text('iperf-caption') === '<b>Garage</b> Pi → here, average' && text('iperf-number') === '280', text('iperf-caption'));
const tiles = all('.iperf-tile').map(t => t.textContent);
check('up', /236Mbps/.test(tiles[0]) && /CUBIC · 7 resent · 12 ms under load/.test(tiles[0]), tiles);
check('down', /280Mbps/.test(tiles[1]) && /4\.0ms.*5 s each way/.test(tiles[2]), tiles);
check('each direction has its color', getComputedStyle(document.querySelector('.iperf-tile[data-dir=up] .iperf-swatch')).backgroundColor
  !== getComputedStyle(document.querySelector('.iperf-tile[data-dir=down] .iperf-swatch')).backgroundColor);
check('one access point: says why it is half', /over the air twice/.test(text('iperf-notes')));
check('kept, and on show', all('.iperf-past[aria-pressed=true]').length === 1 && /USB WiFi · CUBIC/.test(text('iperf-history')), text('iperf-history'));
check('no sideways scroll', fits());

// the value under the pointer is read out in the head, not over the bars
const bar = all('#iperf-chart i[data-v]')[3], c = center(bar);
ptr('pointermove', bar, c.x, c.y);
check('reads a bar', text('iperf-at') === '2.0 s · 233 Mbps', text('iperf-at'));
$('iperf-chart').dispatchEvent(new PointerEvent('pointerleave'));
check('and lets go', !/233/.test(text('iperf-at')) && !document.querySelector('.is-at'));

// a failed one
const bad = JSON.parse(JSON.stringify(STEPS[0]));
Object.assign(bad, {id: 'bad', state: 'failed', message: null, error: 'here couldn’t reach it on port 5201.'});
__emit('iperf_run', bad); await frame();
check('a failure says why', text('iperf-caption') === bad.error && $('iperf-caption').classList.contains('is-bad') && text('iperf-go') === 'Start');
check('and isn’t kept', all('.iperf-past').length === 1);

// Clear asks first
$('iperf-clear').click(); await wait(300);
check('clearing asks', !__calls.some(c => c.method === 'DELETE'));
all('.modal button').find(b => b.textContent.trim() === 'Clear' && b.offsetParent).click(); await wait(300);
check('cleared', last().method === 'DELETE' && !all('.iperf-past').length && $('iperf-clear').hidden);
"""


def frames(first, done):
    """The states the server sends during a test: one per half second of data."""
    out = [first]
    for i, p in enumerate(done['phases']):
        for n in range(len(p['samples']) + 1):
            run = json.loads(json.dumps(done))
            run.update(state='running', message=None, finished_at=None)
            for j, q in enumerate(run['phases']):
                if j > i:
                    q.update(state='waiting', samples=[], mbps=None, retransmits=None, ping_loaded=None)
                elif j == i:
                    q.update(state='running', samples=q['samples'][:n], mbps=None, retransmits=None)
            out.append(run)
    return out + [done]


@WIDTHS
def test_a_test_live(tmp_path, world, width):
    bench = Bench(world)
    bench.go()
    steps = frames(bench.seen[0], bench.seen[-1])
    # history as the server would have it when the page loads: nothing yet
    state = {**state_of(world), 'history': []}
    page = render(tmp_path, state, RUN_TEST % {'steps': json.dumps(steps)}, seed="localStorage.setItem('cockpit.iperf.setup', '{\"seconds\": 5}');")
    _assert_all(_run(page, width, 1000))


OTHERS_TEST = r"""
const RUN = %(run)s;
// someone starts a test between two other machines
__emit('iperf_run', RUN); await frame();
check('shows its two machines', $('iperf-client').value === 'rm:mini' && $('iperf-server').value === 'rm:pi' && text('iperf-go') === 'Stop');
check('and the adapters it uses', checked() === 'wlx020000000130,wlan0', checked());
check('and its options', option('streams', '4').getAttribute('aria-pressed') === 'true' && option('direction', 'up').getAttribute('aria-pressed') === 'true');
$('iperf-go').click(); await wait(20);
check('anyone can stop it', last().path === '/api/iperf/cancel');
// the socket goes quiet: the page asks
__state.run = Object.assign({}, RUN, {state: 'cancelled', finished_at: 1});
await wait(5000);
check('a quiet socket doesn’t leave it running', text('iperf-go') === 'Start' && text('iperf-caption') === 'Stopped', text('iperf-caption'));

// it asks, and while the answer is on its way the test ends: the event is the newer of the two
const real = window.fetch;
window.fetch = (...a) => { const r = real(...a); return new Promise(ok => setTimeout(() => ok(r), 300)); };
__emit('iperf_run', RUN);
document.dispatchEvent(new Event('visibilitychange')); await wait(50);
__emit('iperf_run', Object.assign({}, RUN, {state: 'done', finished_at: 1}));
await wait(600);
check('an older answer doesn’t undo a newer event', text('iperf-go') === 'Start' && all('.iperf-past').length === 1, text('iperf-caption'));
"""


def test_someone_elses_test(tmp_path, world):
    bench = Bench(world)
    bench.go(client='rm:mini', server_adapter='wlan0', direction='up', streams=4)
    run = next(r for r in bench.seen if r['state'] == 'running')
    _assert_all(_run(render(tmp_path, {**state_of(world), 'history': []}, OTHERS_TEST % {'run': json.dumps(run)}), 1280, 1000))


LOGIN_TEST = r"""
pick('server', 'ts:cabin');
const form = document.querySelector('.iperf-login'), help = () => document.querySelector('.iperf-copy-id').textContent;
check('says what is wrong and what to do', /It refused the SSH login “me”\./.test($('iperf-server-end').textContent) && text('iperf-why') === 'Sign in to cabin first.' && $('iperf-go').disabled);
check('the other machine’s adapters stay usable', all('#iperf-client-end .iperf-adapter').every(b => !b.disabled));
check('the command to run', help() === 'ssh-copy-id me@100.64.0.20' && /once on here/.test($('iperf-server-end').textContent), help());
form.elements.user.value = 'admin'; form.elements.port.value = '2222'; form.elements.user.focus();
form.elements.user.dispatchEvent(new Event('input', {bubbles: true}));
check('follows what is typed', help() === 'ssh-copy-id -p 2222 admin@100.64.0.20', help());
__emit('iperf_nodes', {nodes: __state.nodes, looking: false}); await frame();
check('a refresh leaves a half-typed login alone', document.querySelector('.iperf-login') === form && form.elements.user.value === 'admin' && document.activeElement === form.elements.user);
form.requestSubmit(); await wait(20);
check('signs in', JSON.stringify(last()) === JSON.stringify({method: 'PUT', path: '/api/iperf/nodes/ts:cabin/login', body: {user: 'admin', port: '2222'}}), last());
check('no sideways scroll', fits());
$('iperf-look').click(); await wait(20);
check('Look again asks everyone', last().path === '/api/iperf/look' && last().body.force === true);
"""


@WIDTHS
def test_signing_in(tmp_path, world, width):
    world.look()
    _assert_all(_run(render(tmp_path, state_of(world), LOGIN_TEST), width, 1000))


PAST_TEST = r"""
const past = all('.iperf-past');
check('newest first', past.length === 2 && /Mini PC → /.test(past[0].textContent), past.map(p => p.textContent));
check('the last between these two is on show', past[1].getAttribute('aria-pressed') === 'true' && text('iperf-number') === '280');
past[0].click(); await frame();
check('one from the list: its result, machines and options', past[0].getAttribute('aria-pressed') === 'true' && $('iperf-client').value === 'rm:mini'
  && /BBR/.test($('iperf-tiles').textContent) && option('direction', 'up').getAttribute('aria-pressed') === 'true' && option('congestion', 'bbr').getAttribute('aria-pressed') === 'true');
option('direction', 'both').click();
pick('client', 'rm:r16');
check('Windows machines can only be the client', !$('iperf-go').disabled, text('iperf-why'));
$('iperf-swap').click();
check('and the page says so', $('iperf-go').disabled && text('iperf-why') === 'R16 can only be the client: swap the two.', text('iperf-why'));
"""


def test_past_tests_and_windows(tmp_path, world):
    world.machines.append({'id': 'r16', 'display_name': 'R16', 'host': '192.168.1.200', 'shell_type': 'wsl'})
    world.answers['192.168.1.200'] = WSL
    Bench(world).go()
    Bench(world, client=client_says(('up',))).go(client='rm:mini', direction='up', congestion='bbr')
    _assert_all(_run(render(tmp_path, state_of(world), PAST_TEST), 1280, 1000))


def test_no_other_machine(tmp_path):
    w = World(tmp_path, [])
    w.look()
    _assert_all(_run(render(tmp_path, state_of(w), r"""
check('says so', /No other machine to test with yet\./.test(text('iperf-server-end')) && $('iperf-go').disabled && text('iperf-why') === 'Pick two machines.', text('iperf-why'));
"""), 1280, 1000))


DASH_TEST = r"""
const btn = document.getElementById('devices-speed-test');
const shown = %(machines)s;
check('a button in the Devices head', !!btn.offsetParent === shown && btn.getAttribute('href') === '/iperf');
if (shown) {
  const head = Array.from(btn.closest('.section-head').children).filter(e => e.offsetParent).map(e => e.getBoundingClientRect());
  check('nothing in the head overlaps', head.every((r, i) => !i || r.left >= head[i - 1].right - 0.5) && head[head.length - 1].right <= innerWidth, head.map(r => [r.left, r.right]));
  const kids = Array.from(document.querySelectorAll('#section-devices .section-toggle > *')).map(e => e.getBoundingClientRect().right);
  check('nor spills out of its toggle', Math.max(...kids) <= document.querySelector('#section-devices .section-toggle').getBoundingClientRect().right + 0.5);
}
Cockpit.openPalette(); await wait(50);
const input = document.querySelector('.palette input');
input.value = 'iperf'; input.dispatchEvent(new Event('input', {bubbles: true})); await wait(50);
check('and in the palette', /Speed test/.test(document.querySelector('.palette-list').textContent), document.querySelector('.palette-list').textContent);
"""


@pytest.mark.parametrize('width, machines', [(1280, True), (500, True), (1280, False)], ids=['desktop', 'phone', 'no-devices'])
def test_the_way_there(tmp_path, width, machines):
    fix = dict(FIXTURES)
    fix['/api/remote_machines'] = [{'id': f'm{i}', 'display_name': f'Machine {i}', 'host': '10.0.0.9', 'group': 'Remote Machines'}
                                   for i in range(3)] if machines else []
    page = _render_dashboard(tmp_path, DASH_TEST % {'machines': json.dumps(machines)}, fixtures=fix)
    _assert_all(_run(page, width, 1600))
