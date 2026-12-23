"""
A chart's room goes to its plot (static/charts.js syncLegend / chartForm).

On a phone a five-series chart was mostly chrome: Plotly's legend put one full
name per line, its toolbar lay over the newest data, "2026" ran into the
legend, and a height saved on the desktop left the plot 97 px of a 320 px card.

Real charts.html in headless Chromium at a phone-like and a desktop width: the
legend's size, names and values, the plot's height, the toolbar, the date
labels, and switching series off and on (with their forecast and alert line).
"""
import json
import shutil

import pytest

from tests.test_gradients import _page
from tests.test_sortable import _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
needs_chromium = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

STUB = r"""
<script>
(function () {
  const t = (id, name, units) => ({id, name, units: units || '°F', category: 'Camper'});
  const META = Object.fromEntries([
    t('in', 'Camper Interior Temperature'), t('shop', 'Shop Temperature'), t('closet', 'Camper Plumbing Closet Temperature'),
    t('base', 'Camper Basement Temperature'), t('out', 'Weather station Outdoor Temperature'),
    t('mv', 'Closet Voltage', 'mV'), t('rssi', 'Closet Signal', 'dBm')].map(m => [m.id, m]));
  const LEVEL = {in: 70, shop: 36, closet: 40, base: 44, out: 25, mv: 3930, rssi: -99};
  const DAY = 86400;
  window.__bump = 0;
  localStorage.setItem('cockpit.theme', 'graphite');
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('cockpit.charts.range', String(31 * DAY));
  localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'T', name: 'Camper Temps', seriesIds: ['in', 'shop', 'closet', 'base', 'out'], nameManuallySet: true,
     analyses: [{id: 'a', type: 'weather', seriesId: 'closet', params: {}}]},
    {id: 'M', name: 'Mixed', seriesIds: ['mv', 'rssi'], nameManuallySet: true},
    {id: 'S', name: 'Single', seriesIds: ['in'], nameManuallySet: true}]));
  localStorage.setItem('cockpit.layout.full.charts.charts', JSON.stringify({order: [], sizes: {T: {w: 12, h: 320}}}));  // set on a desktop
  const reply = body => Promise.resolve({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    const now = Date.now() / 1000;
    if (path === '/api/timeseries/list') return reply(Object.values(META));
    if (path === '/api/timeseries/data/batch') return reply(JSON.parse(opts.body).timeseries_ids.map((id) =>
      Object.assign({}, META[id], {data: Array.from({length: 200}, (_, i) => ({timestamp: now - (199 - i) * 31 * DAY / 200,
        value: LEVEL[id] + (id === 'rssi' ? i % 3 : 4 * Math.sin(i / 9)) + window.__bump}))})));
    if (path === '/api/timeseries/analyses') return reply({analyses: [{type: 'weather', label: 'Predict', icon: 'trend-up', description: '', units: ['°F'], units_help: ''}]});
    if (path === '/api/timeseries/analyze') return reply({results: JSON.parse(opts.body).items.map(() => ({
      type: 'weather', series_id: 'closet', series_name: 'Closet', units: '°F', state: 'ok', tone: 'info', headline: ['Low 39'], summary: [], stats: [], notes: [], fields: [],
      chart: {history: [], forecast: Array.from({length: 40}, (_, i) => [now + i * 6 * 3600, 40])}}))});
    if (path === '/api/notify/rules') return reply({rules: [{id: 'r', name: 'Closet cold', enabled: true, series: ['closet'], condition: {op: 'below', value: 38}, status: {}}]});
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0});
    if (path === '/api/ui_state') return reply({revision: 0, values: {}});
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

JS = r"""
const NARROW = __NARROW__;
await wait(800);
const card = id => document.getElementById('chart-' + id);
const gd = id => document.getElementById('chart-plot-' + id);
const legend = id => card(id).querySelector('.chart-legend');
const keys = id => [...legend(id).querySelectorAll('.chart-key')];
const key = (id, s) => legend(id).querySelector(`[data-key="${s}"]`);
const names = id => keys(id).map(k => k.querySelector('.chart-key-name').textContent);
const area = id => gd(id)._fullLayout.yaxis._length;
const drawn = id => gd(id).data.filter(t => t.meta && t.meta.id).map(t => t.meta.id);
const forecasts = id => gd(id).data.filter(t => t.line && t.line.dash === 'dash').length;
const lines = id => (gd(id).layout.shapes || []).length;
const visible = el => !!el && getComputedStyle(el).display !== 'none' && !!el.getClientRects().length;
const click = (el, detail) => el.dispatchEvent(new MouseEvent('click', {bubbles: true, detail}));

