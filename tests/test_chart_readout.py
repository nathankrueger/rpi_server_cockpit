"""
The chart readout (static/chart-readout.js) replaces Plotly's hover label on
the Charts page and Monitor's markets chart.

Plotly's label was the problem on phones: as big as the chart, and once a
tap raised it, it never went away (a touch has no mouseout). These drive the
real pages in headless Chromium with synthetic pointer events:

- mouse: follows the pointer, values are the data at the crosshair, the card
  stays inside the chart and off the crosshair and dots, gone on leave /
  press / Escape, refreshed in place by a redraw, one chart at a time;
- touch-first (matchMedia '(pointer: coarse)' stubbed): Plotly gets no drag
  mode (so a swipe can scroll the page) and no zoom/pan tools; a tap shows
  it and it fades after LINGER_MS; tapping the crosshair again, a tap
  elsewhere, a scroll or the browser taking the gesture dismisses it; a
  sideways drag or press-and-hold scrubs and holds the page still; a
  vertical swipe never shows it;
- phone width: the compact card along the top, under 60% of the chart.
"""
import json
import pathlib
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all
from tests import test_monitor_no_jump as monitor_harness

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SERIES = [
    {'id': 'in', 'name': 'Camper Inside', 'units': '°F', 'category': 'Temp'},
    {'id': 'out', 'name': 'Camper Outside', 'units': '°F', 'category': 'Temp'},
    {'id': 'fr', 'name': 'Fridge', 'units': '°F', 'category': 'Temp'},
    {'id': 'fz', 'name': 'Freezer', 'units': '°F', 'category': 'Temp'},
    {'id': 'mv', 'name': 'Battery', 'units': 'mV', 'category': 'Power'},
]

