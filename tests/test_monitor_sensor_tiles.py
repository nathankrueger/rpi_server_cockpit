"""
Monitor's sensor tiles (issue #14), on the real monitor.html in headless
Chromium with the canned live responses from tests/fixtures/monitor (the page's
clock moved to when they were captured) and three alert rules:

- each tile has its own color, a palette color by its place, and its color dot
  picks another (Cockpit.colorPicker), saved per sensor and synced; Default
  goes back;
- the chart: its readings against time over the min/max window, round bounds
  on a tiny y axis, start / middle / now under it;
- a dashed line at an alert threshold near the readings (red while the alert
  fires), none for one far off;
- each tile can be resized from its corner grip (keyboard here: one column /
  row per arrow), the size saved per device class, and a taller tile gets a
  taller chart; on a phone-width grid the grip picks half or full width.
"""
import json
import pathlib
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
FIX = ROOT / 'tests' / 'fixtures' / 'monitor'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SHOP = 'shop_bme280temppressurehumidity_temperature'
CAMPER = 'camper_interior_bme280temppressurehumidity_temperature'
CLOSET = 'camper_plumbing_closet_bme280temppressurehumidity_temperature'

RULES = {'rules': [
    {'id': 'a', 'name': 'Shop cold', 'enabled': True, 'condition': {'op': 'below', 'value': 41}, 'series': [SHOP], 'status': {}},
    {'id': 'b', 'name': 'Camper hot', 'enabled': True, 'condition': {'op': 'above', 'value': 74.5}, 'series': [CAMPER],
     'status': {CAMPER: {'state': 'firing'}}},
    {'id': 'c', 'name': 'Closet freezing', 'enabled': True, 'condition': {'op': 'below', 'value': 38}, 'series': [CLOSET], 'status': {}},
    {'id': 'd', 'name': 'Stale', 'enabled': True, 'condition': {'op': 'stale', 'after': '30m'}, 'series': [SHOP], 'status': {}},
]}


def _fixtures():
    return {p.stem: json.loads(p.read_text()) for p in FIX.glob('*.json')}


STUB = r"""
<script>
(function () {
  const F = __FIX__;
  const RULES = __RULES__;
  // the page's clock at the time the fixtures were captured
  const last = Math.max(...F.sparks.flatMap(s => s.data.map(p => p.timestamp)));
  const off = last * 1000 + 120000 - Date.now();
  const realNow = Date.now;
  Date.now = () => realNow() + off;
  for (const k in F.local_storage) localStorage.setItem(k, F.local_storage[k]);
  localStorage.setItem('cockpit.theme', 'graphite');
  localStorage.setItem('cockpit.bg', 'none');
  const reply = (body) => Promise.resolve({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(JSON.parse(JSON.stringify(body))), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    if (path === '/api/timeseries/list') return reply(F.list);
    if (path === '/api/timeseries/data/batch' && body.limit !== 1) window.__sparkBody = body;
    if (path === '/api/timeseries/data/batch') return reply(body.limit === 1 ? F.latest : F.sparks);
    if (path === '/api/timeseries/minmax/batch') return reply(F.minmax);
    if (path === '/api/notify/rules') return reply(RULES);
    if (path === '/api/claude/usage') return reply(F.claude);
    if (path === '/api/services') return reply(F.services);
    if (path === '/api/status') return reply(F.status);
    if (path === '/api/system') return reply(F.system);
    if (path === '/api/stocks/daily-change') return reply(F.stocks);
    if (path === '/api/weather') return reply(F.weather);
    if (path === '/api/ui_state') return reply({revision: 0, values: {}});
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0});
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

TEST = r"""
await wait(3000);
const tile = (id) => document.querySelector(`#sensor-data > .sensor-item[data-sort-id="${id}"]`);
const tiles = () => Array.from(document.querySelectorAll('#sensor-data > .sensor-item'));
const rgbOf = (el) => el.style.getPropertyValue('--spark-rgb').replace(/\s/g, '');
const hexRgb = (hex) => { const c = Cockpit.hexToRgb(hex); return `${c.r},${c.g},${c.b}`; };
check('four tiles', tiles().length === 4, tiles().length);

// colors: a palette color by place, distinct
const palette = Cockpit.seriesColors();
check('each tile takes the palette color of its place', tiles().every((el, i) => rgbOf(el) === hexRgb(palette[i])),
  tiles().map(rgbOf));
