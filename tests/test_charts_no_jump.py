"""
The Charts page must never move the reader's scroll position by itself.

Live refresh used to: (1) restore a scrollY saved before the render one frame
later, which on iOS (async scrolling) snapped the reader back by however far
they'd scrolled meanwhile; (2) drop a chart whose range had just emptied,
pulling everything below it up; (3) insert an error banner above the charts
and remove it again on the next success.

Real charts.html in headless Chromium, scrolled to the bottom, with Live
refreshes (`updateCharts(true)`) answered by a stub whose data changes every
time, where one series empties for a while and one refresh fails outright.
The bottom chart's on-screen position is sampled at every DOM mutation batch
and scroll event, and must never change; nor may the page scroll by itself.
"""
import json
import pathlib
import re
import shutil

import jinja2
import pytest

from tests.scroll_clamp import CLAMP_LIKE_WEBKIT
from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SERIES = [{'id': f's{i}', 'name': f'Sensor {i}', 'units': '°F', 'category': 'Temp'} for i in range(1, 5)]

STUB = r"""
<script>
(function () {
  const SERIES = __SERIES__;
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify(SERIES.map((s, i) =>
    ({id: 'c' + i, name: 'Chart ' + i, seriesIds: [s.id], nameManuallySet: true}))));
  window.__call = 0;
  window.__empty = new Set();       // series whose range has no data right now
  window.__fail = false;
  const reply = (body, ok = true) => new Promise(r => setTimeout(() => r({ok, status: ok ? 200 : 500, statusText: ok ? 'OK' : 'ERR',
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))}), 120));
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/timeseries/list') return reply(SERIES);
    if (path === '/api/timeseries/data/batch') {
      if (window.__fail) return reply({error: 'database is locked'}, false);
      const call = ++window.__call, now = Date.now() / 1000;
      return reply(JSON.parse(opts.body).timeseries_ids.map((id, k) => Object.assign({}, SERIES.find(s => s.id === id), {
        data: window.__empty.has(id) ? [] : Array.from({length: 60}, (_, i) =>
          ({timestamp: now - (60 - i) * 60, value: 40 + k * 3 + Math.sin(i / 7 + call) * (2 + call % 3)}))})));
    }
    if (path === '/api/ui_state') return reply({revision: 0, values: {}});
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0});
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

TEST = r"""
await wait(2500);
__CLAMP__
scrollTo(0, 1e6);
await wait(300);
const startY = scrollY;
const charts = () => Array.from(document.querySelectorAll('#charts-container > .chart-wrapper'));
check('four charts, page scrollable', charts().length === 4 && startY > 200, {n: charts().length, startY});
const anchor = charts()[3];
const top = () => anchor.isConnected ? anchor.getBoundingClientRect().top : NaN;
let last = top();
const moves = [];
let phase = 'start';
const sample = (why) => {
  const t = top();
  if (!(Math.abs(t - last) <= 1)) moves.push({phase, why, dy: Math.round(last - t), scrollY});
  last = t;
};
new MutationObserver(() => sample('mutation')).observe(document.body, {subtree: true, childList: true, attributes: true, characterData: true});
addEventListener('scroll', () => sample('scroll'));
const steps = [
  ['refresh', () => {}], ['refresh', () => {}],
  ['series 2 empties', () => window.__empty.add('s2')], ['still empty', () => {}],
  ['series 2 back', () => window.__empty.delete('s2')],
  ['refresh fails', () => { window.__fail = true; }], ['recovers', () => { window.__fail = false; }],
  ['refresh', () => {}],
];
for (const [name, setup] of steps) {
  phase = name;
  setup();
  await updateCharts(true);
  await wait(400);
}
check('the reader never moves', moves.length === 0, moves.slice(0, 20));
check('no programmatic scroll', Math.abs(scrollY - startY) <= 1, {startY, now: scrollY});
check('an emptied chart stayed on screen through Live refresh', charts().length === 4, charts().length);
check('the error banner floats (out of the grid)', !document.querySelector('#charts-container > #chart-error-banner'));
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    html = html.replace('<head>', '<head>' + STUB.replace('__SERIES__', json.dumps(SERIES)) + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {TEST.replace("__CLAMP__", CLAMP_LIKE_WEBKIT)} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [500, 1240])
def test_charts_live_refresh_never_moves_the_reader(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 900))