STUB = r"""
<style id="narrow">__NARROW__</style>
<script>
(function () {
  const SERIES = __SERIES__;
  if (__TOUCH__) {   // a phone: primary pointer coarse
    const mm = window.matchMedia.bind(window);
    window.matchMedia = q => /pointer:\s*coarse|hover:\s*none/.test(q)
      ? {matches: true, media: q, onchange: null, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {}}
      : mm(q);
  }
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'c0', name: 'Camper Temps', seriesIds: ['in', 'out', 'fr', 'fz'], nameManuallySet: true},
    {id: 'c1', name: 'Battery', seriesIds: ['mv'], nameManuallySet: true}]));
  const base = {in: 68, out: 41, fr: 37, fz: 4, mv: 12650};
  const amp = {in: 4, out: 9, fr: 1.5, fz: 2.5, mv: 220};
  window.__bump = 0;   // added to every value: a redraw with new data
  const reply = body => ({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/timeseries/list') return Promise.resolve(reply(SERIES));
    if (path === '/api/timeseries/data/batch') {
      const req = JSON.parse(opts.body);
      const now = Math.floor(Date.now() / 1000);
      const body = req.timeseries_ids.map((id, k) => Object.assign({}, SERIES.find(s => s.id === id), {
        data: Array.from({length: 288}, (_, i) => ({timestamp: now - (288 - i) * 300,
          value: +(base[id] + window.__bump + amp[id] * Math.sin(i / 40 + k) + amp[id] * 0.15 * Math.sin(i / 3 + k * 2)).toFixed(3)}))}));
      return Promise.resolve(reply(body));
    }
    if (path === '/api/ui_state') return Promise.resolve(reply({revision: 0, values: {}}));
    if (path === '/api/timeseries/renames') return Promise.resolve(reply({renames: [], seq: 0}));
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

# Shared by every scenario: finding things and pointing at them.
COMMON = r"""
const plots = () => [...document.querySelectorAll('.chart-wrapper .chart-plot[data-plotted="1"]')];
const layerOf = gd => gd.querySelector(':scope > .chart-readout');
const shown = gd => !!(layerOf(gd) && layerOf(gd).classList.contains('is-shown'));
const cardOf = gd => layerOf(gd).querySelector('.chart-readout-card');
const svgRect = gd => gd.querySelector('.svg-container').getBoundingClientRect();
// a client point at a fraction of the plot area
function at(gd, fx, fy) {
  const r = svgRect(gd), xa = gd._fullLayout.xaxis, ya = gd._fullLayout.yaxis;
  return {x: r.left + xa._offset + xa._length * fx, y: r.top + ya._offset + ya._length * fy};
}
function fire(type, pt, p, extra) {
  const target = document.elementFromPoint(p.x, p.y) || document.body;
  target.dispatchEvent(new PointerEvent(type, Object.assign({bubbles: true, cancelable: true, composed: true,
    pointerId: pt === 'mouse' ? 1 : 7, pointerType: pt, isPrimary: true, clientX: p.x, clientY: p.y, buttons: 0}, extra || {})));
  if (pt === 'mouse' && type === 'pointermove') {   // what a real mouse also sends (Plotly listens to these)
    target.dispatchEvent(new MouseEvent('mousemove', {bubbles: true, cancelable: true, clientX: p.x, clientY: p.y}));
  }
  return target;
}
function touchmoveOn(target) {            // the compat event the browser would send next
  const ev = new Event('touchmove', {bubbles: true, cancelable: true});
  target.dispatchEvent(ev);
  return ev.defaultPrevented;
}
const tap = async (gd, fx, fy) => { const p = at(gd, fx, fy); fire('pointerdown', 'touch', p); await wait(40); fire('pointerup', 'touch', p); await wait(30); };
const lineX = gd => { flush(); const r = layerOf(gd).querySelector('.chart-readout-line').getBoundingClientRect(); return r.left + r.width / 2; };
// transitions don't run under virtual time: finish them before measuring
const rect = el => { flush(); const r = el.getBoundingClientRect(); return {l: r.left, r: r.right, t: r.top, b: r.bottom, w: r.width, h: r.height}; };
const overlap = (a, b) => a.l < b.r && a.r > b.l && a.t < b.b && a.b > b.t;
// The values at the crosshair, worked out from the data (not the readout's
// own lookup): per trace, the point whose pixel x is nearest the line.
function expected(gd) {
  const r = svgRect(gd), xa = gd._fullLayout.xaxis, ya = gd._fullLayout.yaxis, x = lineX(gd);
  return gd.data.map(t => {
    let best = -1, bestD = Infinity;
    t.x.forEach((v, j) => { const d = Math.abs(r.left + xa._offset + xa.d2p(v) - x); if (d < bestD) { bestD = d; best = j; } });
    return {name: t.name, y: t.y[best], date: t.x[best], d: bestD,
            px: r.left + xa._offset + xa.d2p(t.x[best]), py: r.top + ya._offset + ya.d2p(t.y[best])};
  });
}
function readout(gd) {
  const l = layerOf(gd);
  return {time: l.querySelector('.chart-readout-time').textContent,
          rows: [...l.querySelectorAll('.chart-readout-row')].map(r => ({
            name: r.querySelector('.chart-readout-name').textContent,
            val: r.querySelector('.chart-readout-val').textContent}))};
}
function valuesMatch(gd, label) {
  const want = expected(gd), got = readout(gd);
  const units = t => (t.meta && t.meta.units) || '';
  const ok = want.length === got.rows.length && want.every((w, i) =>
    w.d <= 1.5 && got.rows[i].name === w.name && got.rows[i].val === w.y.toFixed(2) + units(gd.data[i]));
  check(label + ': values are the data at the crosshair', ok, {want: want.map(w => [w.name, w.y, w.d]), got});
  const clock = want[0].date.toLocaleTimeString([], {hour: 'numeric', minute: '2-digit'});
  check(label + ': header is the time there', got.time.includes(clock), {time: got.time, clock});
  const dots = [...layerOf(gd).querySelectorAll('.chart-readout-dot')];
  check(label + ': a dot on each series at its value', dots.length === want.length && dots.every((d, i) => {
    const r = d.getBoundingClientRect();
    return !d.hidden && Math.abs(r.left + r.width / 2 - want[i].px) < 1.5 && Math.abs(r.top + r.height / 2 - want[i].py) < 1.5;
  }), dots.map(d => rect(d)));
}
function cardPlaced(gd, label) {
  const c = rect(cardOf(gd)), g = rect(gd), x = lineX(gd);
  check(label + ': card inside the chart', c.l >= g.l && c.r <= g.r && c.t >= g.t && c.b <= g.b, {c, g});
  check(label + ': card off the crosshair', c.r < x || c.l > x, {c, x});
  const dots = [...layerOf(gd).querySelectorAll('.chart-readout-dot')].filter(d => !d.hidden).map(rect);
  check(label + ': card covers no dot', !dots.some(d => overlap(d, c)), {c, dots});
}
await wait(1500);
"""

MOUSE = r"""
const [multi, single] = plots();
check('two charts drawn', plots().length === 2);
check('mouse-first device', ChartReadout.touchFirst === false);
check('Plotly hover is off', multi._fullLayout.hovermode === false && multi._fullLayout.dragmode === 'zoom');

