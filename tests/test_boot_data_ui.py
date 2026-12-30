"""Boot data on the real dashboard (routes/boot.py + Cockpit.fetchJSON / sync / renames).

Renders templates/index.html with an embedded boot block, as the server does, and
a fetch stub that records every GET (tests/test_layout.py's harness). The page
must draw its services and stats without a single request for what the HTML
already answered, apply the embedded UI state and series renames exactly as it
would have from the network, and use each answer once: the next request for a
URL goes to the server.
"""
import shutil

import pytest

from tests.test_layout import FIXTURES, _render_dashboard
from tests.test_sortable import _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

BOOTED = ['/api/ui_state', '/api/timeseries/renames', '/api/services', '/api/remote_machines',
          '/api/remote_machines/status', '/api/devices', '/api/automations', '/api/status', '/api/system', '/api/devices/status']

BOOT = {url: FIXTURES[url] for url in BOOTED if url in FIXTURES}
BOOT['/api/ui_state'] = {'revision': 9, 'updated': {}, 'values': {
    'selectedSensors': '["old_id"]', 'cockpit.clock24h': 'true'}}
BOOT['/api/timeseries/renames'] = {'renames': [
    {'seq': 2, 'old_id': 'zzz', 'new_id': 'yyy'},         # older than this device's seq: skipped
    {'seq': 5, 'old_id': 'old_id', 'new_id': 'mid_id'},
    {'seq': 7, 'old_id': 'mid_id', 'new_id': 'new_id'},   # chained: old -> mid -> new
]}

SEED = """
localStorage.clear();
localStorage.setItem('cockpit.renames.seq', '4');
"""

TEST = r"""
const BOOTED = %(booted)s;
for (let i = 0; i < 60 && !/Running/.test((document.getElementById('alpha-status') || {}).textContent || ''); i++) await wait(50);
check('services render with their status, from the page alone',
  /Running/.test(document.getElementById('alpha-status').textContent), document.getElementById('alpha-status').textContent);
check('system stats render from the page alone', /12/.test(document.getElementById('cpu-value').textContent),
  document.getElementById('cpu-value').textContent);
check('automations render from the page alone', !!document.querySelector('#automations-grid [data-widget-id]'));
const fetched = window.__gets.filter(p => BOOTED.includes(p));
check('no request for anything the page embedded', fetched.length === 0, window.__gets);
check('the embedded UI state was applied', localStorage.getItem('cockpit.clock24h') === 'true'
  && localStorage.getItem('cockpit.sync.revision') === '9');
check('embedded renames newer than this device were applied, chained',
  localStorage.getItem('selectedSensors') === '["new_id"]' && localStorage.getItem('cockpit.renames.seq') === '7',
  [localStorage.getItem('selectedSensors'), localStorage.getItem('cockpit.renames.seq')]);
await Cockpit.fetchJSON('/api/status');
check('an answer is used once: the next request for it goes to the server',
  window.__gets.filter(p => p === '/api/status').length === 1, window.__gets);
""" % {'booted': BOOTED}

FALLBACK_TEST = r"""
for (let i = 0; i < 60 && !/Running/.test((document.getElementById('alpha-status') || {}).textContent || ''); i++) await wait(50);
check('without boot data the page fetches and renders as before',
  /Running/.test(document.getElementById('alpha-status').textContent)
  && ['/api/ui_state', '/api/services', '/api/status'].every(p => window.__gets.includes(p)), window.__gets);
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_dashboard_renders_from_boot_data_without_round_trips(tmp_path):
    page = _render_dashboard(tmp_path, TEST, SEED, boot=BOOT)
    _assert_all(_run(page, 1440, 2000))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_dashboard_without_boot_data_still_fetches(tmp_path):
    page = _render_dashboard(tmp_path, FALLBACK_TEST, SEED)
    _assert_all(_run(page, 1440, 2000))
