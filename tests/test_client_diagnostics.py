"""
Shell diagnostics in static/app.js, in headless Chromium on the real base.html:

- freshness: a page pinned to an older server process (its
  <meta name="cockpit-server-started">) notices a restart when it comes back
  and reloads (or, with a dialog open, offers a Reload toast). This is how
  fixes reach a home-screen web app resumed from the app switcher, which
  never reloads on its own.
- jumpReporter: a big step that hits a page at rest with no finger down
  reports itself (even a second after the user's own scroll, which is when
  the 2026-12-16 Dashboard jump came), with what resized just before it, a
  timeline and the card under the header before and after; the user's own
  drags, momentum, wheel and keys never do.
"""
import pathlib
import re
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

STUB = r"""
<script>
(function () {
  window.__serverStarted = 1000;
  const reply = body => Promise.resolve({ok: true, status: 200, statusText: 'OK',
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  window.fetch = function (url) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/server/info') return reply({webserver_started: window.__serverStarted, now: Date.now() / 1000});
    if (path === '/api/timeseries/list') return reply([]);
    return reply({});
  };
  window.__beaconCalls = 0;
  window.__beaconUrls = [];
  navigator.sendBeacon = (url) => { window.__beaconCalls++; window.__beaconUrls.push(url); return true; };
  localStorage.setItem('autoRefreshEnabled', 'false');
})();
</script>
"""

TEST = r"""
// Scroll events are dispatched in a rendering step, which never runs under
// --virtual-time-budget; deliver the one a real browser would.
const scrollNow = (y) => { scrollTo(0, y); dispatchEvent(new Event('scroll')); };
const R = () => Cockpit.jumpReporter.state();
// --- freshness
check('page knows the process that rendered it', Cockpit.freshness.started === 1000, Cockpit.freshness.started);
check('same server: no reload', (await Cockpit.freshness.check()) === false);
window.__serverStarted = 2000;
Cockpit.openSettings();
await wait(200);
check('restarted while a dialog is open: offers a Reload toast instead', (await Cockpit.freshness.check()) === true &&
  /dashboard was updated/.test(document.getElementById('toast-container').textContent));
Cockpit.closeModal('settingsModal');
await wait(300);

// --- jump reporter
const filler = document.createElement('div');
filler.className = 'widget';
filler.style.height = '4000px';
document.body.appendChild(filler);
await wait(100);
scrollNow(1500);                 // nobody touched anything: a jump
await wait(500);                 // sent once the aftermath is in
check('a scroll with no input is reported', R().reports === 1 && R().last.dy === 1500 && __beaconCalls === 1
  && __beaconUrls[0] === '/api/client/scroll_jump', R());
filler.style.height = '3700px';  // something shrinks...
await wait(100);
scrollNow(1100);                 // ...and the page moves
await wait(100);
check('the report names what resized just before', R().reports === 2 &&
  R().last.resized.some(r => r.el === 'div.widget' && r.dh === -300), R().last);
window.dispatchEvent(new Event('touchstart'));
scrollNow(1000);                 // the user's own drag
await wait(300);
check('a scroll with a finger down is not reported', R().reports === 2, R());
// momentum: a stream of steps right after the finger lifts, none resting
window.dispatchEvent(new Event('touchend'));
for (let i = 0; i < 6; i++) { scrollNow(1000 + 60 * (i + 1)); await wait(16); }
await wait(300);
check('momentum after a flick is not reported', R().reports === 2, R());
// the Dashboard jump: the page settles, ~1s later it moves by itself
await wait(700);
const restedAt = R().atRest;
scrollNow(1360 - 122);
await wait(500);                 // the report goes out after the aftermath
const last = R().last;
check('a jump a second after the user scrolled is reported', R().reports === 3 && last.dy === -122
  && last.restedMs >= 250 && last.sinceInputMs < 3000, last);
check('the report says where the page rested and where it landed', restedAt && last.before && last.before.y === 1360
  && last.after.y === 1238 && 'under' in last.after && typeof last.insetBottom === 'number'
  && Array.isArray(last.anchor) && last.anchor.every(v => v === 'none'), {restedAt, before: last.before, after: last.after, anchor: last.anchor});
check('the report carries a timeline up to the jump', Array.isArray(last.trace)
  && last.trace.some(s => s.k === 's' && s.y === 1238 && s.t >= 0), last.trace);
check('every report is sent', __beaconCalls === 3, __beaconCalls);
// wheel / keys move a resting page in one step too: the user's
await wait(400);
window.dispatchEvent(new Event('wheel'));
scrollNow(1600);
await wait(300);
window.dispatchEvent(new KeyboardEvent('keydown', {key: 'PageDown'}));
scrollNow(2200);
await wait(300);
check('a wheel or key scroll is not reported', R().reports === 3, R());
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost', server_started=1000)
    html = re.sub(r'<script[^>]*plotly[^>]*></script>', '', html)
    html = html.replace('<head>', '<head>' + STUB + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {TEST} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 800));</script></body>', 1)
    page = tmp_path / 'diag.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_freshness_and_jump_reporter(tmp_path):
    _assert_all(_run(_render(tmp_path), 1000, 800))