let p = at(multi, 0.6, 0.5);
fire('pointermove', 'mouse', p);
await wait(30);
check('pointing shows the readout', shown(multi));
check('Plotly draws no hover label of its own', multi.querySelectorAll('.hoverlayer > *').length === 0,
      multi.querySelector('.hoverlayer') && multi.querySelector('.hoverlayer').innerHTML.slice(0, 200));
check('the readout is not inside Plotly\'s DOM (its CSS resets divs)', !layerOf(multi).closest('.plotly'));
valuesMatch(multi, 'mouse');
cardPlaced(multi, 'mouse');
{
  const c = rect(cardOf(multi));
  check('a mouse\'s card sits level with the pointer', Math.abs((c.t + c.b) / 2 - p.y) < 2, {c, y: p.y});
  check('four rows, full card', !cardOf(multi).classList.contains('is-single') && readout(multi).rows.length === 4);
}

// near the right edge the card goes left of the crosshair
p = at(multi, 0.97, 0.3);
fire('pointermove', 'mouse', p);
await wait(250);
valuesMatch(multi, 'right edge');
cardPlaced(multi, 'right edge');
check('right edge: card on the left', rect(cardOf(multi)).r < lineX(multi));

// a redraw keeps it up and re-reads the values in place
p = at(multi, 0.4, 0.5);
fire('pointermove', 'mouse', p);
await wait(30);
const before = readout(multi);
window.__bump = 10;
await updateCharts();
await wait(100);
check('a redraw keeps it up', shown(multi));
const after = readout(multi);
check('a redraw re-reads the values', after.rows.every((r, i) => r.val !== before.rows[i].val), {before, after});
valuesMatch(multi, 'after redraw');

// gone on leave, on a press (a zoom drag starts), on Escape
multi.dispatchEvent(new PointerEvent('pointerleave', {pointerType: 'mouse', clientX: 0, clientY: 0}));
await wait(30);
check('leaving hides it', !shown(multi));
fire('pointermove', 'mouse', at(multi, 0.5, 0.5));
fire('pointerdown', 'mouse', at(multi, 0.5, 0.5), {buttons: 1});
await wait(30);
check('a press hides it', !shown(multi));
fire('pointerup', 'mouse', at(multi, 0.5, 0.5));
fire('pointermove', 'mouse', at(multi, 0.5, 0.5));
document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
await wait(30);
check('Escape hides it', !shown(multi));
fire('pointermove', 'mouse', at(multi, 0.5, 0.5));
fire('pointermove', 'mouse', {x: svgRect(multi).left + 4, y: at(multi, 0.5, 0.5).y});
check('over the axis margin it hides', !shown(multi));

// one chart at a time; a single series gets the headline card
fire('pointermove', 'mouse', at(multi, 0.5, 0.5));
fire('pointermove', 'mouse', at(single, 0.3, 0.5));
await wait(30);
check('only one readout at a time', shown(single) && !shown(multi));
check('one series: headline card', cardOf(single).classList.contains('is-single') && readout(single).rows.length === 1);
valuesMatch(single, 'single');
cardPlaced(single, 'single');
"""

TOUCH = r"""
const [multi, single] = plots();
check('touch-first device', ChartReadout.touchFirst === true);
check('Plotly gets no drag mode (a swipe scrolls the page)', multi._fullLayout.dragmode === false && multi._fullLayout.hovermode === false,
      {dragmode: multi._fullLayout.dragmode});
check('no box-zoom / pan tools', !multi.querySelector('.modebar-btn[data-val="zoom"]') && !multi.querySelector('.modebar-btn[data-val="pan"]')
      && !!multi.querySelector('.modebar-btn[data-attr="zoom"]'));

