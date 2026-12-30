"""
Pins the arrangeable layout (static/layout.js) and the dashboard's safety
confirmations, on the REAL dashboard template.

  * test_layout_unit — Node tests of the pure sizing math (tests/js/layout.test.js).
  * test_dashboard_layout — renders templates/index.html through Jinja with the
    real CSS/JS, a stubbed fetch() returning canned config/status, and a fake
    socket.io (a live socket never lets the page idle; see CLAUDE.md). Drives
    real PointerEvents at the resize grips / drag handles in headless Chromium
    and asserts on widths, heights, DOM order and localStorage persistence,
    plus confirm-before-stop and the Appearance theme switch.
"""
import json
import pathlib
import re
import shutil
import subprocess
import time

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
NODE = shutil.which('node')
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

FIXTURES = {
    '/api/services': [
        {'id': 'alpha', 'display_name': 'ALPHA', 'service_name': 'alpha', 'enabled': True},
        {'id': 'beta', 'display_name': 'Beta', 'service_name': 'beta', 'enabled': True,
         'link_url': 'http://{hostname}.local:8080'},
        {'id': 'tailscaled', 'display_name': 'Tailscale', 'service_name': 'tailscaled', 'enabled': True},
        {'id': 'm1', 'display_name': 'Media One', 'service_name': 'm1', 'enabled': True, 'group': 'Media'},
        {'id': 'm2', 'display_name': 'Media Two', 'service_name': 'm2', 'enabled': True, 'group': 'Media'},
        {'id': 'm3', 'display_name': 'Media Three', 'service_name': 'm3', 'enabled': True, 'group': 'Media'},
    ],
    '/api/status': {
        'alpha': {'running': True, 'memory_bytes': 1048576, 'since': time.time() - 90000, 'restarts': 2,
                  'state': 'active', 'substate': 'running'}, 'beta': {'running': True, 'memory_bytes': 2097152},
        'tailscaled': {'running': True, 'memory_bytes': 1}, 'm1': {'running': True}, 'm2': {'running': False},
        'm3': {'running': True}, 'internet': True,
    },
    '/api/system': {'hostname': 'testhost', 'cpu_percent': 12.5, 'cpu_per_core': [10, 20, 5, 15],
                    'ram_percent': 40, 'ram_used_gb': 6.3, 'ram_total_gb': 15.8, 'disk_percent': 55,
                    'disk_free_gb': 400, 'disk_total_gb': 900, 'disk_mount': '/', 'network_interface': 'eth0',
                    'upload_mbps': '1.2', 'download_mbps': '3.4', 'ip_address': '10.0.0.2', 'uptime': '1d 2h',
                    'uname': '6.12', 'cpu_temp': 120, 'gpu_temp': 121,
                    'top_cpu_processes': [{'name': 'python3', 'pid': 1, 'cpu_percent': 5.0}]},
    '/api/automations': {'automations': [{'name': 'job1', 'display_name': 'JOB ONE', 'enabled': True}]},
    '/api/remote_machines': [],
    '/api/devices': [],
    '/api/devices/status': {},
    '/api/devices/look': {'players': {}, 'machines': {}},
    '/api/server_config': {'service_status_interval': 5, 'system_stats_interval': 2},
    '/api/ui_state': {'revision': 0, 'values': {}, 'updated': {}},
    '/api/service/alpha/logs': {'success': True, 'unit': 'alpha', 'output':
        '2026-11-28T16:27:11-0700 alpha[1]: started ok\n2026-11-28T16:28:11-0700 alpha[1]: ERROR boom happened\n'},
}

STUB = """
<script>
(function () {
  const FIX = %(fix)s;
  function ok(body) {
    return Promise.resolve({ok: true, status: 200, statusText: 'OK',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  }
  window.__posts = [];
  window.__gets = [];
  window.__sent = [];
  window.fetch = function (url, opts) {
    url = String(url);
    const path = url.replace(/^[a-z]+:\\/\\/[^/]*/, '').split('?')[0];
    if (!opts || !opts.method || opts.method === 'GET') window.__gets.push(path);
    if (opts && opts.method === 'POST') {
      window.__posts.push({path: path, body: opts.body ? JSON.parse(opts.body) : null});
      return ok({success: true});
    }
    if (FIX[path] !== undefined) return ok(FIX[path]);
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  const handlers = {};
  const fake = {connected: true, disconnected: false,
    on(ev, fn) { (handlers[ev] = handlers[ev] || []).push(fn); return fake; },
    emit(ev) { window.__sent.push(ev); return fake; }, connect() { return fake; }};
  window.io = function () { return fake; };
  window.__emit = (ev, data) => (handlers[ev] || []).forEach(fn => fn(JSON.parse(JSON.stringify(data))));
})();
</script>
"""

