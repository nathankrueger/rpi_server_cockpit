"""
A home-screen app must not jump as it appears (Cockpit.safeArea in app.js and
the boot script in base.html).

An iPhone home-screen app lays out its first frames with every
env(safe-area-inset-*) at 0 and gets the real insets a few frames later: the
header started under the status bar and the tab bar over the home indicator,
then both jumped (a launch recording, 2026-12-16). Now the boot script stands
in this device's insets from last launch until the real ones arrive.

Headless Chromium has no notch, so the tests fake what iOS does: home-screen
mode (navigator.standalone) and, at a chosen moment, the insets arriving: a
stylesheet that gives the probe its padding and the --safe-* variables the
values env() would then have. The real dashboard template is rendered through
Jinja (tests/test_layout.py), and a ResizeObserver on the header records every
size it takes from DOMContentLoaded on.

The tests where insets arrive run in real time over the DevTools protocol
(the benchmark's client), not under --virtual-time-budget: virtual time runs
no rendering steps after load, so a ResizeObserver never calls back, and
that's exactly what has to be tested (the first version observed the probe's
content box, which never changes, and only the 1.5 s fallback ever fired).
"""
import json
import pathlib
import shutil
import sys
import time

import pytest

from tests.test_layout import _render_dashboard
from tests.test_sortable import _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
pytestmark = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

def _run_realtime(page, width, height, timeout_s=30):
    """Like _run, but the page runs in real time, so observers call back."""
    sys.path.insert(0, str(ROOT / 'scripts'))
    try:
        from bench_page_load import CDP
    finally:
        sys.path.pop(0)
    cdp = CDP(CHROMIUM)
    try:
        target = cdp.send('Target.createTarget', {'url': 'about:blank'})['targetId']
        session = cdp.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
        cdp.send('Emulation.setDeviceMetricsOverride',
                 {'width': width, 'height': height, 'deviceScaleFactor': 1, 'mobile': False}, session=session)
        cdp.send('Page.navigate', {'url': page.as_uri()}, session=session)
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            out = cdp.send('Runtime.evaluate', {'returnByValue': True, 'expression':
                           "(document.getElementById('__out') || {}).textContent || ''"}, session=session)
            text = out['result'].get('value') or ''
            if text.startswith('RESULT') and text.endswith('END'):
                return json.loads(text[len('RESULT'):-len('END')])
            time.sleep(0.2)
        raise AssertionError('harness produced no result in real time')
    finally:
        cdp.close()


SAVED = {'portrait': [59, 0, 34, 0], 'landscape': [0, 62, 21, 62]}


def _seed(standalone=True, saved=SAVED, arrive=None):
    """Runs first in <head>, before the boot script. `arrive`: [top, right,
    bottom, left] insets iOS reports 200 ms after DOMContentLoaded."""
    return f"""
{"Object.defineProperty(Navigator.prototype, 'standalone', {get: () => true, configurable: true});" if standalone else ''}
{f"localStorage.setItem('cockpit.safeArea', {json.dumps(json.dumps(saved))});" if saved else "localStorage.removeItem('cockpit.safeArea');"}
window.__heights = [];
window.__atDcl = null;
document.addEventListener('DOMContentLoaded', () => {{
  const root = document.documentElement, header = document.querySelector('.app-header');
  window.__atDcl = {{pad: getComputedStyle(header).paddingTop, body: getComputedStyle(document.body).paddingBottom,
    guess: root.hasAttribute('data-safe-guess'), probe: !!document.getElementById('cockpit-safe-probe')}};
  new ResizeObserver(es => es.forEach(e => window.__heights.push(Math.round(e.borderBoxSize[0].blockSize)))).observe(header);
  const arrive = {json.dumps(arrive)};
  if (arrive) setTimeout(() => {{
    const css = document.createElement('style');
    css.textContent = ':root {{ --safe-top: ' + arrive[0] + 'px; --safe-right: ' + arrive[1] + 'px; '
      + '--safe-bottom: ' + arrive[2] + 'px; --safe-left: ' + arrive[3] + 'px; }} '
      + '#cockpit-safe-probe {{ padding: ' + arrive.map(v => v + 'px').join(' ') + ' !important; }}';
    document.head.appendChild(css);
    window.__arrivedAt = performance.now();
  }}, 200);
}});
"""


AFTER = r"""
const root = document.documentElement, header = document.querySelector('.app-header');
const state = Cockpit.safeArea.state;
const saved = JSON.parse(localStorage.getItem('cockpit.safeArea') || 'null');
const report = Cockpit.loadReporter.collect();
check('dcl', true, window.__atDcl);
"""