// tap: up, then gone by itself
await tap(multi, 0.55, 0.5);
check('a tap shows it', shown(multi));
check('Plotly draws no hover label of its own', multi.querySelectorAll('.hoverlayer > *').length === 0);
valuesMatch(multi, 'tap');
cardPlaced(multi, 'tap');
check('a finger\'s card runs along the top of the plot', Math.abs(rect(cardOf(multi)).t - at(multi, 0, 0).y) <= 8,
      {card: rect(cardOf(multi)), top: at(multi, 0, 0).y});
check('the modebar steps aside meanwhile', multi.classList.contains('is-touch-reading'));
await wait(2500);
check('still up a moment later', shown(multi));
await wait(1500);
check('then it fades by itself', !shown(multi) && !multi.classList.contains('is-touch-reading'));

// tap the crosshair again: dismissed
await tap(multi, 0.55, 0.5);
await tap(multi, 0.555, 0.6);
check('tapping the crosshair again dismisses it', !shown(multi));

// tap elsewhere on the chart: it moves there
await tap(multi, 0.3, 0.5);
const x1 = lineX(multi);
await tap(multi, 0.7, 0.5);
await wait(300);
check('a tap elsewhere moves it', shown(multi) && Math.abs(lineX(multi) - at(multi, 0.7, 0).x) < 6 && lineX(multi) > x1 + 50,
      {x1, x2: lineX(multi)});
valuesMatch(multi, 'moved');

// dismissed by a tap outside the chart, a scroll, or another chart
fire('pointerdown', 'touch', {x: 5, y: 5});
check('a tap outside dismisses it', !shown(multi));
await tap(multi, 0.5, 0.5);
window.dispatchEvent(new Event('scroll'));
check('a scroll dismisses it', !shown(multi));
await tap(multi, 0.5, 0.5);
await tap(single, 0.5, 0.5);
check('a tap on another chart moves it there', shown(single) && !shown(multi));
fire('pointerdown', 'touch', {x: 5, y: 5});

// a vertical swipe is the browser's scroll: never shows, never blocks it
{
  const p = at(multi, 0.5, 0.3);
  const t = fire('pointerdown', 'touch', p);
  fire('pointermove', 'touch', {x: p.x + 2, y: p.y + 14});
  const blocked = touchmoveOn(t);
  fire('pointercancel', 'touch', {x: p.x + 2, y: p.y + 14});
  await wait(400);
  check('a vertical swipe never shows it', !shown(multi));
  check('...and is left to the browser', !blocked);
}

// a sideways drag scrubs, holding the page still
{
  const a = at(multi, 0.25, 0.5);
  const t = fire('pointerdown', 'touch', a);
  let blocked = false;
  for (let i = 1; i <= 10; i++) {
    fire('pointermove', 'touch', {x: a.x + (at(multi, 0.75, 0).x - a.x) * i / 10, y: a.y + i});
    blocked = touchmoveOn(t);
  }
  check('a sideways drag scrubs', shown(multi) && Math.abs(lineX(multi) - at(multi, 0.75, 0).x) < 6, {x: lineX(multi)});
  check('...and holds the page still', blocked);
  valuesMatch(multi, 'scrub');
  cardPlaced(multi, 'scrub');
  fire('pointerup', 'touch', at(multi, 0.75, 0.5));
  await wait(1000);
  check('after the scrub it lingers', shown(multi));
  fire('pointerdown', 'touch', {x: 5, y: 5});
}

// press and hold, then drag in any direction: scrubs
{
  const a = at(multi, 0.4, 0.5);
  const t = fire('pointerdown', 'touch', a);
  await wait(350);
  check('press and hold shows it', shown(multi));
  fire('pointermove', 'touch', {x: a.x + 30, y: a.y + 60});
  check('...then a drag (even vertical) scrubs', touchmoveOn(t) && Math.abs(lineX(multi) - (a.x + 30)) < 6);
  fire('pointerdown', 'touch', a, {pointerId: 8, isPrimary: false});
  check('a second finger (a pinch) dismisses it', !shown(multi));
  fire('pointercancel', 'touch', a);
}
"""

NARROW = r"""
const [multi, single] = plots();
const width = multi.getBoundingClientRect().width;
check('a phone-width chart', width < 400, width);
for (const fx of [0.05, 0.3, 0.5, 0.7, 0.95]) {
  await tap(multi, fx, 0.5);
  const c = rect(cardOf(multi));
  check(`at ${fx}: compact card`, layerOf(multi).classList.contains('is-compact') && c.w <= 0.6 * svgRect(multi).width + 1, {w: c.w, width});
  cardPlaced(multi, `at ${fx}`);
  valuesMatch(multi, `at ${fx}`);
  fire('pointerdown', 'touch', {x: 5, y: 5});
}
await tap(single, 0.5, 0.5);
cardPlaced(single, 'single');
// a compact card drops the words every series name shares
const names = n => JSON.stringify(ChartReadout.shortNames(n));
check('shared words dropped', names(['Camper Interior Temperature', 'Shop Temperature', 'Camper Plumbing Closet Temperature'])
  === JSON.stringify(['Camper Interior', 'Shop', 'Camper Plumbing Closet']));
