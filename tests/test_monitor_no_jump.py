"""
The Monitor page must never move the reader's scroll position by itself.

Repro of the 2026-11-29 report: on a phone, scrolled to the bottom of
Monitor, the view jumped ~136px up every so often. A refresh that briefly
makes the page shorter (clear a container, await, refill) gets the scroll
position clamped at the shorter height; when the content comes back the
position stays clamped, so the view jumps.

Real monitor.html in headless Chromium at phone width, with canned copies
of the live API responses (tests/fixtures/monitor, captured from
pi5server) answered after a realistic delay, and the user's synced
Monitor settings. The page is scrolled to the bottom, then every periodic
refresh runs several times (changing values, fully offline, and degraded:
Claude stale + rate limited, min/max and sparkline lookups failing, markets
and weather erroring) while scrollY is sampled at every DOM mutation
batch and every scroll event.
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
FIX = ROOT / 'tests' / 'fixtures' / 'monitor'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')


def _fixtures():
    return {p.stem: json.loads(p.read_text()) for p in FIX.glob('*.json')}


STUB = r"""
<script>
(function () {
  const F = __FIX__;
  for (const k in F.local_storage) localStorage.setItem(k, F.local_storage[k]);
  localStorage.setItem('cockpit.theme', 'matrix');
  localStorage.setItem('cockpit.bg', 'none');
  const replyRaw = (body, delay) => new Promise(r => setTimeout(() => r({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(JSON.parse(JSON.stringify(body))), text: () => Promise.resolve(JSON.stringify(body))}), delay));
  window.__delay = 120;
  window.__round = 0;                 // each round answers with different numbers
  window.__failing = false;           // a wifi blip: every request fails
  window.__degraded = false;          // server up, some lookups failing
  const http500 = (d) => new Promise(r => setTimeout(() => r({ok: false, status: 500, statusText: 'ERR',
    json: () => Promise.resolve({error: 'boom'}), text: () => Promise.resolve('{"error":"boom"}')}), d));
  const vary = (o) => JSON.parse(JSON.stringify(o), (k, v) =>
    typeof v === 'number' && !/time|stamp|_at$|^id$|days|points/i.test(k) ? +(v * (1 + 0.013 * window.__round)).toFixed(4) : v);
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    const d = window.__delay;
    if (window.__failing && path !== '/api/ui_state') {
      return new Promise((_, rej) => setTimeout(() => rej(new TypeError('Load failed')), d));
    }
    const reply = (body, delay) => replyRaw(vary(body), delay);
    const body = opts && opts.body ? JSON.parse(opts.body) : {};
    if (window.__degraded) {
      if (path === '/api/claude/usage') return reply(Object.assign({}, F.claude, {stale: true, error: 'rate_limited',
        retry_after: 220, fetched_at: Date.now() / 1000 - 300}), d);
      if (path === '/api/timeseries/minmax/batch') return http500(d);
      if (path === '/api/timeseries/data/batch' && body.limit !== 1) return http500(d);
      if (path === '/api/stocks/daily-change') return reply({success: false, error: 'Too Many Requests. Rate limited.'}, d);
      if (path === '/api/weather') return reply({success: false, error: 'Open-Meteo timed out'}, d);
    }
    if (path === '/api/timeseries/list') return reply(F.list, d);
    if (path === '/api/timeseries/data/batch') return reply(body.limit === 1 ? F.latest : F.sparks, d);
    if (path === '/api/timeseries/minmax/batch') return reply(F.minmax, d);
    if (path === '/api/claude/usage') return reply(F.claude, d);
    if (path === '/api/services') return reply(F.services, d);
    if (path === '/api/status') return reply(F.status, d);
    if (path === '/api/system') return reply(F.system, d);
    if (path === '/api/stocks/daily-change') return reply(F.stocks, d * 3);
    if (path === '/api/weather') return reply(F.weather, d * 3);
    if (path === '/api/ui_state') return reply({revision: 0, values: {}}, d);
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0}, d);
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

