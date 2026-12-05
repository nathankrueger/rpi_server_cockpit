"""
Charts fetch min(the Settings cap, the screen pixels a chart can span) points
per series, fetch again when a chart grows wider than that (never when it
shrinks), and show the loading card only while no chart is on screen.

Real charts.html in headless Chromium, at device pixel ratios 1 and 2, with a
fetch stub that records every batch request's `max_datapoints` and can hold a
request open. The grid is narrowed with a style rule to stand in for a phone or
a small window. Under --virtual-time-budget no rendering steps run, so the
ResizeObserver never calls back: the test calls checkResolution() itself after
each size change, as the observer would.
"""
import json
import pathlib
import re
import shutil
import subprocess

import jinja2
import pytest

from tests.test_sortable import HELPERS, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SERIES = [{'id': f's{i}', 'name': f'Sensor {i}', 'units': '°F', 'category': 'Temp'} for i in range(1, 4)]

STUB = r"""
<style id="narrow">#charts-container { max-width: 300px; }</style>
<script>
(function () {
  const SERIES = __SERIES__;
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'c0', name: 'Temps', seriesIds: SERIES.map(s => s.id), nameManuallySet: true}]));
  if (__CAP__) localStorage.setItem('maxDatapoints', String(__CAP__));
  window.__requests = [];        // max_datapoints of every batch request
  window.__empty = false;        // answer with no data at all
  window.__held = null;          // a request held open: call it to answer
  window.__hold = false;
  window.__revealed = false;     // the grid got .is-revealing (removed again after the fade)
  new MutationObserver(() => {
    const g = document.getElementById('charts-container');
    if (g && g.classList.contains('is-revealing')) window.__revealed = true;
  }).observe(document.documentElement, {subtree: true, attributes: true, attributeFilter: ['class']});
  const reply = body => ({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/timeseries/list') return Promise.resolve(reply(SERIES));
    if (path === '/api/timeseries/data/batch') {
      const req = JSON.parse(opts.body);
      window.__requests.push(req.max_datapoints);
      const now = Date.now() / 1000;
      const body = req.timeseries_ids.map((id, k) => Object.assign({}, SERIES.find(s => s.id === id), {
        data: window.__empty ? [] : Array.from({length: 50}, (_, i) => ({timestamp: now - (50 - i) * 60, value: 40 + k + Math.sin(i / 5)}))}));
      return new Promise(resolve => {
        const answer = () => setTimeout(() => resolve(reply(body)), 30);
        if (window.__hold) window.__held = answer; else answer();
      });
    }
    if (path === '/api/ui_state') return Promise.resolve(reply({revision: 0, values: {}}));
    if (path === '/api/timeseries/renames') return Promise.resolve(reply({renames: [], seq: 0}));
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

TEST = r"""
const dpr = window.devicePixelRatio || 1;
const cap = __CAP__ || 2000;
const grid = document.getElementById('charts-container');
const narrow = document.getElementById('narrow');
// What the screen needs, from the widths alone: the grid, or a fullscreen chart if wider.
const need = () => {
  const fs = document.querySelector('.chart-fullscreen .chart-plot');
  const w = Math.max(grid.clientWidth, fs ? fs.clientWidth : 0);
  return Math.max(100, Math.min(cap, Math.ceil(w * dpr)));
};
const settle = () => wait(RESOLUTION_SETTLE_MS + 300);
const charts = () => grid.querySelectorAll('.chart-wrapper .chart-plot[data-plotted="1"]').length;
await wait(1500);

check('first request asks for the narrow grid\'s pixels, under the cap',
      __requests.length === 1 && __requests[0] === need(), {requests: __requests, need: need(), dpr, width: grid.clientWidth});
check('the chart is drawn and the loading card is gone', charts() === 1 && !grid.querySelector('.charts-loading'),
      {charts: charts(), html: grid.innerHTML.slice(0, 200)});
