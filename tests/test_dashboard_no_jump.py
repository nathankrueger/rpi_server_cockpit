"""
The Dashboard must never move the reader's scroll position by itself, and its
2s system-stats tick must update in place.

Repro of the 2026-12-16 report: in Safari on iOS, scrolled to the bottom of
the Dashboard, the view jumped ~122px up within a couple of seconds, every
time, landing on a `system_stats` push. Nothing resized and no script
scrolled. The tick used to tear down and rebuild the Top processes list and
the unit spans next to every number; now it rewrites only the text that
changed. Scroll anchoring is off on every element (html/body alone didn't
reach WebKit's document scroller).

Real index.html in headless Chromium at phone width, the fake socket from
test_layout replaying varied ticks while the page sits at the bottom.
"""
import copy
import shutil

import pytest

from tests.test_layout import FIXTURES, _render_dashboard
from tests.scroll_clamp import CLAMP_LIKE_WEBKIT
from tests.test_sortable import _run, _assert_all

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

PROCS = [{'name': n, 'pid': i + 1, 'cpu_percent': c} for i, (n, c) in enumerate(
    [('gunicorn', 1.5), ('python', 1.2), ('tailscaled', 0.2), ('systemd', 0.0), ('dbus-daemon', 0.0)])]

TEST = r"""
const SYS = __fix['/api/system'];
const names = ['gunicorn', 'python', 'tailscaled', 'systemd', 'dbus-daemon', 'kworker/u8:2', 'chromium', 'sshd'];
const tick = (i, n) => {
  const s = JSON.parse(JSON.stringify(SYS));
  s.cpu_percent = +(1 + (i * 7.3) % 30).toFixed(1);
  s.cpu_temp = 102 + (i % 4);
  s.cpu_per_core = [i % 9, (i * 3) % 40, 2, (i * 5) % 70];
  s.load_avg = [+((i * 0.83) % 9).toFixed(2), +((i * 0.41) % 5).toFixed(2), 0.5];
  s.download_mbps = String((i * 1.37) % 12);
  s.ram_percent = 8 + (i % 3) * 0.4;
  s.top_cpu_processes = Array.from({length: n || 5}, (_, k) => ({name: names[(i + k) % names.length], pid: 100 + k,
    cpu_percent: +(((i + 1) * (5 - k) * 0.37) % 9).toFixed(1)}));
  return s;
};
const procs = document.getElementById('top-cpu-processes');
const record = (root) => {
  const recs = [];
  const mo = new MutationObserver(r => recs.push(...r));
  mo.observe(root, {subtree: true, childList: true, attributes: true, characterData: true});
  return () => { mo.takeRecords().forEach(r => recs.push(r)); mo.disconnect(); return recs; };
};
const desc = r => r.type + ':' + (r.attributeName || '') + ':' + (r.target.id || r.target.className || r.target.nodeName);

__emit('system_stats', tick(1));
await wait(100);

// WebKit's anchoring: off on every element, pseudo-elements included
const widget = document.querySelector('.widget');
const row = procs.querySelector('.proc');
check('scroll anchoring is off everywhere', [document.documentElement, document.body, widget, row]
  .every(el => el && getComputedStyle(el).overflowAnchor === 'none')
  && getComputedStyle(widget, '::before').overflowAnchor === 'none');

// the same tick again: nothing in the list changes, and nothing anywhere is
// added or removed (sparklines move, they take a new point per tick)
{
  const stopList = record(procs), stopAll = record(document.body);
  __emit('system_stats', tick(1));
  await wait(50);
  const list = stopList(), all = stopAll().filter(r => r.type === 'childList');
  check('an unchanged tick leaves Top processes alone', list.length === 0, list.slice(0, 8).map(desc));
  check('an unchanged tick adds and removes no nodes', all.length === 0, all.slice(0, 8).map(desc));
}
// a changed tick rewrites text in place: same rows, no nodes swapped
{
  const before = Array.from(procs.children);
  const stop = record(procs);
  __emit('system_stats', tick(2));
  await wait(50);
  const recs = stop();
  const rows = Array.from(procs.children);
  check('a changed tick keeps the rows', rows.length === 5 && rows.every((r, i) => r === before[i]));
  check('a changed tick only rewrites text and styles', recs.every(r => r.type !== 'childList'), recs.filter(r => r.type === 'childList').slice(0, 8).map(desc));
  const want = tick(2).top_cpu_processes;
  check('rows show the new processes', rows.every((r, i) =>
    r.querySelector('.proc-name').textContent === want[i].name
    && r.querySelector('.proc-val').textContent === want[i].cpu_percent.toFixed(1) + '%'
    && r.title === `${want[i].name} (pid ${want[i].pid})`), rows.map(r => r.textContent));
}
// the CPU card's load average: in place, amber from one per core, red from two
{
  const load = document.getElementById('cpu-load');
  const stop = record(load);
  __emit('system_stats', Object.assign(tick(2), {load_avg: [8.5, 4, 0.5]}));   // 4 cores
  await wait(50);
  const recs = stop();
  const vals = ['cpu-load-1', 'cpu-load-5', 'cpu-load-15'].map(id => document.getElementById(id));
  check('load shows 1, 5 and 15 minutes', vals.map(v => v.textContent).join(' ') === '8.50 4.00 0.50', vals.map(v => v.textContent));
  check('load is colored per core', vals.map(v => v.parentElement.className).join('|') === 'load-val is-bad|load-val is-warn|load-val',
    vals.map(v => v.parentElement.className));
  check('load names the core count', /4 cores, so above 4\.00/.test(load.title), load.title);
  check('load updates in place', recs.every(r => r.type !== 'childList'), recs.filter(r => r.type === 'childList').map(desc));
}
// fewer processes, then more again
__emit('system_stats', tick(3, 3));
await wait(50);
check('a shorter list drops rows', procs.querySelectorAll('.proc').length === 3);
__emit('system_stats', tick(4, 5));
await wait(50);
check('a longer list adds rows', procs.querySelectorAll('.proc').length === 5
  && procs.querySelector('.proc:last-child .proc-name').textContent === tick(4).top_cpu_processes[4].name);
__emit('system_stats', Object.assign(tick(5), {top_cpu_processes: []}));
await wait(50);
check('an empty list says so', procs.textContent === 'No data');
__emit('system_stats', tick(6));
await wait(50);
check('and recovers', procs.querySelectorAll('.proc').length === 5 && !procs.querySelector('.subtle'));

// scrolled to the bottom, ticks never move what the reader sees
__CLAMP__
scrollTo(0, 1e6);
await wait(200);
check('page is scrollable', scrollY > 100, {y: scrollY, h: document.documentElement.scrollHeight, inner: innerHeight});
const anchor = procs.closest('[data-widget-id]');
const top = () => anchor.getBoundingClientRect().top;
let last = top();
const moves = [];
let phase = 'start';
const sample = (why) => {
  const t = top();
  if (Math.abs(t - last) > 1) moves.push({phase, why, dy: Math.round(last - t), y: scrollY, h: document.documentElement.scrollHeight});
  last = t;
};
new MutationObserver(() => sample('mutation')).observe(document.body, {subtree: true, childList: true, attributes: true, characterData: true});
addEventListener('scroll', () => sample('scroll'));
for (let i = 0; i < 10; i++) {
  phase = 'system_stats#' + i;
  __emit('system_stats', tick(10 + i));   // the server always sends five (get_top_cpu_processes(5))
  await wait(300);
  phase = 'service_status#' + i;
  __emit('service_status', __fix['/api/status']);
  await wait(300);
}
check('scroll position never moves on its own', moves.length === 0, moves.slice(0, 20));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('height', [870, 700])
def test_dashboard_tick_never_moves_the_page(tmp_path, height):
    fixtures = copy.deepcopy(FIXTURES)
    fixtures['/api/system']['top_cpu_processes'] = PROCS
    seed = f'window.__fix = {__import__("json").dumps(fixtures)};'
    _assert_all(_run(_render_dashboard(tmp_path, TEST.replace('__CLAMP__', CLAMP_LIKE_WEBKIT), seed_js=seed, fixtures=fixtures), 500, height))