check('…so no two tiles look alike', new Set(tiles().map(rgbOf)).size === 4);
const sw = tile(__SHOP__).querySelector('.sensor-swatch');
check('the color dot is a labelled button', sw.tagName === 'BUTTON' && /Line color for Shop Temperature/.test(sw.getAttribute('aria-label')));
check('…in the tile’s color', getComputedStyle(sw).backgroundColor.replace(/\s|rgb\(|\)/g, '') === rgbOf(tile(__SHOP__)));
sw.click();
await wait(50);
const picker = document.querySelector('body > .color-picker');
check('the dot opens the color picker', !!picker && picker.querySelectorAll('.color-option').length === palette.length);
check('…with the current color marked', picker.querySelector('.color-option[aria-pressed="true"]').dataset.color === palette[1].toLowerCase());
picker.querySelectorAll('.color-option')[6].click();
await wait(30);
check('a pick recolors the tile and closes the picker', rgbOf(tile(__SHOP__)) === hexRgb(palette[6]) && !document.querySelector('.color-picker'));
check('…saved per sensor (synced)', JSON.parse(localStorage.getItem('monitor.sensorColors'))[__SHOP__] === palette[6]);
tile(__SHOP__).querySelector('.sensor-swatch').click();
await wait(50);
Array.from(document.querySelectorAll('.color-picker button')).find(b => /Default/.test(b.textContent)).click();
await wait(30);
check('Default goes back to the place’s color', rgbOf(tile(__SHOP__)) === hexRgb(palette[1]) && localStorage.getItem('monitor.sensorColors') === null);
tile(__SHOP__).querySelector('.sensor-swatch').click();
await wait(50);
document.body.click();
await wait(30);
check('a click elsewhere closes it', !document.querySelector('.color-picker'));

// the chart and its axes
const chart = (id) => tile(id).querySelector('.sensor-chart');
const txt = (id, cls) => chart(id).querySelector(cls).textContent;
check('the chart is drawn', !chart(__SHOP__).classList.contains('is-empty') && /^M[\d.]+ [\d.]+(L[\d.]+ [\d.]+)+/.test(chart(__SHOP__).querySelector('path.line').getAttribute('d')));
check('y axis: round bounds around the readings (40.0–43.0 → 40–44)', txt(__SHOP__, '.sensor-y-max') === '44' && txt(__SHOP__, '.sensor-y-min') === '40',
  [txt(__SHOP__, '.sensor-y-max'), txt(__SHOP__, '.sensor-y-min')]);
check('x axis: start, middle, now', /\d/.test(txt(__SHOP__, '.sensor-x-start')) && /\d/.test(txt(__SHOP__, '.sensor-x-mid')) && txt(__SHOP__, '.sensor-x-end') === 'now',
  [txt(__SHOP__, '.sensor-x-start'), txt(__SHOP__, '.sensor-x-mid')]);
const fs = parseFloat(getComputedStyle(chart(__SHOP__).querySelector('.sensor-y-max')).fontSize);
check('the labels are tiny but there', fs >= 9 && fs <= 10.5, fs);
const xs = chart(__SHOP__).querySelector('path.line').getAttribute('d').match(/[ML]([\d.]+) /g).map(s => parseFloat(s.slice(1)));
check('points run left to right in time, ending near now', xs.every((x, i) => !i || x >= xs[i - 1]) && xs[xs.length - 1] > 95, xs.slice(-3));

// alert lines
const lines = (id) => Array.from(chart(id).querySelectorAll('.sensor-threshold'));
check('a threshold near the readings gets a dashed line', lines(__SHOP__).length === 1
  && getComputedStyle(lines(__SHOP__)[0]).borderTopStyle === 'dashed');
check('…at its value on the axis (41 on 40–44 = 75% down)', Math.abs(parseFloat(lines(__SHOP__)[0].style.top) - 75) < 0.01, lines(__SHOP__)[0].style.top);
check('…under the line', lines(__SHOP__)[0].nextElementSibling && lines(__SHOP__)[0].nextElementSibling.tagName.toLowerCase() === 'svg');
check('…named in its tooltip', /Shop cold: below 41 °F/.test(lines(__SHOP__)[0].title), lines(__SHOP__)[0].title);
check('a firing alert’s line is red', lines(__CAMPER__).length === 1 && lines(__CAMPER__)[0].classList.contains('is-firing'));
check('one far from the readings isn’t drawn (38 vs 43.8–45.6)', lines(__CLOSET__).length === 0 && txt(__CLOSET__, '.sensor-y-min') !== '38');
check('stale rules draw nothing', lines(__SHOP__).length === 1);