DASHBOARD_TEST = r"""
const LS = k => JSON.parse(localStorage.getItem(k) || 'null');
const grid = document.getElementById('services-grid');
const widget = id => grid.querySelector(`:scope > [data-widget-id="${id}"]`);
const widgetIds = () => Array.from(grid.children).map(e => e.dataset.widgetId);
const spanOf = el => parseInt(el.style.getPropertyValue('--w'), 10);
const controlPosts = () => window.__posts.filter(p => p.path.startsWith('/api/control'));
const syncPosts = () => window.__posts.filter(p => p.path === '/api/ui_state');

for (let i = 0; i < 40 && !widget('svcgroup:media'); i++) await wait(50);
check('standalone services render as tiles, a group as one card',
  !!widget('svc:alpha') && !!widget('svc:beta') && !!widget('svcgroup:media')
  && widget('svcgroup:media').querySelectorAll('.row').length === 3, widgetIds());
check('ALL-CAPS config names are humanized', widget('svc:alpha').querySelector('.row-title').textContent === 'Alpha');
check('every widget has a drag handle and a resize grip', Array.from(grid.children).every(el =>
  el.querySelector(':scope > .drag-handle') && el.querySelector(':scope > .resize-grip')));
for (let i = 0; i < 40 && !/Running/.test(document.getElementById('alpha-status').textContent); i++) await wait(50);
// --- uptime + restarts in the status line
const alphaSub = document.getElementById('alpha-status').textContent;
check('status shows uptime and auto-restarts', /up 1d 1h/.test(alphaSub) && /2× restarted/.test(alphaSub), alphaSub);
check('every widget grid on the page is arrangeable (System cards included)',
  Array.from(document.querySelectorAll('.widget-grid')).every(g => Array.from(g.children).every(el =>
    el.querySelector(':scope > .drag-handle') && el.querySelector(':scope > .resize-grip'))),
  Array.from(document.querySelectorAll('.widget-grid > *')).filter(el => !el.querySelector(':scope > .resize-grip')).map(el => el.dataset.widgetId));
{
  const sys = document.getElementById('system-grid');
  const cpu = sys.querySelector('[data-widget-id="stat:cpu"]');
  const g = cpu.querySelector(':scope > .resize-grip');
  const s0 = center(g);
  const sgap = parseFloat(getComputedStyle(sys).columnGap), scol = (sys.clientWidth - sgap * 11) / 12;
  ptr('pointerdown', g, s0.x, s0.y);
  for (let i = 1; i <= 4; i++) { ptr('pointermove', g, s0.x + (scol + sgap) * i / 4, s0.y); await frame(); }
  ptr('pointerup', g, s0.x + (scol + sgap), s0.y);
  await frame();
  check('System cards resize', cpu.style.getPropertyValue('--w') === '4', cpu.style.getPropertyValue('--w'));
  const order0 = Array.from(sys.children).map(e => e.dataset.widgetId);
  const ram = sys.querySelector('[data-widget-id="stat:ram"]').getBoundingClientRect();
  await dragTo(sys.querySelector('[data-widget-id="stat:disk"] > .drag-handle'), ram.left + 10, ram.top + ram.height / 2);
  const order1 = Array.from(sys.children).map(e => e.dataset.widgetId);
  check('System cards reorder', order1.indexOf('stat:disk') < order1.indexOf('stat:ram'), {order0, order1});
  check('System layout persisted', !!localStorage.getItem('cockpit.layout.full.dashboard.system'));
}
check('default tile span is 3 of 12', spanOf(widget('svc:alpha')) === 3, spanOf(widget('svc:alpha')));

// --- resize alpha 2 columns wider by dragging its corner grip horizontally
const gridW = grid.clientWidth, gap = parseFloat(getComputedStyle(grid).columnGap);
const colW = (gridW - gap * 11) / 12;
let g = widget('svc:alpha').querySelector('.resize-grip');
let s = center(g);
ptr('pointerdown', g, s.x, s.y);
for (let i = 1; i <= 6; i++) { ptr('pointermove', g, s.x + (colW + gap) * 2 * i / 6, s.y + 2); await frame(); }
check('a size badge shows while resizing', !!widget('svc:alpha').querySelector('.size-badge'));
ptr('pointerup', g, s.x + (colW + gap) * 2, s.y + 2);
await frame();
check('horizontal resize snaps to 5 columns', spanOf(widget('svc:alpha')) === 5, spanOf(widget('svc:alpha')));
check('a horizontal-only drag keeps the height automatic', !widget('svc:alpha').dataset.h);
let saved = LS('cockpit.layout.full.dashboard.services');
check('width persisted', saved && saved.sizes['svc:alpha'] && saved.sizes['svc:alpha'].w === 5, saved);
check('badge removed after release', !widget('svc:alpha').querySelector('.size-badge'));
await wait(900);  // sync batches writes for 600ms
check('layout change is synced to the server', syncPosts().some(p => p.body.set && p.body.set['cockpit.layout.full.dashboard.services']
  && (JSON.parse(p.body.set['cockpit.layout.full.dashboard.services']).sizes['svc:alpha'] || {}).w === 5), syncPosts());
check('appearance is not synced (per device)', !syncPosts().some(p => Object.keys(p.body.set || {}).some(k => k.startsWith('cockpit.theme'))));

// --- vertical resize sets an explicit height
g = widget('svc:beta').querySelector('.resize-grip');
s = center(g);
const h0 = widget('svc:beta').getBoundingClientRect().height;
ptr('pointerdown', g, s.x, s.y);
for (let i = 1; i <= 5; i++) { ptr('pointermove', g, s.x, s.y + 100 * i / 5); await frame(); }
ptr('pointerup', g, s.x, s.y + 100);
await frame();
const h1 = widget('svc:beta').getBoundingClientRect().height;
check('vertical resize sets a fixed height on the 40px row grid', !!widget('svc:beta').dataset.h
  && h1 % 40 === 0 && Math.abs(h1 - (h0 + 100)) <= 20, {h0, h1});
{
  // keyboard: one row per press, and two cards with the same rows match exactly
  const kb = widget('svc:beta').querySelector('.resize-grip');
  kb.focus();
  const hb = widget('svc:beta').getBoundingClientRect().height;
  kb.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}));
  check('ArrowDown on a grip adds one row', widget('svc:beta').getBoundingClientRect().height === hb + 40,
    {before: hb, after: widget('svc:beta').getBoundingClientRect().height});
  kb.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowUp', bubbles: true}));
}

// --- sizes survive a re-render (what a reload does)
renderServices();
await frame();
check('sizes are re-applied after re-render', spanOf(widget('svc:alpha')) === 5 && !!widget('svc:beta').dataset.h,
  {alpha: spanOf(widget('svc:alpha')), betaH: widget('svc:beta').dataset.h});

// --- double-click the grip resets to the default
widget('svc:alpha').querySelector('.resize-grip').dispatchEvent(new MouseEvent('dblclick', {bubbles: true}));
await frame();
saved = LS('cockpit.layout.full.dashboard.services');
check('double-click resets size', spanOf(widget('svc:alpha')) === 3 && !saved.sizes['svc:alpha'], saved);

// --- keyboard resize on the focused grip
const kg = widget('svc:alpha').querySelector('.resize-grip');
kg.focus();
kg.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowRight', bubbles: true}));
check('ArrowRight on a grip widens by one column', spanOf(widget('svc:alpha')) === 4, spanOf(widget('svc:alpha')));
kg.dispatchEvent(new KeyboardEvent('keydown', {key: 'Backspace', bubbles: true}));
check('Backspace on a grip resets', spanOf(widget('svc:alpha')) === 3);

// --- reorder widgets: drag beta before alpha
const before = widgetIds();
const ra = widget('svc:alpha').getBoundingClientRect();
await dragTo(widget('svc:beta').querySelector(':scope > .drag-handle'), ra.left + 10, ra.top + ra.height / 2);
check('dragging a tile reorders the grid', widgetIds().indexOf('svc:beta') < widgetIds().indexOf('svc:alpha'),
  {before, after: widgetIds()});
saved = LS('cockpit.layout.full.dashboard.services');
check('widget order persisted', saved && JSON.stringify(saved.order) === JSON.stringify(widgetIds()), saved);

// --- nested: a row drag inside the group card moves the row, not the card
Cockpit.setEditing(true);
await frame();
const list = widget('svcgroup:media').querySelector('.group-list');
const rowIds = () => Array.from(list.children).map(e => e.dataset.rowId);
const rows0 = rowIds(), widgets0 = widgetIds();
const lastRow = list.lastElementChild.getBoundingClientRect();
await dragTo(list.firstElementChild.querySelector(':scope > .drag-handle'), lastRow.left + 40, lastRow.top + lastRow.height * 0.8);
check('row drag reorders rows inside the group', rowIds()[rowIds().length - 1] === rows0[0], {rows0, after: rowIds()});
check('row drag does not move the outer card', JSON.stringify(widgetIds()) === JSON.stringify(widgets0),
  {widgets0, after: widgetIds()});
const rowsSaved = LS('cockpit.layout.full.dashboard.rows.svcgroup:media');
check('row order persisted', rowsSaved && JSON.stringify(rowsSaved.order) === JSON.stringify(rowIds()), rowsSaved);

// --- sections: collapse + reorder
const sec = id => document.querySelector(`.section[data-section-id="${id}"]`);
sec('system').querySelector('.section-toggle').click();
check('section collapses', sec('system').classList.contains('collapsed')
  && getComputedStyle(sec('system').querySelector('.section-body')).display === 'none');
check('collapse persisted', localStorage.getItem('cockpit.layout.full.dashboard.flag.section.system.collapsed') === 'true');
check('devices section hidden when nothing is registered', sec('devices').classList.contains('empty-hidden'));
const secIds = () => Array.from(document.querySelectorAll('#sections > .section')).map(e => e.dataset.sectionId);
const svcHead = sec('services').querySelector('.section-head').getBoundingClientRect();
await dragTo(sec('automations').querySelector('.section-handle'), svcHead.left + 40, svcHead.top + 4);
check('dragging a section handle reorders sections', secIds().indexOf('automations') < secIds().indexOf('services'), secIds());
check('section order persisted', JSON.stringify((LS('cockpit.layout.full.dashboard.sections') || {}).order) === JSON.stringify(secIds()));
Cockpit.setEditing(false);

// --- confirm before stopping a service
window.__posts.length = 0;
const sw = document.getElementById('alpha-toggle');
check('running service shows an "on" switch', sw.getAttribute('aria-checked') === 'true');
sw.click();
await frame();
check('stopping asks for confirmation first', Cockpit.isModalOpen('confirmModal') && controlPosts().length === 0);
document.getElementById('confirm-cancel').click();
await frame();
check('cancel sends nothing and keeps it on', controlPosts().length === 0 && sw.getAttribute('aria-checked') === 'true'
  && !sw.classList.contains('pending'));
sw.click();
await frame();
document.getElementById('confirm-ok').click();
await wait(50);
check('confirm sends the stop', window.__posts.some(p => p.path === '/api/control/alpha' && p.body.action === 'stop'),
  window.__posts);
check('switch shows pending until the server confirms', sw.classList.contains('pending'));

// --- restart button next to the switch
const rb = id => document.getElementById(id + '-restart');
check('running services get an enabled restart button', !!rb('beta') && !rb('beta').disabled);
check('stopped services have it disabled', !!rb('m2') && rb('m2').disabled);
window.__posts.length = 0;
rb('beta').click();
await wait(50);
check('restart sends immediately, no confirmation', !Cockpit.isModalOpen('confirmModal')
  && controlPosts().some(p => p.path === '/api/control/beta' && p.body.action === 'restart'), window.__posts);
await wait(100);
check('restart button settles after success', !rb('beta').classList.contains('spinning')
  && !document.getElementById('beta-toggle').classList.contains('pending'));
// Restarting the service the page is reached through drops the response:
// treated as "reconnecting", then confirmed from /api/status, not an error.
{
  const realFetch = window.fetch;
  window.fetch = (url, opts) => String(url).includes('/api/control/tailscaled')
    ? Promise.reject(new TypeError('Load failed')) : realFetch(url, opts);
  rb('tailscaled').click();
  await wait(50);
  check('dropped connection shows reconnecting, not an error', /reconnecting/i.test(document.getElementById('tailscaled-status').textContent)
    && !document.querySelector('.toast-error'), document.getElementById('tailscaled-status').textContent);
  for (let i = 0; i < 60 && rb('tailscaled').classList.contains('spinning'); i++) await wait(100);
  window.fetch = realFetch;
  const toasts = Array.from(document.querySelectorAll('.toast')).map(t => t.textContent);
  check('confirmed from status once reachable again', toasts.some(t => /Tailscale restarted/.test(t)) && !document.querySelector('.toast-error'), toasts);
}

// --- starting needs no confirmation
const m2 = document.getElementById('m2-toggle');
check('stopped service shows an "off" switch', m2.getAttribute('aria-checked') === 'false');
window.__posts.length = 0;
m2.click();
await wait(50);
check('starting does not ask', !Cockpit.isModalOpen('confirmModal')
  && window.__posts.some(p => p.path === '/api/control/m2' && p.body.action === 'start'), window.__posts);

// --- Appearance: theme switch applies instantly and persists
document.querySelector('#theme-options [data-theme-value="light"]').click();
check('theme switch applies to <html> and persists', document.documentElement.dataset.theme === 'light'
  && localStorage.getItem('cockpit.theme') === 'light');
check('light theme repaints the background', getComputedStyle(document.body).backgroundColor === 'rgb(244, 246, 249)',
  getComputedStyle(document.body).backgroundColor);


// --- logs view in the details dialog
showServiceDetails('alpha', 'logs');
for (let i = 0; i < 20 && !document.querySelector('#modal-output .log-line'); i++) await wait(50);
const logLines = () => Array.from(document.querySelectorAll('#modal-output .log-line'));
check('logs tab shows journal lines', logLines().length === 2 && !document.getElementById('logs-toolbar').hidden, logLines().map(e => e.textContent));
check('error lines are highlighted', logLines()[1].classList.contains('is-error') && !logLines()[0].classList.contains('is-error'));
check('subtitle shows unit and uptime', /alpha · up 1d 1h · 2 auto-restarts/.test(document.getElementById('modal-subtitle').textContent),
  document.getElementById('modal-subtitle').textContent);
document.getElementById('logs-filter').value = 'boom';
document.getElementById('logs-filter').dispatchEvent(new Event('input'));
check('filter narrows the lines', logLines().length === 1 && /boom/.test(logLines()[0].textContent));
Cockpit.closeModal('serviceModal');

// --- scroll regions fade at the edges that have hidden content
{
  updateAutomationUI('job1', {running: true, job_id: 'j', output: Array.from({length: 80}, (_, i) => 'line ' + i).join('\n') + '\n', incremental: false});
  const con = document.getElementById('job1-output-text');
  await wait(80);
  const fade = side => con.style.getPropertyValue('--fade-' + side);
  check('a scrollable console fades its hidden edge', con.classList.contains('has-scroll-fade')
    && (fade('t') === '0px') !== (fade('b') === '0px'), {t: fade('t'), b: fade('b'), cls: con.className});
  con.scrollTop = 0;
  con.dispatchEvent(new Event('scroll'));
  await wait(80);
  check('at the top: bottom fades, top does not', fade('t') === '0px' && fade('b') !== '0px', {t: fade('t'), b: fade('b')});
  con.scrollTop = con.scrollHeight;
  con.dispatchEvent(new Event('scroll'));
  await wait(80);
  check('at the bottom: top fades, bottom does not', fade('t') !== '0px' && fade('b') === '0px', {t: fade('t'), b: fade('b')});
  check('a region that does not overflow has no fade', !document.querySelector('#system-grid [data-widget-id="stat:sys"] > .card-body').classList.contains('has-scroll-fade'));
  updateAutomationUI('job1', {running: false, return_code: 0, completed_at: '10:00:00 11/29/26'});
}

// --- command palette: Ctrl+K opens, words filter, Enter runs
document.dispatchEvent(new KeyboardEvent('keydown', {key: 'k', ctrlKey: true, bubbles: true}));
await wait(40);
check('Ctrl+K opens the command palette', Cockpit.isModalOpen('paletteModal'));
const pin = document.querySelector('.palette-input');
pin.value = 'beta stop';
pin.dispatchEvent(new Event('input'));
const titles = Array.from(document.querySelectorAll('.palette-item .palette-title')).map(e => e.textContent);
check('palette matches every word, in any order', titles[0] === 'Stop Beta' && titles.every(t => /beta/i.test(t)), titles);
pin.value = 'zzzz';
pin.dispatchEvent(new Event('input'));
check('palette shows an empty state', !!document.querySelector('.palette-empty'));
pin.value = 'theme graphite';
pin.dispatchEvent(new Event('input'));
pin.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
await wait(60);
check('Enter runs the highlighted command and closes', !Cockpit.isModalOpen('paletteModal')
  && document.documentElement.dataset.theme === 'graphite');

// --- humanized link + health strip
check('health strip counts running services', document.querySelector('#health-services .health-text').textContent === '5/6 services',
  document.querySelector('#health-services .health-text').textContent);
"""