def test_a_right_guess_means_the_page_never_moves(tmp_path):
    """Portrait phone, insets saved last launch, iOS reports the same ones
    200 ms in: laid out with them from the start, header never resizes, and the
    variables go back to env()."""
    page = _render_dashboard(tmp_path, AFTER + r"""
check('first layout already has the saved insets', __atDcl.pad === '59px' && __atDcl.body === '96px' && __atDcl.guess, __atDcl);
check('the header never changed size', new Set(__heights).size === 1, __heights);
check('settled on the real insets', state.settled && state.settled.why === 'insets'
  && state.settled.insets.join() === '59,0,34,0', state);
check('handed back as they arrive, not at the 1.5 s fallback', state.settled.t - __arrivedAt < 300,
  {settled: state.settled.t, arrived: __arrivedAt});
check('the guess is handed back to env()', !root.hasAttribute('data-safe-guess')
  && root.style.getPropertyValue('--safe-top') === '' && !document.getElementById('cockpit-safe-probe'), root.getAttribute('style'));
check('the header still has the real inset', getComputedStyle(header).paddingTop === '59px', getComputedStyle(header).paddingTop);
check('saved for next launch, other orientation kept', JSON.stringify(saved) === JSON.stringify({portrait: [59, 0, 34, 0], landscape: [0, 62, 21, 62]}), saved);
check('the load report carries it', report.safeArea.standalone && report.safeArea.guess.join() === '59,0,34,0'
  && report.safeArea.settled.why === 'insets' && ['dark', 'light'].includes(report.colorScheme), report.safeArea);
""", seed_js=_seed(arrive=[59, 0, 34, 0]))
    _assert_all(_run_realtime(page, 600, 1000))


def test_a_first_launch_learns_the_insets(tmp_path):
    """Nothing saved yet: laid out as before (env() only), and the insets that
    arrive are saved so the next launch starts with them."""
    page = _render_dashboard(tmp_path, AFTER + r"""
check('no guess without a saved launch', __atDcl.pad === '0px' && !__atDcl.guess && __atDcl.probe, __atDcl);
check('settled on the real insets', state.settled && state.settled.why === 'insets' && !state.guess
  && state.settled.t - __arrivedAt < 300, {state, arrived: __arrivedAt});
check('saved for next launch', JSON.stringify(saved) === JSON.stringify({portrait: [62, 0, 34, 0]}), saved);
""", seed_js=_seed(saved=None, arrive=[62, 0, 34, 0]))
    _assert_all(_run_realtime(page, 600, 1000))


def test_insets_that_never_arrive_drop_the_guess(tmp_path):
    """Landscape, a saved guess, but the insets stay 0: after SETTLE_MS the
    guess goes (env() rules again) and so does its saved entry, so a stale
    guess can't be applied launch after launch."""
    page = _render_dashboard(tmp_path, AFTER + r"""
check('first layout used the landscape guess', __atDcl.pad === '0px' && __atDcl.guess
  && getComputedStyle(header).paddingLeft !== '62px', __atDcl);
check('timed out', state.settled && state.settled.why === 'timeout' && state.guess.join() === '0,62,21,62', state);
check('the guess is gone', !root.hasAttribute('data-safe-guess') && root.style.getPropertyValue('--safe-left') === ''
  && getComputedStyle(header).paddingLeft === '16px', getComputedStyle(header).paddingLeft);
check('its saved entry is gone, the other kept', JSON.stringify(saved) === JSON.stringify({portrait: [59, 0, 34, 0]}), saved);
""", seed_js=_seed())
    _assert_all(_run(page, 1240, 1000))


def test_a_browser_tab_is_left_alone(tmp_path):
    """Not a home-screen app: no guess, no probe, nothing saved or dropped."""
    page = _render_dashboard(tmp_path, AFTER + r"""
check('no guess, no probe', __atDcl.pad === '0px' && !__atDcl.guess && !__atDcl.probe, __atDcl);
check('not watched', !state.standalone && !state.settled && state.timeline.length === 0, state);
check('saved insets untouched', JSON.stringify(saved) === JSON.stringify({portrait: [59, 0, 34, 0], landscape: [0, 62, 21, 62]}), saved);
check('reported as a tab', report.safeArea.standalone === false, report.safeArea);
""", seed_js=_seed(standalone=False))
    _assert_all(_run(page, 600, 1000))
