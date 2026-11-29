"""
The Server dialog (header power button) must not change size while it loads:
the server info and the update check (a `git fetch`, ~1-2s) resolve after it
opens, so every state has the same shape. Only a list of incoming commits,
which is new content, may make it taller.

Real base.html (via charts.html) in headless Chromium with a stubbed fetch
whose /api/server/* responses arrive late.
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
  const now = Date.now() / 1000;
  const reply = (body, status = 200, delay = 0) => new Promise(r => setTimeout(() => r({
    ok: status < 400, status, statusText: String(status),
    json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))}), delay));
  window.__updates = {behind: 0, incoming: [], dirty: false};
  window.__updatesStatus = 200;
  window.fetch = function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/server/info') return reply({now, webserver_started: now - 3600, host_booted: now - 86400 * 9,
      service_unit: 'pi-dashboard.service', git: {branch: 'main', dirty: true, ahead: 2,
      commit: {hash: 'd7eb4e9', time: now - 600, subject: 'Data dialog: delete a node and all its data, with a deliberately long subject line that would wrap'}}}, 200, 250);
    if (path === '/api/server/check_updates') return reply(window.__updatesStatus === 200 ? window.__updates : {error: 'fetch failed: could not resolve host'},
      window.__updatesStatus, 900);
    if (path === '/api/timeseries/list') return reply([]);
    return reply({});
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
})();
</script>
"""

TEST = r"""
const panel = () => document.querySelector('#serverModal .modal-content');
const hgt = () => panel().offsetHeight;          // layout height: unaffected by the open animation
const chip = () => document.getElementById('srv-update-state').textContent.trim();
async function openAndWatch() {
  Cockpit.server.open();
  await wait(30);
  const before = {h: hgt(), chip: chip()};
  await wait(1400);                              // info (250ms) and the update check (900ms) have landed
  return {before, after: {h: hgt(), chip: chip()}};
}
function close() { Cockpit.closeModal('serverModal'); }

// 1. first open, up to date
let r = await openAndWatch();
check('first open shows the checking state', /Checking for updates/.test(r.before.chip), r.before);
check('up to date: same height before and after the check', r.before.h === r.after.h && r.after.chip === 'Up to date', r);
const line = document.getElementById('srv-version-line');
check('version line stays one line with a long subject', line.offsetHeight === 20 && line.scrollWidth >= line.clientWidth, line.offsetHeight);
check('update button keeps its label', document.getElementById('srv-update-btn').textContent.trim() === 'Update');
const base = r.after.h;
close(); await wait(300);

// 2. reopen while the next check fails: the last result shows at once, then the error, same height
window.__updatesStatus = 500;
r = await openAndWatch();
check('reopen shows the last result straight away', r.before.chip === 'Up to date', r.before);
check('check failed: same height', r.before.h === base && r.after.h === base && /Couldn’t check/.test(r.after.chip), r);
close(); await wait(300);

// 3. up to date with local changes: no extra hint line (the chip's tooltip explains)
window.__updatesStatus = 200;
window.__updates = {behind: 0, incoming: [], dirty: true};
r = await openAndWatch();
check('local changes, up to date: same height', r.after.h === base && r.after.chip === 'Up to date', r);
close(); await wait(300);

// 4. updates available: only the commit list (and the dirty hint) add height
window.__updates = {behind: 2, dirty: true, incoming: [
  {hash: 'aaaa111', subject: 'One', author: 'x', time: Date.now() / 1000 - 60},
  {hash: 'bbbb222', subject: 'Two', author: 'x', time: Date.now() / 1000 - 120}]};
r = await openAndWatch();
const list = document.getElementById('srv-update-list'), hint = document.getElementById('srv-update-hint');
check('updates available: chip, list and hint shown', /2 updates available/.test(r.after.chip) && !list.hidden && !hint.hidden, r.after);
const grew = r.after.h - base, added = list.offsetHeight + hint.offsetHeight;  // plus their gaps/margins (13px)
check('updates available: grows by just the new content', grew >= added && grew <= added + 16,
  {grew, list: list.offsetHeight, hint: hint.offsetHeight});
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    html = re.sub(r'<script[^>]*plotly[^>]*></script>', '', html)
    html = html.replace('<head>', '<head>' + STUB + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {TEST} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 800));</script></body>', 1)
    page = tmp_path / 'server.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1240, 500])
def test_server_dialog_never_resizes_while_loading(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 1000))