SYNC_TEST = r"""
const grid = document.getElementById('services-grid');
for (let i = 0; i < 40 && !grid.querySelector('[data-widget-id="svc:alpha"]'); i++) await wait(50);
const alpha = grid.querySelector('[data-widget-id="svc:alpha"]');
check('server layout is applied before first render', alpha.style.getPropertyValue('--w') === '6', alpha.style.getPropertyValue('--w'));
check('server order is applied', grid.firstElementChild.dataset.widgetId === 'svc:beta', grid.firstElementChild.dataset.widgetId);
await wait(300);
const posts = window.__posts.filter(p => p.path === '/api/ui_state');
check('never-synced local keys are uploaded', posts.some(p => p.body.set && p.body.set.selectedSensors === '["x"]'), posts);
check('keys deleted on another device are deleted here', localStorage.getItem('cockpit.history.job1') === null);
check('old single-layout key migrates to the desktop layout', localStorage.getItem('cockpit.layout.dashboard.services') === null
  && JSON.parse(localStorage.getItem('cockpit.layout.full.dashboard.services')).sizes['svc:alpha'].w === 6);
check('the migration syncs (new key set, old key removed)', posts.some(p => p.body.set && 'cockpit.layout.full.dashboard.services' in p.body.set)
  && posts.some(p => (p.body.remove || []).includes('cockpit.layout.dashboard.services')), posts);
check('other server values are not echoed back', !posts.some(p => p.body.set && 'selectedSensors' in p.body.set && p.body.set.selectedSensors !== '["x"]'), posts);
"""