check('shared leading words too', names(['Camper Inside', 'Camper Outside']) === JSON.stringify(['Inside', 'Outside']));
check('...but never down to a number', names(['Temp 1', 'Temp 2']) === JSON.stringify(['Temp 1', 'Temp 2']));
check('...and every name keeps a word', names(['Shop', 'Shop Temperature']) === JSON.stringify(['Shop', 'Shop Temperature']));
check('one series keeps its name', names(['Battery Voltage']) === JSON.stringify(['Battery Voltage']));
"""


def _render(tmp_path, test, touch=False, narrow=''):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    stub = (STUB.replace('__SERIES__', json.dumps(SERIES)).replace('__TOUCH__', 'true' if touch else 'false')
            .replace('__NARROW__', narrow))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {COMMON}\n{test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_mouse_readout(tmp_path):
    _assert_all(_run(_render(tmp_path, MOUSE), 1240, 1100))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_touch_readout(tmp_path):
    _assert_all(_run(_render(tmp_path, TOUCH, touch=True), 1240, 1100))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_phone_width_readout(tmp_path):
    _assert_all(_run(_render(tmp_path, NARROW, touch=True, narrow='#charts-container { max-width: 370px; }'), 1240, 1100))


MONITOR = r"""
for (let i = 0; i < 40 && !document.querySelector('#stock-chart .main-svg'); i++) await wait(100);
const gd = document.getElementById('stock-chart');
check('markets chart drawn', !!gd.querySelector('.main-svg'));
check('Plotly hover is off', gd._fullLayout.hovermode === false);
const r = gd.querySelector('.svg-container').getBoundingClientRect();
const xa = gd._fullLayout.xaxis, ya = gd._fullLayout.yaxis;
const p = {x: r.left + xa._offset + xa._length * 0.5, y: r.top + ya._offset + ya._length * 0.5};
const target = document.elementFromPoint(p.x, p.y);
target.dispatchEvent(new PointerEvent('pointermove', {bubbles: true, pointerType: 'mouse', pointerId: 1, isPrimary: true, clientX: p.x, clientY: p.y}));
await wait(30);
const layer = gd.querySelector(':scope > .chart-readout');
check('pointing shows the readout', !!layer && layer.classList.contains('is-shown'));
const line = layer.querySelector('.chart-readout-line').getBoundingClientRect();
const lx = line.left + line.width / 2;
const t0 = gd.data[0];
let j = 0, best = Infinity;
t0.x.forEach((v, k) => { const d = Math.abs(r.left + xa._offset + xa.d2p(v) - lx); if (d < best) { best = d; j = k; } });
check('header is the date label there', layer.querySelector('.chart-readout-time').textContent === t0.text[j],
      {got: layer.querySelector('.chart-readout-time').textContent, want: t0.text[j]});