// resizing
const grip = (id) => tile(id).querySelector(':scope > .resize-grip');
check('every tile has a resize grip', tiles().every(el => grip(el.dataset.sortId)));
const key = 'cockpit.layout.' + Cockpit.deviceClass() + '.monitor.sensor-tiles';
const saved = () => JSON.parse(localStorage.getItem(key) || '{}').sizes || {};
const press = (id, k) => grip(id).dispatchEvent(new KeyboardEvent('keydown', {key: k, bubbles: true, cancelable: true}));
const grid = document.getElementById('sensor-data');
const narrow = grid.clientWidth <= 600;
const w0 = tile(__SHOP__).getBoundingClientRect().width;
const plotH0 = chart(__SHOP__).querySelector('.sensor-plot').getBoundingClientRect().height;
if (!narrow) {
  check('tiles start at 2 of 12 columns', tile(__SHOP__).style.getPropertyValue('--w') === '2');
  press(__SHOP__, 'ArrowRight');
  press(__SHOP__, 'ArrowRight');
  await wait(50);
  check('wider by a column per step', saved()[__SHOP__] && saved()[__SHOP__].w === 4 && tile(__SHOP__).getBoundingClientRect().width > w0 * 1.6,
    [saved()[__SHOP__], w0, tile(__SHOP__).getBoundingClientRect().width]);
} else {
  const half = tile(__SHOP__).getBoundingClientRect().width < grid.clientWidth * 0.75;
  press(__SHOP__, half ? 'ArrowRight' : 'ArrowLeft');
  await wait(50);
  const now = tile(__SHOP__).getBoundingClientRect().width < grid.clientWidth * 0.75;
  check('a phone-width grid: the grip picks half or full width', now !== half && saved()[__SHOP__].ws === (now ? 6 : 12),
    [half, now, saved()[__SHOP__]]);
}
press(__SHOP__, 'ArrowDown');
press(__SHOP__, 'ArrowDown');
await wait(50);
const plotH1 = chart(__SHOP__).querySelector('.sensor-plot').getBoundingClientRect().height;
check('taller in whole rows, and the chart grows with it', saved()[__SHOP__].h % 40 === 0 && plotH1 > plotH0 + 50, [saved()[__SHOP__], plotH0, plotH1]);
check('the other tiles keep their default size', !saved()[__CLOSET__]);
press(__SHOP__, 'Backspace');
await wait(50);
check('Backspace on the grip resets it', !saved()[__SHOP__] && Math.abs(tile(__SHOP__).getBoundingClientRect().width - w0) < 2);

// a redraw (the window moves on with the clock) adds or removes no nodes
const recs = [];
const mo = new MutationObserver(r => recs.push(...r.filter(m => m.type === 'childList')));
mo.observe(grid, {subtree: true, childList: true});
await updateSensorSparks();
await wait(50);
mo.disconnect();
check('a redraw only edits the charts in place', recs.length === 0, recs.slice(0, 5).map(r => r.target.className));

// gaps: a real silence breaks the line; a sensor that just reports seldom doesn't
check('the charts ask for points spread evenly over time', window.__sparkBody && window.__sparkBody.downsample_algorithm === 'lttb_time', window.__sparkBody);
const pieces = (hours) => {   // how many pieces the line is in, for readings at these hours of the window
    const t0 = sensorSparkWindow.start;
    sensorSparks[__SHOP__] = {t: hours.map(h => t0 + h * 3600), v: hours.map((h, i) => 40 + i % 3)};
    drawSensorSpark(tile(__SHOP__), __SHOP__);
    return (chart(__SHOP__).querySelector('path.line').getAttribute('d').match(/M/g) || []).length;
};
const hoursTo = (from, to, step) => { const a = []; for (let h = from; h <= to; h += step) a.push(h); return a; };
check('steady readings are one line', pieces(hoursTo(0, 24, 0.6)) === 1);
check('five silent hours break it in two', pieces([...hoursTo(0, 9, 0.6), ...hoursTo(14, 24, 0.6)]) === 2);
check('a sensor that reports every 3 hours is one line, not all gaps', pieces(hoursTo(0, 24, 3)) === 1);
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('monitor.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server', active_page='monitor')
    stub = STUB.replace('__FIX__', json.dumps(_fixtures())).replace('__RULES__', json.dumps(RULES))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    test = (TEST.replace('__SHOP__', json.dumps(SHOP)).replace('__CAMPER__', json.dumps(CAMPER))
            .replace('__CLOSET__', json.dumps(CLOSET)))
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'monitor.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 500])
def test_sensor_tiles(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 1000))