check('charts fade in when they replace the loading card', __revealed);

// Each step changes the size, tells checkResolution (as the ResizeObserver
// would) and expects a fetch exactly when the screen now needs more than 15%
// over what was fetched, and the cap wasn't reached already.
let fetched = __requests[0];
let refetches = 0;
async function step(name, act) {
  const n = __requests.length;
  act();
  checkResolution();
  await settle();
  const want = need();
  if (fetched < cap && want > fetched * RESOLUTION_SLACK) {
    check(name + ': fetches at the new resolution', __requests.length === n + 1 && __requests[n] === want, {requests: __requests, want});
    fetched = want;
    refetches++;
  } else {
    check(name + ': no fetch', __requests.length === n, {requests: __requests, want, fetched});
  }
}
await step('grid widens', () => { narrow.textContent = '#charts-container { max-width: 700px; }'; });
await step('grid narrows', () => { narrow.textContent = '#charts-container { max-width: 300px; }'; });
await step('a few pixels wider', () => { narrow.textContent = '#charts-container { max-width: 320px; }'; });
await step('fullscreen', () => toggleFullscreen(grid.querySelector('.chart-wrapper')));
await step('exit fullscreen', () => toggleFullscreen(grid.querySelector('.chart-wrapper')));
if (!__CAP__) check('growth refetched (grid and fullscreen)', refetches === 2, {refetches, requests: __requests});
else check('at the cap nothing refetches', refetches === 0 && __requests.every(r => r === cap), __requests);

// A Live tick never shows the loading card, even when no chart is on screen...
// (a user's update: a Live one keeps charts on screen even when their range empties)
__empty = true;
await updateCharts();
check('an empty range shows its message', !!grid.querySelector('.no-data-message') && charts() === 0);
__hold = true;
const tick = updateCharts(true, {quiet: true});
await wait(50);
check('a Live tick keeps the message (no loading card)', !grid.querySelector('.charts-loading') && !!grid.querySelector('.no-data-message'));
__held(); await tick;

// ...but a request the user made does, with what it's doing.
__empty = false;
const user = updateCharts(true);
await wait(50);
const card = grid.querySelector('.charts-loading');
check('a user\'s request shows the loading card', !!card && /Fetching 3 series/.test(card.textContent), card && card.textContent);
__held(); __hold = false;
await user;
check('then the chart replaces it', charts() === 1 && !grid.querySelector('.charts-loading'));
"""


def _render(tmp_path, cap):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    stub = STUB.replace('__SERIES__', json.dumps(SERIES)).replace('__CAP__', json.dumps(cap))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    test = TEST.replace('__CAP__', json.dumps(cap))
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


def _run(page, dpr):
    proc = subprocess.run(
        [CHROMIUM, '--headless=new', '--no-sandbox', '--disable-gpu', '--disable-dev-shm-usage',
         '--hide-scrollbars', '--window-size=1240,900', f'--force-device-scale-factor={dpr}',
         '--virtual-time-budget=60000', '--dump-dom', page.as_uri()],
        capture_output=True, text=True, timeout=180)
    m = re.search(r'<pre id="__out">RESULT(.*?)END</pre>', proc.stdout, re.S)
    assert m, f'harness produced no result:\n{proc.stdout[-3000:]}\n{proc.stderr[-3000:]}'
    raw = m.group(1).replace('&quot;', '"').replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')
    return json.loads(raw)


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('dpr, cap', [(1, None), (2, None), (2, 500)])
def test_charts_fetch_screen_resolution(tmp_path, dpr, cap):
    _assert_all(_run(_render(tmp_path, cap), dpr))


def test_loading_card_is_in_the_page_from_the_first_paint():
    html = (ROOT / 'templates' / 'charts.html').read_text()
    grid = html[html.index('id="charts-container"'):]
    assert grid.index('charts-loading') < grid.index('</div>')
    assert 'role="status"' in grid[:grid.index('charts-loading-title')]