// --- its size
check('Plotly draws no legend of its own', !document.querySelector('.chart-plot .legend'));
const lh = legend('T').getBoundingClientRect().height;
check('five series take two small rows at most', keys('T').length === 5 && lh <= (NARROW ? 36 : 20), lh);
check('…in small type', parseFloat(getComputedStyle(keys('T')[0]).fontSize) <= 11, getComputedStyle(keys('T')[0]).fontSize);
check('…all inside the card', keys('T').every(k => k.getBoundingClientRect().right <= card('T').getBoundingClientRect().right - 8));
check('names lose what they share' + (NARROW ? ' and what the title says' : ''), JSON.stringify(names('T')) === JSON.stringify(NARROW
  ? ['Interior', 'Shop', 'Plumbing Closet', 'Basement', 'Weather station Outdoor']
  : ['Camper Interior', 'Shop', 'Camper Plumbing Closet', 'Camper Basement', 'Weather station Outdoor']), names('T'));
check('…the tooltip has the whole one', key('T', 'base').title.startsWith('Camper Basement Temperature'), key('T', 'base').title);
const last = id => gd('T').data.find(t => t.meta && t.meta.id === id).y.at(-1);
check('each has its latest value', ['in', 'shop', 'out'].every(id => key('T', id).querySelector('.chart-key-num').textContent === last(id).toFixed(1)));
check('a shared unit is said ' + (NARROW ? 'once' : 'with each'), legend('T').querySelectorAll('.chart-key-unit').length === (NARROW ? 1 : 5));
check('different units: each its own', JSON.stringify(keys('M').map(k => k.querySelector('.chart-key-unit').textContent)) === '["mV","dBm"]');
check('whole numbers get no decimals', /^-\d+$/.test(key('M', 'rssi').querySelector('.chart-key-num').textContent), key('M', 'rssi').textContent);
const only = legend('S').querySelector('.chart-key');
check('a single series is labelled too, with its whole name', visible(only) && keys('S').length === 1 && only.textContent === 'Camper Interior Temperature'
  && only.querySelector('.chart-key-swatch').getBoundingClientRect().width > 0, legend('S').innerHTML);
check('…not a button: the header has its value, and there is nothing to switch to', only.tagName === 'SPAN' && /°F/.test(card('S').querySelector('.chart-meta').textContent));
click(only, 1);
await wait(50);
check('…clicking it changes nothing', drawn('S').join() === 'in', drawn('S'));

// --- the plot gets the room
const h0 = card('T').offsetHeight;
if (NARROW) check('a height from the desktop doesn’t squeeze the plot', area('T') >= 200 && h0 > 320, [area('T'), h0]);
else check('a desktop keeps the height it was given', h0 === 320 && area('T') >= 170, [area('T'), h0]);
check('the figure is exactly its box', Math.abs(gd('T')._fullLayout.width - gd('T').clientWidth) <= 1 && Math.abs(gd('T')._fullLayout.height - gd('T').clientHeight) <= 1);
const ticks = [...gd('T').querySelectorAll('.xtick text')].map(t => t.textContent);
check('days are labelled without a year', ticks.length >= 2 && ticks.every(t => /^[A-Z][a-z]{2} \d{1,2}$/.test(t)), ticks);

// --- the toolbar
const bar = id => gd(id).querySelector('.modebar-container');
if (NARROW) {
  check('no toolbar over a narrow chart', !visible(bar('T')));
  await Plotly.relayout(gd('T'), {'yaxis.range': [30, 50]});
  await wait(100);
  const btns = [...gd('T').querySelectorAll('.modebar-btn')].filter(visible).map(b => b.dataset.val);
  check('zoomed in, only the way back', visible(bar('T')) && btns.join() === 'reset', btns);
  await Plotly.relayout(gd('T'), {'yaxis.autorange': true});
  await wait(100);
  check('…and gone with the zoom', !visible(bar('T')));
} else check('a wide chart has its toolbar', visible(bar('T')));
card('T').querySelector('.fullscreen-btn').click();
await wait(600);
const full = card('T').getBoundingClientRect();
check('fullscreen fills the screen', full.height > innerHeight - 40 && area('T') > innerHeight * 0.6, [full.height, innerHeight, area('T')]);
check('…with the toolbar', visible(bar('T')) && gd('T').querySelectorAll('.modebar-btn').length > 3);
if (NARROW) {
  const top = gd('T').querySelector('.main-svg').getBoundingClientRect().top + gd('T')._fullLayout.yaxis._offset;
  check('…above the data', bar('T').querySelector('.modebar').getBoundingClientRect().bottom <= top + 1);
}
card('T').querySelector('.fullscreen-btn').click();
await wait(600);
check('…and back', card('T').offsetHeight === h0 && Math.abs(gd('T')._fullLayout.height - gd('T').clientHeight) <= 1, [card('T').offsetHeight, h0]);