TEST = r"""
const maxY = () => document.documentElement.scrollHeight - innerHeight;
await wait(4000);                                   // init + first round of polls settled
// WebKit's scroll anchoring misfired on the phone (a -248px jump right after
// the sensor refresh, nothing resized, no script scrolling): it must be off.
check('scroll anchoring is off', getComputedStyle(document.documentElement).overflowAnchor === 'none'
  && getComputedStyle(document.body).overflowAnchor === 'none');
// ...and a refresh with nothing new must not touch the tiles at all.
{
  const sensors = document.getElementById('sensor-data');
  await updateSensorDisplay();                      // same data as the last poll (round 0)
  const recs = [];
  const mo = new MutationObserver(r => recs.push(...r));
  mo.observe(sensors, {subtree: true, childList: true, attributes: true, characterData: true});
  await updateSensorDisplay();
  await wait(50);
  mo.disconnect();
  check('an unchanged sensor refresh leaves the DOM alone',
    recs.filter(r => !(r.type === 'attributes' && r.attributeName === 'title')).length === 0,
    recs.slice(0, 8).map(r => r.type + ':' + (r.attributeName || '') + ':' + (r.target.className || r.target.nodeName)));
}
__CLAMP__
scrollTo(0, 1e6);
await wait(200);
const bottom = scrollY;
check('page is scrollable', bottom > 200, {bottom, h: document.documentElement.scrollHeight});
// What the reader is looking at: the Sensors card at the bottom. Its on-screen
// position must never change, whether the page shrank (scroll clamped) or
// something above it grew (iOS has no scroll anchoring).
const anchor = document.querySelector('[data-widget-id="sensors"]');
const anchorTop = () => anchor.getBoundingClientRect().top;  // forces layout: what a paint now would see
let last = anchorTop();
const moves = [];
let phase = 'start';
const sample = (why) => {
  const top = anchorTop();
  if (Math.abs(top - last) > 1) moves.push({phase, why, dy: Math.round(last - top), scrollY, h: document.documentElement.scrollHeight});
  last = top;
};
new MutationObserver(() => sample('mutation')).observe(document.body, {subtree: true, childList: true, attributes: true, characterData: true});
addEventListener('scroll', () => sample('scroll'));
const refreshes = {
  status: () => updateStatus(), sensors: () => updateSensorDisplay(), sparks: () => updateSensorSparks(),
  claude: () => updateClaudeUsage(), claudeForce: () => refreshClaudeUsage(), stocks: () => updateStockChart(),
  weather: () => updateWeather(), clock: () => updateClock(),
};
for (let round = 0; round < 6; round++) {
  window.__round = round;
  window.__failing = round === 2;
  window.__degraded = round === 3 || round === 4;
  for (const [name, fn] of Object.entries(refreshes)) {
    phase = `${name}#${round}${window.__failing ? ' (offline)' : window.__degraded ? ' (degraded)' : ''}`;
    await Promise.race([fn(), wait(1500)]);         // weather retries with a long backoff
    await wait(600);
    dispatchEvent(new Event('resize'));
    await wait(100);
  }
}
phase = 'idle';
await wait(8000);                                   // the page's own intervals keep running
check('scroll position never moves on its own', moves.length === 0, moves.slice(0, 20));
// New numbers are written into the nodes already there: nothing is removed.
window.__round = 7;
window.__failing = window.__degraded = false;
for (const [sel, fn] of [['#claude-usage-content', () => updateClaudeUsage()], ['#weather-stats', () => updateWeather()],
                         ['#weather-forecast', () => updateWeather()], ['#stock-legend', () => updateStockChart()],
                         ['#digital-time', () => updateClock()], ['#sensor-data', () => updateSensorDisplay()]]) {
  const el = document.querySelector(sel);
  const removed = [];
  const edits = [];
  const mo = new MutationObserver(rs => rs.forEach(r => {
    r.removedNodes.forEach(n => { if (n.nodeType === 1) removed.push(n.className || n.nodeName); });
    edits.push(r.type);
  }));
  mo.observe(el, {subtree: true, childList: true, characterData: true, attributes: true});
  await Promise.race([fn(), wait(1500)]);
  await wait(300);
  mo.disconnect();
  check(`${sel}: a refresh with new values removes no element`, removed.length === 0 && el.children.length > 0, removed);
}
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('monitor.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    html = html.replace('<head>', '<head>' + STUB.replace('__FIX__', json.dumps(_fixtures())) + HELPERS, 1)
    test = TEST.replace('__CLAMP__', CLAMP_LIKE_WEBKIT)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'monitor.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('height', [870, 700])
def test_monitor_never_moves_the_scroll_position(tmp_path, height):
    _assert_all(_run(_render(tmp_path), 500, height))
