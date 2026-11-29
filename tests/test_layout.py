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
        'alpha': {'running': True, 'memory_bytes': 1048576}, 'beta': {'running': True, 'memory_bytes': 2097152},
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
    '/api/server_config': {'service_status_interval': 5, 'system_stats_interval': 2},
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
  window.fetch = function (url, opts) {
    url = String(url);
    const path = url.replace(/^[a-z]+:\\/\\/[^/]*/, '').split('?')[0];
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
    emit() { return fake; }, connect() { return fake; }};
  window.io = function () { return fake; };
})();
</script>
"""

DASHBOARD_TEST = r"""
const LS = k => JSON.parse(localStorage.getItem(k) || 'null');
const grid = document.getElementById('services-grid');
const widget = id => grid.querySelector(`:scope > [data-widget-id="${id}"]`);
const widgetIds = () => Array.from(grid.children).map(e => e.dataset.widgetId);
const spanOf = el => parseInt(el.style.getPropertyValue('--w'), 10);

for (let i = 0; i < 40 && !widget('svcgroup:media'); i++) await wait(50);
check('standalone services render as tiles, a group as one card',
  !!widget('svc:alpha') && !!widget('svc:beta') && !!widget('svcgroup:media')
  && widget('svcgroup:media').querySelectorAll('.row').length === 3, widgetIds());
check('ALL-CAPS config names are humanized', widget('svc:alpha').querySelector('.row-title').textContent === 'Alpha');
check('every widget has a drag handle and a resize grip', Array.from(grid.children).every(el =>
  el.querySelector(':scope > .drag-handle') && el.querySelector(':scope > .resize-grip')));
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
let saved = LS('cockpit.layout.dashboard.services');
check('width persisted', saved && saved.sizes['svc:alpha'] && saved.sizes['svc:alpha'].w === 5, saved);
check('badge removed after release', !widget('svc:alpha').querySelector('.size-badge'));

// --- vertical resize sets an explicit height
g = widget('svc:beta').querySelector('.resize-grip');
s = center(g);
const h0 = widget('svc:beta').getBoundingClientRect().height;
ptr('pointerdown', g, s.x, s.y);
for (let i = 1; i <= 5; i++) { ptr('pointermove', g, s.x, s.y + 100 * i / 5); await frame(); }
ptr('pointerup', g, s.x, s.y + 100);
await frame();
const h1 = widget('svc:beta').getBoundingClientRect().height;
check('vertical resize sets a fixed height', !!widget('svc:beta').dataset.h && Math.abs(h1 - (h0 + 100)) <= 6, {h0, h1});

// --- sizes survive a re-render (what a reload does)
renderServices();
await frame();
check('sizes are re-applied after re-render', spanOf(widget('svc:alpha')) === 5 && !!widget('svc:beta').dataset.h,
  {alpha: spanOf(widget('svc:alpha')), betaH: widget('svc:beta').dataset.h});

// --- double-click the grip resets to the default
widget('svc:alpha').querySelector('.resize-grip').dispatchEvent(new MouseEvent('dblclick', {bubbles: true}));
await frame();
saved = LS('cockpit.layout.dashboard.services');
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
saved = LS('cockpit.layout.dashboard.services');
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
const rowsSaved = LS('cockpit.layout.dashboard.rows.svcgroup:media');
check('row order persisted', rowsSaved && JSON.stringify(rowsSaved.order) === JSON.stringify(rowIds()), rowsSaved);

// --- sections: collapse + reorder
const sec = id => document.querySelector(`.section[data-section-id="${id}"]`);
sec('system').querySelector('.section-toggle').click();
check('section collapses', sec('system').classList.contains('collapsed')
  && getComputedStyle(sec('system').querySelector('.section-body')).display === 'none');
check('collapse persisted', localStorage.getItem('cockpit.layout.dashboard.flag.section.system.collapsed') === 'true');
check('devices section hidden when nothing is registered', sec('devices').classList.contains('empty-hidden'));
const secIds = () => Array.from(document.querySelectorAll('#sections > .section')).map(e => e.dataset.sectionId);
const svcHead = sec('services').querySelector('.section-head').getBoundingClientRect();
await dragTo(sec('automations').querySelector('.section-handle'), svcHead.left + 40, svcHead.top + 4);
check('dragging a section handle reorders sections', secIds().indexOf('automations') < secIds().indexOf('services'), secIds());
check('section order persisted', JSON.stringify((LS('cockpit.layout.dashboard.sections') || {}).order) === JSON.stringify(secIds()));
Cockpit.setEditing(false);

// --- confirm before stopping a service
window.__posts.length = 0;
const sw = document.getElementById('alpha-toggle');
check('running service shows an "on" switch', sw.getAttribute('aria-checked') === 'true');
sw.click();
await frame();
check('stopping asks for confirmation first', Cockpit.isModalOpen('confirmModal') && window.__posts.length === 0);
document.getElementById('confirm-cancel').click();
await frame();
check('cancel sends nothing and keeps it on', window.__posts.length === 0 && sw.getAttribute('aria-checked') === 'true'
  && !sw.classList.contains('pending'));
sw.click();
await frame();
document.getElementById('confirm-ok').click();
await wait(50);
check('confirm sends the stop', window.__posts.some(p => p.path === '/api/control/alpha' && p.body.action === 'stop'),
  window.__posts);
check('switch shows pending until the server confirms', sw.classList.contains('pending'));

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


def _render_dashboard(tmp_path, test_js, seed_js=''):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('index.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost',
    )
    html = re.sub(r'<script[^>]*socket\.io\.min\.js[^>]*></script>', '', html)
    stub = STUB % {'fix': json.dumps(FIXTURES)}
    seed = f'<script>{seed_js}</script>' if seed_js else ''
    html = html.replace('<head>', '<head>' + stub + seed + HELPERS, 1)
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