// --- a refresh: same nodes, same height
const nodes = keys('T');
window.__bump = 3;
await updateCharts(true);
await wait(200);
check('a refresh updates values in place', keys('T').every((k, i) => k === nodes[i]) && key('T', 'in').querySelector('.chart-key-num').textContent === last('in').toFixed(1));
check('…and moves nothing', card('T').offsetHeight === h0 && Math.abs(legend('T').getBoundingClientRect().height - lh) < 0.5);

// --- off and on
check('all on, with a forecast and an alert line', drawn('T').length === 5 && forecasts('T') === 1 && lines('T') === 1, [drawn('T'), forecasts('T'), lines('T')]);
click(key('T', 'closet'), 1);
await wait(100);
check('a click switches one off, with its forecast and alert line', !drawn('T').includes('closet') && drawn('T').length === 4 && forecasts('T') === 0 && lines('T') === 0,
  [drawn('T'), forecasts('T'), lines('T')]);
check('…the legend keeps it, marked', key('T', 'closet').classList.contains('is-off') && key('T', 'closet').getAttribute('aria-pressed') === 'false');
await updateCharts(true);
await wait(200);
check('…through a refresh', !drawn('T').includes('closet') && forecasts('T') === 0);
click(key('T', 'closet'), 1);
await wait(100);
check('another click: back', drawn('T').length === 5 && forecasts('T') === 1 && lines('T') === 1);
const dbl = async (s) => { click(key('T', s), 1); click(key('T', s), 2); key('T', s).dispatchEvent(new MouseEvent('dblclick', {bubbles: true, detail: 2})); await wait(100); };
await dbl('out');
check('a double click: only this one', drawn('T').join() === 'out', drawn('T'));
await dbl('out');
check('…again: all of them', drawn('T').length === 5, drawn('T'));
await dbl('out');
click(key('T', 'out'), 1);
await wait(100);
check('switching the last one off brings all back', drawn('T').length === 5, drawn('T'));

