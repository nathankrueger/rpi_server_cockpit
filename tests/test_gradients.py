"""
Lines colored by their value (Cockpit.gradients): neutral at a split, one color
growing stronger above it, another below (a rate of change: greener the faster
it rises, redder the faster it falls). Set per series with the color picker's
"By value" mode, on Charts (Edit chart's swatches) and on Monitor's sensor tiles.

Real charts.html / monitor.html in headless Chromium. The colors are checked
where they're seen: the gradient's pixels against the axis (Plotly's y mapping),
the legend's sample, the readout's dot, a tile's line and fill.
"""
import json
import shutil

import jinja2
import pytest

from tests.test_monitor_sensor_tiles import FIX, ROOT, STATIC, STUB as MONITOR_STUB, _fixtures
from tests.test_sortable import HELPERS, _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
needs_chromium = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

CHART_STUB = r"""
<script>
(function () {
  const now = Math.floor(Date.now() / 1000);
  const META = {
    fx_rate: {id: 'fx_rate', name: 'Closet d/dt', units: '°F/h', category: 'Formulas', derived: {expr: 'deriv(A)', inputs: {}, missing: []}},
    temp: {id: 'temp', name: 'Closet', units: '°F', category: 'Camper'},
  };
  // the rate swings from -0.6 to +0.3 (through 0), the temperature 42-50
  const val = {
    fx_rate: i => i < 100 ? -0.6 + i * 0.006 : (i - 100) * 0.003,
    temp: i => 50 - 8 * i / 200,
  };
  const pts = id => Array.from({length: 201}, (_, i) => ({timestamp: now - (200 - i) * 300, value: +val[id](i).toFixed(4)}));
  localStorage.setItem('cockpit.theme', 'graphite');
  localStorage.setItem('cockpit.bg', 'none');
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('smoothingEnabled', 'false');
  if (!localStorage.getItem('chartConfigs')) localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'G', name: 'Closet', seriesIds: ['fx_rate', 'temp'], nameManuallySet: true}]));
  const reply = (body) => Promise.resolve({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(JSON.parse(JSON.stringify(body))), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/timeseries/list') return reply(Object.values(META));
    if (path === '/api/timeseries/data/batch') return reply(JSON.parse(opts.body).timeseries_ids.map(id => Object.assign({}, META[id], {data: pts(id)})));
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0});
    if (path === '/api/notify/rules') return reply({rules: []});
    if (path === '/api/ui_state') return reply({revision: 0, values: {}});
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""


def _page(template, stub, test_js, tmp_path, active):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template(template).render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server', active_page=active)
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {test_js} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 1500));</script></body>', 1)
    page = tmp_path / template
    page.write_text(html)
    return page


CHART_TEST = r"""
const near = (a, b, tol) => Math.abs(a - b) <= (tol === undefined ? 0.6 : tol);
const G = Cockpit.gradients;
const hex = (name) => { const m = /^#/.test(Cockpit.cssVar(name)); return m ? Cockpit.cssVar(name).toLowerCase() : name; };
const OK = hex('--ok'), BAD = hex('--bad'), INFO = hex('--info'), MID = hex('--gradient-mid');

// the math
const g0 = {mid: 0, span: null, up: 'ok', down: 'bad'};
check('full color at the data’s highest, neutral at the split, full below at the lowest',
  G.colorAt(g0, 0.3, -0.6, 0.3) === OK && G.colorAt(g0, 0, -0.6, 0.3) === MID && G.colorAt(g0, -0.6, -0.6, 0.3) === BAD,
  [G.colorAt(g0, 0.3, -0.6, 0.3), G.colorAt(g0, 0, -0.6, 0.3), G.colorAt(g0, -0.6, -0.6, 0.3), OK, MID, BAD]);
const half = G.colorAt(g0, -0.3, -0.6, 0.3);
const mix = ['r', 'g', 'b'].map(k => (Cockpit.hexToRgb(MID)[k] + Cockpit.hexToRgb(BAD)[k]) / 2);
check('halfway down is halfway to it', ['r', 'g', 'b'].every((k, i) => Math.abs(Cockpit.hexToRgb(half)[k] - mix[i]) <= 1), [half, mix]);
check('a fixed ± span: full there and beyond', G.colorAt({mid: 0, span: 0.1, up: 'ok', down: 'bad'}, 0.25, -0.6, 0.3) === OK);
check('all above the split: neutral at the split up to full at the top',
  G.colorAt({mid: 0, span: null, up: 'ok', down: 'bad'}, 42, 42, 50) !== MID && G.colorAt({mid: 0, span: null, up: 'ok', down: 'bad'}, 50, 42, 50) === OK);
check('a first gradient splits at 0 when the data crosses it, else near its middle', G.initial({lo: -0.6, hi: 0.3}).mid === 0 && G.initial({lo: 42, hi: 50}).mid === 46,
  [G.initial({lo: 42, hi: 50}), G.initial({lo: 0.21, hi: 0.35})]);
check('junk is refused', G.normalize({mid: 'x'}) === null && G.normalize({mid: 1, up: 'constructor'}).up === 'ok' && G.normalize(null) === null);

const gd = document.getElementById('chart-plot-G');
const paths = () => ({rate: gd.querySelectorAll('.scatterlayer .trace')[0].querySelector('path.js-line'),
                      temp: gd.querySelectorAll('.scatterlayer .trace')[1].querySelector('path.js-line'),
                      legend: gd.querySelectorAll('.legend .traces')[0].querySelector('path.js-line')});
const grad = (path) => { const m = /#([\w-]+)/.exec(path.style.stroke); return m && /^url/.test(path.style.stroke) ? document.getElementById(m[1]) : null; };
const stops = (el) => Array.from(el.children).map(s => [parseFloat(s.getAttribute('offset')), s.getAttribute('stop-color')]);
const y = (v) => gd._fullLayout.yaxis.c2p(v);
const saved = () => (JSON.parse(localStorage.getItem('chartConfigs'))[0].gradients || {});
check('a line is one color until asked', !grad(paths().rate) && !grad(paths().legend));

// Edit chart -> swatch -> By value
Array.from(document.querySelectorAll('#chart-G .chart-header button')).find(b => /edit/i.test(b.title)).click();
await wait(200);
const pill = (name) => Array.from(document.querySelectorAll('#manage-charts-modal .series-pill')).find(p => p.textContent.includes(name));
const swatch = pill('d/dt').querySelector('.series-swatch');
swatch.click();
await wait(50);
let picker = document.querySelector('.color-picker');
const tab = (t) => Array.from(document.querySelector('.color-modes').querySelectorAll('button')).find(b => b.textContent === t);
check('the picker offers Solid and By value, on Solid', tab('Solid').getAttribute('aria-pressed') === 'true'
  && !picker.querySelector('.color-solid').hidden && picker.querySelector('.grad-panel').hidden);
tab('By value').click();
await wait(50);
check('By value colors the line at once', !!grad(paths().rate), paths().rate.style.stroke);
let el = grad(paths().rate);
check('…a vertical gradient in the chart’s own units', el.getAttribute('gradientUnits') === 'userSpaceOnUse'
  && near(+el.getAttribute('y1'), y(0.3)) && near(+el.getAttribute('y2'), y(-0.6)) && el.getAttribute('x1') === '0' && el.getAttribute('x2') === '0',
  [el.getAttribute('y1'), y(0.3), el.getAttribute('y2'), y(-0.6)]);
check('…green at the top, neutral at 0, red at the bottom', JSON.stringify(stops(el)) === JSON.stringify([[0, OK], [0.33333, MID], [1, BAD]]), stops(el));
check('…the other series stays one color', !grad(paths().temp));
const lg = grad(paths().legend);
check('…and its legend sample shows it, red to green', !!lg && stops(lg).map(s => s[1]).join() === [OK, MID, BAD].join()
  && +lg.getAttribute('x1') > +lg.getAttribute('x2'), lg && [stops(lg), lg.getAttribute('x1'), lg.getAttribute('x2')]);
check('…saved on the chart, by names that follow the theme', JSON.stringify(saved()) === JSON.stringify({fx_rate: {mid: 0, span: null, up: 'ok', down: 'bad'}}), saved());
check('…its swatch is the gradient', /linear-gradient/.test(swatch.style.background), swatch.style.background);
check('the picker stays open to tune it', !!document.querySelector('.color-picker') && tab('By value').getAttribute('aria-pressed') === 'true');
picker = document.querySelector('.color-picker');
const pr = picker.getBoundingClientRect();
check('…on screen', pr.left >= 0 && pr.right <= innerWidth + 0.5 && pr.top >= 0 && pr.bottom <= innerHeight + 0.5, [pr.left, pr.right, pr.top, pr.bottom, innerWidth, innerHeight]);

const chip = (t) => Array.from(picker.querySelectorAll('.grad-chip')).find(b => b.textContent === t);
const type = (sel, v) => { const i = picker.querySelector(sel); i.value = v; i.dispatchEvent(new Event('input', {bubbles: true})); };
chip('Hot / cold').click();
await wait(20);
check('Hot / cold: red above, blue below', stops(grad(paths().rate)).map(s => s[1]).join() === [BAD, MID, INFO].join(), stops(grad(paths().rate)));
chip('More is good').click();
type('.grad-mid', '0.1');
await wait(20);
check('Split at moves the neutral point', near(stops(grad(paths().rate))[1][0], 0.2 / 0.9, 0.001) && saved().fx_rate.mid === 0.1, stops(grad(paths().rate)));
type('.grad-mid', '');
await wait(20);
check('…an empty field keeps the last one', saved().fx_rate.mid === 0.1);
type('.grad-mid', '0');
type('.grad-span', '0.2');
await wait(20);
el = grad(paths().rate);
check('Full color ± : full that far from the split', near(+el.getAttribute('y1'), y(0.2)) && near(+el.getAttribute('y2'), y(-0.2)) && saved().fx_rate.span === 0.2,
  [el.getAttribute('y1'), y(0.2)]);
type('.grad-span', '');
await wait(20);
check('…empty is auto', saved().fx_rate.span === null && near(+grad(paths().rate).getAttribute('y2'), y(-0.6)));
chip('Custom').click();
await wait(20);
const up = picker.querySelectorAll('.grad-custom input')[0];
check('Custom offers both colors, starting from the preset’s', !picker.querySelector('.grad-custom').hidden && up.value === OK, up.value);
up.value = '#ffd000';
up.dispatchEvent(new Event('input', {bubbles: true}));
await wait(20);
check('…a picked color is used', stops(grad(paths().rate))[0][1] === '#ffd000' && saved().fx_rate.up === '#ffd000', stops(grad(paths().rate)));
chip('More is good').click();
await wait(20);

// typing on a phone scrolls the page to the field: that mustn't close it
const mid = picker.querySelector('.grad-mid');
mid.focus();
window.dispatchEvent(new Event('scroll'));
check('a scroll while typing keeps the picker', !!document.querySelector('.color-picker'));
picker.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
await wait(20);
check('Escape closes it, keeping the gradient', !document.querySelector('.color-picker') && !!grad(paths().rate));
document.querySelector('#manage-charts-modal .modal-close').click();
await wait(50);

// every redraw puts Plotly's plain stroke back: the gradient follows, in the new pixels
await Plotly.relayout(gd, {'yaxis.range': [-1, 1]});
await wait(50);
el = grad(paths().rate);
check('after a zoom the gradient follows the axis', !!el && near(+el.getAttribute('y1'), y(0.3)) && near(+el.getAttribute('y2'), y(-0.6)),
  el && [el.getAttribute('y1'), y(0.3)]);
await Plotly.relayout(gd, {'yaxis.autorange': true});
await updateCharts(true);
await wait(50);
check('…and a refresh', !!grad(paths().rate) && !grad(paths().temp));

// the readout: the value's dot in the value's color
const main = gd.querySelector('.main-svg').getBoundingClientRect();
const fl = gd._fullLayout;
const cx = main.left + fl.xaxis._offset + fl.xaxis._length * 0.02;
const cy = main.top + fl.yaxis._offset + fl.yaxis._length * 0.5;
const over = document.elementFromPoint(cx, cy) || gd;
over.dispatchEvent(new PointerEvent('pointermove', {bubbles: true, cancelable: true, pointerId: 1, pointerType: 'mouse', isPrimary: true, clientX: cx, clientY: cy, buttons: 0}));
await wait(50);
const dot = gd.querySelector('.chart-readout-dot');
const value = parseFloat((gd.querySelector('.chart-readout-val') || {}).textContent);
const want = G.colorAt(g0, value, -0.6, 0.3);
check('the readout’s dot has the color of its value', !!dot && value < -0.5 && dot.style.getPropertyValue('--c') === want && want !== OK && want !== MID,
  [value, dot && dot.style.getPropertyValue('--c'), want]);

// a renamed series keeps its gradient
Cockpit.applySeriesRenameMap({fx_rate: 'fx_new'});
check('a rename moves it to the new id', !!saved().fx_new && !saved().fx_rate, saved());
"""


@needs_chromium
@pytest.mark.parametrize('width', [1240, 600])
def test_a_line_colored_by_its_value_on_charts(tmp_path, width):
    _assert_all(_run(_page('charts.html', CHART_STUB, CHART_TEST, tmp_path, 'charts'), width, 1000))


SOLID_TEST = r"""
const gd = document.getElementById('chart-plot-G');
const line = () => gd.querySelector('.scatterlayer .trace path.js-line');
await wait(50);
check('a saved gradient is drawn on load', /^url\("#value-G-fx_rate"\)$/.test(line().style.stroke), line().style.stroke);
Array.from(document.querySelectorAll('#chart-G .chart-header button')).find(b => /edit/i.test(b.title)).click();
await wait(200);
const swatch = document.querySelector('#manage-charts-modal .series-swatch');
swatch.click();
await wait(50);
const tabs = Array.from(document.querySelectorAll('.color-modes button'));
check('the picker opens on By value', tabs[1].getAttribute('aria-pressed') === 'true' && document.querySelector('.color-solid').hidden
  && document.querySelector('.grad-mid').value === '0.1');
tabs[0].click();
await wait(50);
check('Solid goes back to one color', !/^url/.test(line().style.stroke) && !JSON.parse(localStorage.getItem('chartConfigs'))[0].gradients
  && !/gradient/.test(swatch.style.background), line().style.stroke);
"""


@needs_chromium
def test_a_saved_gradient_draws_and_goes(tmp_path):
    seed = ("<script>localStorage.setItem('chartConfigs', JSON.stringify([{id: 'G', name: 'C', seriesIds: ['fx_rate'], nameManuallySet: true,"
            " gradients: {fx_rate: {mid: 0.1, span: null, up: 'ok', down: 'bad'}}}]));</script>")
    _assert_all(_run(_page('charts.html', seed + CHART_STUB, SOLID_TEST, tmp_path, 'charts'), 1240, 1000))


TILE_TEST = r"""
await wait(3000);
const SHOP = 'shop_bme280temppressurehumidity_temperature';
const tile = document.querySelector(`#sensor-data > .sensor-item[data-sort-id="${SHOP}"]`);
const line = tile.querySelector('path.line'), area = tile.querySelector('path.area');
const size = (sel) => parseFloat(getComputedStyle(tile.querySelector(sel)).fontSize);
check('the tile text is a bit smaller', size('.sensor-value') === 20 && size('.sensor-name') === 11.5 && size('.sensor-minmax') === 10.5,
  [size('.sensor-value'), size('.sensor-name'), size('.sensor-minmax')]);
const sw = tile.querySelector('.sensor-swatch');
sw.click();
await wait(50);
const tab = (t) => Array.from(document.querySelectorAll('.color-modes button')).find(b => b.textContent === t);
tab('By value').click();
await wait(50);
const id = (/#([\w-]+)/.exec(line.style.stroke) || [])[1];
const el = id && document.getElementById(id);
check('By value colors the tile’s line and fill', !!el && /^url/.test(area.style.fill) && area.style.fillOpacity === '0.16', [line.style.stroke, area.style.fill]);
// the readings run 40.0-43.0 on a 40-44 axis; the split starts at a round number near their middle
const y = v => 40 * (1 - (v - 40) / 4);
check('…full at its highest and lowest readings, on the tile’s axis', Math.abs(+el.getAttribute('y1') - y(43)) < 0.2 && Math.abs(+el.getAttribute('y2') - y(40)) < 0.2,
  [el.getAttribute('y1'), y(43), el.getAttribute('y2'), y(40)]);
check('…saved for the sensor, synced', JSON.parse(localStorage.getItem('monitor.sensorGradients'))[SHOP].mid >= 41 && JSON.parse(localStorage.getItem('monitor.sensorGradients'))[SHOP].mid <= 42,
  localStorage.getItem('monitor.sensorGradients'));
check('…its dot shows the gradient', /gradient/.test(sw.style.background), sw.style.background);
const other = document.querySelectorAll('#sensor-data > .sensor-item')[0];
check('…only that tile', !other.querySelector('path.line').style.stroke);
await updateSensorSparks();
await wait(30);
check('a refresh keeps it', /^url/.test(line.style.stroke));
tab('Solid').click();
await wait(30);
check('Solid goes back to the tile’s color', !line.style.stroke && !area.style.fill && !area.style.fillOpacity && !sw.style.background
  && localStorage.getItem('monitor.sensorGradients') === null, [line.style.stroke, area.style.fill, sw.style.background]);
"""


@needs_chromium
@pytest.mark.parametrize('width', [1280, 500])
def test_a_sensor_tile_colored_by_its_value(tmp_path, width):
    assert FIX.is_dir()
    stub = MONITOR_STUB.replace('__FIX__', json.dumps(_fixtures())).replace('__RULES__', json.dumps({'rules': []}))
    _assert_all(_run(_page('monitor.html', stub, TILE_TEST, tmp_path, 'monitor'), width, 1000))