const vals = [...layer.querySelectorAll('.chart-readout-val')];
check('a row per symbol, as signed percentages, colored by direction', vals.length === gd.data.length && vals.every((v, i) => {
  const y = gd.data[i].y[j];
  return v.textContent === `${y >= 0 ? '+' : ''}${y.toFixed(2)}%` && v.dataset.tone === (y >= 0 ? 'up' : 'down');
}), vals.map(v => [v.textContent, v.dataset.tone]));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_monitor_markets_readout(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('monitor.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    stub = monitor_harness.STUB.replace('__FIX__', json.dumps(monitor_harness._fixtures()))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {MONITOR} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'monitor.html'
    page.write_text(html)
    _assert_all(_run(page, 1240, 1100))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_real_touch_scrolls_the_page_and_scrubs(tmp_path):
    """Real touch input (DevTools Input.dispatchTouchEvent, touch emulation on,
    which also makes '(pointer: coarse)' match), so the browser's own scrolling
    and touch-action decide: synthetic PointerEvents can't show that a swipe
    scrolls. Before this, a swipe that started on a chart scrolled 0px
    (Plotly's zoom mode cancels touchstart), and a tap's label stayed up."""
    import sys
    import time
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        from bench_page_load import CDP
    finally:
        sys.path.pop(0)
    page = _render(tmp_path, '')
    cdp = CDP(CHROMIUM)
    try:
        target = cdp.send('Target.createTarget', {'url': 'about:blank'})['targetId']
        s = cdp.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
        cdp.send('Emulation.setDeviceMetricsOverride',
                 {'width': 390, 'height': 760, 'deviceScaleFactor': 2, 'mobile': True}, session=s)
        cdp.send('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5}, session=s)
        cdp.send('Page.navigate', {'url': page.as_uri()}, session=s)

        def ev(expr):
            return cdp.send('Runtime.evaluate', {'expression': expr, 'returnByValue': True}, session=s)['result'].get('value')

        def touch(kind, x=0, y=0):
            points = [] if kind == 'touchEnd' else [{'x': x, 'y': y, 'id': 1}]
            cdp.send('Input.dispatchTouchEvent', {'type': kind, 'touchPoints': points}, session=s)

        def drag(a, b, steps=12):
            for i in range(1, steps + 1):
                touch('touchMove', a[0] + (b[0] - a[0]) * i / steps, a[1] + (b[1] - a[1]) * i / steps)
                time.sleep(0.016)

        def pt(fx, fy):
            return ev(f"""(() => {{ const gd = document.querySelector('.chart-plot');
                const r = gd.querySelector('.svg-container').getBoundingClientRect();
                const xa = gd._fullLayout.xaxis, ya = gd._fullLayout.yaxis;
                return [r.left + xa._offset + xa._length * {fx}, r.top + ya._offset + ya._length * {fy}]; }})()""")

        def to_chart():
            ev("scrollTo(0, document.querySelector('.chart-plot').getBoundingClientRect().top + scrollY - 80)")
            time.sleep(0.4)

        shown = "!!document.querySelector('.chart-plot > .chart-readout.is-shown')"
        line_x = "document.querySelector('.chart-plot .chart-readout-line').getBoundingClientRect().left"

        deadline = time.monotonic() + 30
        while ev("document.querySelectorAll('.chart-plot[data-plotted=\"1\"]').length") != 2:
            assert time.monotonic() < deadline, 'charts never drew'
            time.sleep(0.2)
        assert ev('ChartReadout.touchFirst') is True
        assert ev("document.querySelector('.chart-plot')._fullLayout.dragmode") is False

        to_chart()
        y0 = ev('scrollY')
        a = pt(0.5, 0.7)
        touch('touchStart', *a)
        drag(a, (a[0] + 4, a[1] - 220))
        touch('touchEnd')
        time.sleep(0.6)
        assert ev('scrollY') - y0 > 100, 'a vertical swipe on a chart must scroll the page'
        assert not ev(shown), 'a vertical swipe must not show the readout'

        to_chart()
        y0 = ev('scrollY')
        a, b = pt(0.2, 0.5), pt(0.8, 0.55)
        touch('touchStart', *a)
        drag(a, b)
        assert ev(shown), 'a sideways drag scrubs'
        assert abs(ev(line_x) - b[0]) < 3, 'the crosshair follows the finger'
        assert ev('scrollY') == y0, 'the page holds still while scrubbing'
        touch('touchEnd')
        time.sleep(1.0)
        assert ev(shown), 'it lingers after the finger lifts'
        time.sleep(3.0)
        assert not ev(shown), 'then fades by itself'

        y0 = ev('scrollY')
        a = pt(0.5, 0.5)
        touch('touchStart', *a)
        time.sleep(0.45)
        assert ev(shown), 'press and hold shows it'
        drag(a, (a[0] + 27, a[1] - 135), steps=9)
        assert ev('scrollY') == y0, 'after a hold, even a vertical drag scrubs'
        touch('touchEnd')
        assert ev("document.querySelectorAll('.hoverlayer > *').length") == 0, 'no Plotly hover label'
    finally:
        cdp.close()