// hide one, then take the others off the chart: it must not end up blank
click(key('T', 'in'), 1);
await wait(50);
chartConfigs.find(c => c.id === 'T').seriesIds = ['in'];
await updateCharts(true);
await wait(200);
check('a chart left with only a switched-off series shows it', drawn('T').join() === 'in' && legend('T').textContent === 'Camper Interior Temperature', [drawn('T'), legend('T').textContent]);
"""


@needs_chromium
@pytest.mark.parametrize('width, narrow', [(500, True), (1280, False)])
def test_the_plot_gets_the_room(tmp_path, width, narrow):
    _assert_all(_run(_page('charts.html', STUB, JS.replace('__NARROW__', json.dumps(narrow)), tmp_path, 'charts'), width, 1000))


@needs_chromium
def test_the_plot_follows_the_window(tmp_path):
    """In real time (DevTools protocol): a ResizeObserver, which never runs
    under virtual time, fits each plot to its box, and crossing the narrow
    width redraws it in the other form."""
    import pathlib
    import sys
    import time
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'scripts'))
    try:
        from bench_page_load import CDP
    finally:
        sys.path.pop(0)
    page = _page('charts.html', STUB, '', tmp_path, 'charts')
    cdp = CDP(CHROMIUM)
    try:
        target = cdp.send('Target.createTarget', {'url': 'about:blank'})['targetId']
        s = cdp.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']

        def ev(expr):
            return cdp.send('Runtime.evaluate', {'expression': expr, 'returnByValue': True}, session=s)['result'].get('value')

        def size(width):
            cdp.send('Emulation.setDeviceMetricsOverride',
                     {'width': width, 'height': 800, 'deviceScaleFactor': 1, 'mobile': False}, session=s)

        def settles(form, width):
            state = None
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline:
                state = ev("""(() => { const g = document.getElementById('chart-plot-T'), f = g && g._fullLayout;
                    return f && f.yaxis ? [innerWidth, g.dataset.form, Math.abs(f.width - g.clientWidth), Math.abs(f.height - g.clientHeight),
                      f.yaxis._length, document.documentElement.scrollWidth] : null; })()""")
                if state and state[0] == width and state[1] == form and state[2] <= 1 and state[3] <= 1:
                    return state
                time.sleep(0.1)
            raise AssertionError(f'never fitted {form} at {width}: {state}')

        size(390)
        cdp.send('Page.navigate', {'url': page.as_uri()}, session=s)
        phone = settles('narrow', 390)
        assert phone[4] >= 200 and phone[5] <= 390, phone
        size(900)
        settles('wide', 900)
        size(1300)
        settles('wide', 1300)
        size(390)
        assert settles('narrow', 390)[4] == pytest.approx(phone[4], abs=1)
    finally:
        cdp.close()


HOVERS = """<script>(() => {   // headless Chromium says it can't hover, and Plotly then shows its toolbar for good
  const mm = window.matchMedia.bind(window);
  window.matchMedia = q => /hover:\\s*none/.test(q) ? {matches: false, media: q, addEventListener() {}, removeEventListener() {}} : mm(q);
})();</script>"""


@needs_chromium
def test_the_toolbar_leaves_nothing_behind(tmp_path):
    """With a real pointer: away from a chart there's no toolbar and no box
    where it would be (Plotly hides its buttons, not the bar they're on)."""
    import pathlib
    import sys
    import time
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / 'scripts'))
    try:
        from bench_page_load import CDP
    finally:
        sys.path.pop(0)
    page = _page('charts.html', HOVERS + STUB, '', tmp_path, 'charts')
    cdp = CDP(CHROMIUM)
    try:
        target = cdp.send('Target.createTarget', {'url': 'about:blank'})['targetId']
        s = cdp.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']

        def ev(expr):
            return cdp.send('Runtime.evaluate', {'expression': expr, 'returnByValue': True, 'awaitPromise': True}, session=s)['result'].get('value')

        def mouse(x, y):
            cdp.send('Input.dispatchMouseEvent', {'type': 'mouseMoved', 'x': x, 'y': y}, session=s)

        def size(width):
            cdp.send('Emulation.setDeviceMetricsOverride', {'width': width, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False}, session=s)

        def drawn(form):
            deadline = time.monotonic() + 20
            while not ev(f"!!document.querySelector('#chart-plot-T[data-form={form}] .modebar-btn')"):
                assert time.monotonic() < deadline, f'never drew {form}'
                time.sleep(0.1)

        def bar():
            """[buttons' opacity, the bar's and the groups' background]"""
            return ev("""(() => { const g = document.getElementById('chart-plot-T'), b = g.querySelector('.modebar'),
                grp = g.querySelector('.modebar-group:has([data-val="reset"])');
                return [+getComputedStyle(grp).opacity, getComputedStyle(b).backgroundColor, getComputedStyle(grp).backgroundColor]; })()""")

        clear = 'rgba(0, 0, 0, 0)'

        def ends(there, what):
            """Where the fades end: the toolbar on its background, or nothing at all, and it stays so."""
            ok = lambda b: b[0] == 1 and b[1] != clear if there else b == [0, clear, clear]
            deadline = time.monotonic() + 8
            while not ok(bar()):
                assert time.monotonic() < deadline, (what, bar())
                time.sleep(0.1)
            time.sleep(0.5)
            assert ok(bar()), (what, bar())

        size(1280)
        mouse(1, 1)
        cdp.send('Page.navigate', {'url': page.as_uri()}, session=s)
        drawn('wide')
        assert ev("document.querySelector('#chart-plot-T .modebar').classList.contains('modebar--hover')")
        ends(False, 'pointer elsewhere: nothing there')
        x, y = ev("(() => { const r = document.getElementById('chart-plot-T').getBoundingClientRect(); return [r.left + r.width / 2, r.top + r.height / 2]; })()")
        mouse(x, y)
        ends(True, 'pointer over the chart')
        mouse(1, 1)
        ends(False, 'and gone again')

        size(420)   # narrow, zoomed in, pointer elsewhere: the way back shows by itself
        drawn('narrow')
        ev("Plotly.relayout('chart-plot-T', {'yaxis.range': [30, 50]}).then(() => 1)")
        ends(True, 'zoomed in')
    finally:
        cdp.close()