SYNC_SEED = """
localStorage.setItem('selectedSensors', '["x"]');
localStorage.setItem('cockpit.history.job1', '["old"]');
localStorage.setItem('cockpit.sync.known', '["cockpit.history.job1"]');
"""


def _render_dashboard(tmp_path, test_js, seed_js='', fixtures=None, boot=None):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('index.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost',
        boot=boot,  # the page's embedded first GETs (routes/boot.py); None = fetch everything
    )
    html = re.sub(r'<script[^>]*socket\.io\.min\.js[^>]*></script>', '', html)
    stub = STUB % {'fix': json.dumps(fixtures or FIXTURES)}
    seed = f'<script>{seed_js}</script>' if seed_js else ''
    html = html.replace('<head>', '<head>' + seed + stub + HELPERS, 1)
    html = html.replace('</body>', f'<script>window.addEventListener("load", () => setTimeout(async () => {{\n'
                                   f'try {{ {test_js} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   f'finish(); }}, 1500));</script></body>', 1)
    page = tmp_path / 'index.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(NODE is None, reason='node not installed')
def test_layout_unit():
    proc = subprocess.run([NODE, '--test', str(ROOT / 'tests' / 'js' / 'layout.test.js')],
                          capture_output=True, text=True, timeout=120, cwd=ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.search(r'^# fail 0$', proc.stdout, re.M), proc.stdout


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_dashboard_layout(tmp_path):
    page = _render_dashboard(tmp_path, DASHBOARD_TEST)
    _assert_all(_run(page, 1440, 3000))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_dashboard_pulls_synced_layout(tmp_path):
    fixtures = dict(FIXTURES)
    fixtures['/api/ui_state'] = {'revision': 3, 'updated': {}, 'values': {
        'cockpit.layout.dashboard.services': json.dumps({  # pre-device-class key: migrated
            'order': ['svc:beta', 'svc:alpha'], 'sizes': {'svc:alpha': {'w': 6, 'h': None}}}),
    }}
    page = _render_dashboard(tmp_path, SYNC_TEST, SYNC_SEED, fixtures)
    _assert_all(_run(page, 1440, 2000))


PHONE_TEST = r"""
check('narrow screen is the compact (phone) class', Cockpit.deviceClass() === 'compact');
const grid = document.getElementById('services-grid');
for (let i = 0; i < 40 && !grid.querySelector('[data-widget-id="svc:alpha"]'); i++) await wait(50);
const alpha = () => grid.querySelector('[data-widget-id="svc:alpha"]');
check('phone inherits the desktop layout until customized', alpha().style.getPropertyValue('--w') === '6'
  && grid.firstElementChild.dataset.widgetId === 'svc:beta', {w: alpha().style.getPropertyValue('--w'), first: grid.firstElementChild.dataset.widgetId});
check('edit bar names the layout being edited', (Cockpit.setEditing(true), document.getElementById('edit-bar-which').textContent === 'Phone layout'));
Cockpit.setEditing(false);
const strip = document.getElementById('health-strip');
await wait(80);
check('phone health strip scrolls sideways and fades its right edge', strip.scrollWidth > strip.clientWidth
  && strip.style.getPropertyValue('--fade-r') !== '0px' && strip.style.getPropertyValue('--fade-l') === '0px',
  {sw: strip.scrollWidth, cw: strip.clientWidth, r: strip.style.getPropertyValue('--fade-r')});
// a change on the phone forks a phone layout and leaves the desktop one alone
const g = alpha().querySelector('.resize-grip');
const s = center(g);
ptr('pointerdown', g, s.x, s.y);
for (let i = 1; i <= 5; i++) { ptr('pointermove', g, s.x, s.y + 60 * i / 5); await frame(); }
ptr('pointerup', g, s.x, s.y + 60);
await frame();
const phone = JSON.parse(localStorage.getItem('cockpit.layout.compact.dashboard.services') || 'null');
const desk = JSON.parse(localStorage.getItem('cockpit.layout.full.dashboard.services'));
check('phone change forks a phone layout', !!phone && !!phone.sizes['svc:alpha'].h && phone.order[0] === 'svc:beta', phone);
check('desktop layout untouched', desk.sizes['svc:alpha'].h === null && desk.sizes['svc:alpha'].w === 6, desk);
// collapsing a section on the phone is phone-only too
document.querySelector('.section[data-section-id="system"] .section-toggle').click();
check('section collapse is per device class', localStorage.getItem('cockpit.layout.compact.dashboard.flag.section.system.collapsed') === 'true'
  && localStorage.getItem('cockpit.layout.full.dashboard.flag.section.system.collapsed') === null);
"""

PHONE_WIDTH_TEST = r"""
const card = id => document.querySelector(`[data-widget-id="${id}"]`);
for (let i = 0; i < 40 && !card('svc:alpha'); i++) await wait(50);
Cockpit.setEditing(true);
flush();
await frame();
const sys = document.getElementById('system-grid');
const gap = parseFloat(getComputedStyle(sys).columnGap);
const full = sys.clientWidth, half = (sys.clientWidth - gap) / 2;
const W = id => card(id).getBoundingClientRect().width;
const near = (a, b) => Math.abs(a - b) < 1.5;
const LSK = k => JSON.parse(localStorage.getItem(k) || 'null');
const phoneSizes = key => (LSK(`cockpit.layout.compact.dashboard.${key}`) || {sizes: {}}).sizes;
async function dragGrip(id, dx, dy, during) {
  const g = card(id).querySelector(':scope > .resize-grip');
  const s = center(g);
  ptr('pointerdown', g, s.x, s.y);
  for (let i = 1; i <= 6; i++) { ptr('pointermove', g, s.x + dx * i / 6, s.y + dy * i / 6); await frame(); }
  if (during) during(card(id));
  ptr('pointerup', g, s.x + dx, s.y + dy);
  flush();
  await frame();
}
check('phone: a stat card starts full width', near(W('stat:cpu'), full), {w: W('stat:cpu'), full});
let badge = null;
await dragGrip('stat:cpu', -full * 0.4, 0, el => { badge = (el.querySelector('.size-badge') || {}).textContent; });
check('dragging the grip left makes it half width', near(W('stat:cpu'), half), {w: W('stat:cpu'), half});
check('the badge says so while dragging', /^half/.test(badge || ''), badge);
check('saved as the phone layout\'s phone width', (phoneSizes('system')['stat:cpu'] || {}).ws === 6, phoneSizes('system'));
check('the desktop layout is untouched', localStorage.getItem('cockpit.layout.full.dashboard.system') === null);
await dragGrip('stat:ram', -full * 0.4, 0);
check('two half-width cards share a row', near(card('stat:cpu').getBoundingClientRect().top, card('stat:ram').getBoundingClientRect().top)
  && near(W('stat:ram'), half));
await dragGrip('stat:cpu', full * 0.4, 0);
check('dragging right makes it full width again', near(W('stat:cpu'), full) && phoneSizes('system')['stat:cpu'].ws === 12,
  {w: W('stat:cpu'), saved: phoneSizes('system')['stat:cpu']});
const diskW = W('stat:disk');
await dragGrip('stat:disk', 0, 80);
check('a vertical drag leaves the width alone', near(W('stat:disk'), diskW) && !(phoneSizes('system')['stat:disk'] || {}).ws,
  phoneSizes('system')['stat:disk']);
// service tiles pair up on a phone by default; a tile can be made full width, and reset back
check('a service tile starts half width (the dashboard\'s phone default)', near(W('svc:alpha'), (document.getElementById('services-grid').clientWidth - gap) / 2));
await dragGrip('svc:alpha', full * 0.45, 0);
check('a service tile can be made full width', near(W('svc:alpha'), document.getElementById('services-grid').clientWidth),
  {w: W('svc:alpha'), saved: phoneSizes('services')['svc:alpha']});
card('svc:alpha').querySelector(':scope > .resize-grip').dispatchEvent(new MouseEvent('dblclick', {bubbles: true}));
flush();
check('double-click resets it to the phone default', near(W('svc:alpha'), (document.getElementById('services-grid').clientWidth - gap) / 2)
  && !card('svc:alpha').hasAttribute('data-ws') && !phoneSizes('services')['svc:alpha']);
// the keyboard: arrows pick half / full on a phone
const kg = card('stat:conn').querySelector(':scope > .resize-grip');
kg.focus();
kg.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowLeft', bubbles: true}));
flush();
check('ArrowLeft on a phone grip makes it half width', near(W('stat:conn'), half));
kg.dispatchEvent(new KeyboardEvent('keydown', {key: 'ArrowRight', bubbles: true}));
flush();
check('ArrowRight makes it full width', near(W('stat:conn'), full));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_phone_widgets_resize_to_half_or_full(tmp_path):
    """On a phone every widget used to be full width (service tiles half),
    whatever the grip did; now a horizontal drag picks half or full."""
    page = _render_dashboard(tmp_path, PHONE_WIDTH_TEST)
    _assert_all(_run(page, 600, 2400))  # 600px: compact class, a phone-width grid


GROUP_ROWS_TEST = r"""
const WIDE = %(wide)s;
if (!WIDE) {  // a phone-width page: automation rows stack their name line over the run line
  document.head.insertAdjacentHTML('beforeend', '<style>.page { max-width: 400px; }</style>');
}
for (let i = 0; i < 60 && document.querySelectorAll('.group-card .row').length < 5; i++) await wait(50);
await frame();
const rows = () => [...document.querySelectorAll('.group-card .row')];
const box = el => el.getBoundingClientRect();
check('both kinds of group rows rendered', rows().some(r => r.matches('.entity-row')) && rows().some(r => r.matches('.automation-row')),
  rows().map(r => r.dataset.rowId));
const auto = rows().find(r => r.matches('.automation-row'));
const nameBox = () => box(auto.querySelector('.auto-row-name')), runBox = () => box(auto.querySelector('.auto-run'));
check(WIDE ? 'wide card: name and run share a line' : 'narrow card: the run line sits under the name line',
  WIDE ? Math.abs((nameBox().top + nameBox().height / 2) - (runBox().top + runBox().height / 2)) < 2 : runBox().top >= nameBox().bottom,
  {name: [nameBox().top, nameBox().bottom], run: [runBox().top, runBox().bottom]});
const heights = () => rows().map(r => Math.round(box(r).height));
const runRight0 = runBox().right;
const h0 = heights();
Cockpit.setEditing(true);
flush();
await frame();
check('Customize adds no line to a group row', JSON.stringify(heights()) === JSON.stringify(h0), {before: h0, editing: heights()});
if (!WIDE) check('narrow card: the run line keeps its full width in Customize', Math.abs(runBox().right - runRight0) < 0.5,
  {before: runRight0, editing: runBox().right});
for (const row of rows()) {
  const id = row.dataset.rowId, g = row.querySelector(':scope > .drag-handle');
  const cardGrip = row.closest('.group-card').querySelector(':scope > .drag-handle');
  const gr = box(g), main = box(row.querySelector('.auto-row-name, .row-main'));
  const mid = gr.top + gr.height / 2;
  check(`${id}: grip shows in Customize`, getComputedStyle(g).display !== 'none' && gr.width > 0);
  check(`${id}: grip sits on the name line, not a line of its own`, mid > main.top && mid < main.bottom,
    {grip: [gr.top, gr.bottom], name: [main.top, main.bottom]});
  check(`${id}: grip at the right, in line under the card's grip`, Math.abs(gr.right - box(cardGrip).right) < 1 && gr.left > main.right - 1,
    {grip: [gr.left, gr.right], card: box(cardGrip).right, name: main.right});
  const hit = [...row.querySelectorAll('button, input, [role="switch"], .chip')].filter(e => {
    if (e === g || !box(e).width) return false;
    const b = box(e);
    return b.right > gr.left + 0.5 && b.left < gr.right && b.bottom > gr.top && b.top < gr.bottom;
  });
  check(`${id}: grip covers no control`, hit.length === 0, hit.map(e => e.className));
}
Cockpit.setEditing(false);
flush();
check('outside Customize the grips are gone', rows().every(r => getComputedStyle(r.querySelector(':scope > .drag-handle')).display === 'none'));
check('and the rows are as they were', JSON.stringify(heights()) === JSON.stringify(h0) && Math.abs(runBox().right - runRight0) < 0.5);
"""

GROUP_FIXTURES = dict(FIXTURES, **{'/api/automations': {'automations': [
    {'name': 'stress', 'display_name': 'Stress Test', 'enabled': True, 'group': 'Diagnostic'},
    {'name': 'ps', 'display_name': 'Process List', 'enabled': True, 'group': 'Diagnostic'}]}})


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('wide', [False, True], ids=['phone', 'desktop'])
def test_group_row_grips_share_the_row(tmp_path, wide):
    """In Customize, a grouped row's grip sits at its right end, on its name
    line: it used to take a line of its own at the left of automation rows."""
    page = _render_dashboard(tmp_path, GROUP_ROWS_TEST % {'wide': 'true' if wide else 'false'},
                             fixtures=GROUP_FIXTURES)
    _assert_all(_run(page, 1440 if wide else 600, 2000))


HEADER_TEST = r"""
const header = document.querySelector('.app-header');
const look = () => {
  flush();
  const cs = getComputedStyle(header);
  return {stuck: header.classList.contains('is-stuck'), bg: cs.backgroundColor, bf: cs.backdropFilter || cs.webkitBackdropFilter,
          border: cs.borderBottomColor, h: header.getBoundingClientRect().height};
};
const clear = c => /rgba\(.*,\s*0\)$/.test(c);
const scrollTo = async y => { window.scrollTo(0, y); window.dispatchEvent(new Event('scroll')); await frame(); return look(); };
const top0 = look();
check('header is clear at the top of the page', !top0.stuck && top0.bf === 'none' && clear(top0.bg) && clear(top0.border), top0);
let changes = 0;
new MutationObserver(ms => { changes += ms.length; }).observe(header, {attributes: true});
const down = await scrollTo(300);
check('frosted, with its hairline, once content scrolls under it', down.stuck && /blur/.test(down.bf) && !clear(down.bg) && !clear(down.border), down);
check('same height either way', down.h === top0.h, {top: top0.h, scrolled: down.h});
await scrollTo(400);
await scrollTo(500);
check('scrolling further touches nothing', changes === 1, changes);
const back = await scrollTo(0);
check('clear again back at the top', !back.stuck && back.bf === 'none' && clear(back.bg), back);
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_header_is_clear_at_the_top(tmp_path):
    page = _render_dashboard(tmp_path, HEADER_TEST)
    _assert_all(_run(page, 1240, 700))


EDGES_SEED = "localStorage.setItem('cockpit.bg', 'matrix');"

EDGES_TEST = r"""
const root = document.documentElement;
root.style.setProperty('--safe-top', '40px');
root.style.setProperty('--safe-bottom', '30px');
const spacer = document.createElement('div');
spacer.style.height = '2000px';
document.querySelector('main').appendChild(spacer);
window.dispatchEvent(new Event('resize'));
const header = document.querySelector('.app-header');
const tabbar = document.querySelector('.tabbar');
const bandTop = document.querySelector('.screen-edge-top');
const bandBottom = document.querySelector('.screen-edge-bottom');
const clear = c => /rgba\(.*,\s*0\)$/.test(c) || c === 'transparent';
const frosted = el => { const cs = getComputedStyle(el); return /blur/.test(cs.backdropFilter || cs.webkitBackdropFilter) && !clear(cs.backgroundColor); };
const shown = el => { const cs = getComputedStyle(el); return cs.display !== 'none' && cs.visibility === 'visible'; };
const end = () => root.scrollHeight - innerHeight;
const scrollTo = async y => { window.scrollTo(0, y); window.dispatchEvent(new Event('scroll')); await frame(); flush(); };
const bg = getComputedStyle(document.body).backgroundColor;
flush();
check('at the top: a flat band under the status bar, the page color', shown(bandTop)
  && bandTop.getBoundingClientRect().height === 40 && bandTop.getBoundingClientRect().top === 0
  && getComputedStyle(bandTop).backgroundColor === getComputedStyle(root).getPropertyValue('--bg').trim().replace(/^#(..)(..)(..)$/, (m, r, g, b) => `rgb(${parseInt(r, 16)}, ${parseInt(g, 16)}, ${parseInt(b, 16)})`),
  [getComputedStyle(bandTop).backgroundColor, getComputedStyle(root).getPropertyValue('--bg'), bandTop.getBoundingClientRect().height]);
check('…over the header, which is clear', +getComputedStyle(bandTop).zIndex > +getComputedStyle(header).zIndex && !frosted(header));
check('…while the tab bar, with content under it, is frosted', getComputedStyle(tabbar).display === 'flex' && frosted(tabbar) && !shown(bandBottom));
await scrollTo(300);
check('mid-page: header and tab bar frosted, no bands', frosted(header) && frosted(tabbar) && !shown(bandTop) && !shown(bandBottom));
await scrollTo(end());
const cs = getComputedStyle(tabbar);
check('at the end: the tab bar is clear', !frosted(tabbar) && clear(cs.backgroundColor) && clear(cs.borderTopColor), [cs.backgroundColor, cs.backdropFilter]);
check('…with a flat band over the home indicator', shown(bandBottom) && Math.round(bandBottom.getBoundingClientRect().bottom) === innerHeight
  && bandBottom.getBoundingClientRect().height === 30);
check('…and the header frosted', frosted(header) && !shown(bandTop));
spacer.style.height = '3000px';
window.dispatchEvent(new Event('resize'));
await frame(); flush();
check('the page growing moves its end without a scroll', frosted(tabbar) && !shown(bandBottom));
await scrollTo(end() + 50);
check('past the end (rubber band) counts as the end', !frosted(tabbar));
await scrollTo(0);
check('back at the top', !frosted(header) && shown(bandTop) && frosted(tabbar));
root.setAttribute('data-bg', 'aurora');
check('no bands over the aurora (a blur of a gradient shows nothing)', getComputedStyle(bandTop).display === 'none' && getComputedStyle(bandBottom).display === 'none');
root.style.removeProperty('--safe-top');
root.setAttribute('data-bg', 'matrix');
check('no insets (desktop, a browser tab): nothing to see', bandTop.getBoundingClientRect().height === 0);
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_screen_edges_are_clear_at_the_ends(tmp_path):
    page = _render_dashboard(tmp_path, EDGES_TEST, EDGES_SEED)
    _assert_all(_run(page, 600, 700))   # <=760: the phone tab bar


PHONE_SEED = """
localStorage.setItem('cockpit.layout.full.dashboard.services', JSON.stringify({
  order: ['svc:beta', 'svc:alpha'], sizes: {'svc:alpha': {w: 6, h: null}}}));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_phone_gets_its_own_layout(tmp_path):
    page = _render_dashboard(tmp_path, PHONE_TEST, PHONE_SEED)
    _assert_all(_run(page, 600, 2000))  # 600px: headless can't go below 500; <=760 is compact


FIT_TEST = r"""
for (let i = 0; i < 60 && !document.querySelector('#cpu-cores-container .core'); i++) await wait(50);
if (PHONE) document.getElementById('system-grid').style.width = '366px';   // a 390px phone
await wait(100);
const card = (id) => document.querySelector(`[data-widget-id="${id}"]`);
const body = (id) => card(id).querySelector('.card-body');
const over = (id) => body(id).scrollHeight - body(id).clientHeight;
const H = (sel) => document.querySelector(sel).getBoundingClientRect().height;
// px between the end of the card's content and the end of its body
const free = (id) => {
    const b = body(id);
    return b.getBoundingClientRect().bottom - parseFloat(getComputedStyle(b).paddingBottom) - b.lastElementChild.getBoundingClientRect().bottom;
};
const GRAPHS = {'stat:cpu': '#cpu-spark', 'stat:ram': '#ram-spark', 'stat:net': '.net-spark'};
Object.keys(SIZES).forEach(id => {
    check(`${id} has the height that was set`, card(id).dataset.h === String(SIZES[id].h), card(id).dataset.h);
    check(`${id}: everything fits, so there is nothing to scroll`, over(id) <= 0, over(id));
});
check('CPU: the graph is what gave', H('#cpu-spark') >= 18 && H('#cpu-spark') < 60, H('#cpu-spark'));
check('…the core bars are whole', H('.core-bar') === 34, H('.core-bar'));
for (const px of [240, 320, 480]) {
    for (const [id, sel] of Object.entries(GRAPHS)) {
        card(id).style.height = '240px';
        const before = H(sel);
        card(id).style.height = px + 'px';
        check(`${id} at ${px}: the graph takes all the height added`, Math.abs(H(sel) - before - (px - 240)) < 1, [before, H(sel)]);
        check(`${id} at ${px}: nothing empty under the content, nothing to scroll`, Math.abs(free(id)) < 1 && over(id) <= 0, [free(id), over(id)]);
    }
}
check('both throughput lines fill their graph', H('#down-spark') === H('.net-spark') && H('#up-spark') === H('.net-spark'), [H('#down-spark'), H('.net-spark')]);
// a quarter-full Pi draws most of the graph, not a line along the bottom of a 0-100 one
const ramLine = () => {
    const l = document.querySelector('#ram-spark path.line').getBoundingClientRect(), g = document.getElementById('ram-spark').getBoundingClientRect();
    return (g.bottom - (l.top + l.bottom) / 2) / g.height;
};
for (const [pct, lo, hi] of [[26, 0.8, 0.95], [45, 0.85, 0.97], [99.5, 0.9, 1]]) {
    for (let i = 0; i < 60; i++) __emit('system_stats', {...SYSTEM, ram_percent: pct});
    check(`Memory at ${pct}%: its line is high in the graph, zero at the bottom`, ramLine() > lo && ramLine() < hi, ramLine());
}
card('stat:cpu').style.height = '160px';
check('a card really too small still scrolls', over('stat:cpu') > 20 && getComputedStyle(body('stat:cpu')).overflowY === 'auto', over('stat:cpu'));
check('…with its graph at its smallest', H('#cpu-spark') === 18, H('#cpu-spark'));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('density', ['compact', 'comfortable'])
@pytest.mark.parametrize('width', [1240, 600])
def test_stat_graphs_fill_the_card_and_it_scrolls_only_when_it_must(tmp_path, density, width):
    """The CPU card at 240 px was 1-5 px short and showed a scrollbar, as did
    System at 160 px, whose list had the browser's default <dl> margins; and
    Memory's graph stayed a 34 px strip however tall the card was."""
    phone = width == 600
    sizes = {'stat:cpu': {'w': 4, 'h': 240}, 'stat:ram': {'w': 3, 'h': 240}, 'stat:net': {'w': 5, 'h': 240},
             'stat:sys': {'w': 4, 'h': 160}}
    if phone:
        for k in ('stat:ram', 'stat:net'):
            sizes[k]['ws'] = 6
    system = dict(FIXTURES['/api/system'], load_avg=[3.62, 2.36, 2.23])
    seed = (f"window.SIZES = {json.dumps(sizes)}; window.SYSTEM = {json.dumps(system)}; window.PHONE = {json.dumps(phone)}; localStorage.setItem('cockpit.density', '{density}');"
            f"localStorage.setItem('cockpit.layout.{'compact' if phone else 'full'}.dashboard.system', JSON.stringify({{order: [], sizes: SIZES}}));")
    page = _render_dashboard(tmp_path, FIT_TEST, seed, fixtures=dict(FIXTURES, **{'/api/system': system}))
    _assert_all(_run(page, width, 1600))
