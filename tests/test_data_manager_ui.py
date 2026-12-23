"""
The Data dialog (static/data-manager.js) on the real charts.html in headless
Chromium, against a stubbed /api/data/* that records every request: the
rename/merge flow (autocomplete, server preview, confirm, job progress,
chart remap), clearing a range, and retention editing.
"""
import json
import pathlib
import re
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
NOW = 1_795_000_000

OLD = ['ab01_4_bme_temperature', 'ab01_4_bme_humidity']
NEW = ['shop_bme_temperature', 'shop_bme_humidity']

OVERVIEW = {
    'stats': {OLD[0]: {'count': 700000, 'first': NOW - 200 * 86400, 'last': NOW - 86400},
              OLD[1]: {'count': 700000, 'first': NOW - 200 * 86400, 'last': NOW - 86400},
              NEW[0]: {'count': 5000, 'first': NOW - 86400, 'last': NOW},
              NEW[1]: {'count': 5000, 'first': NOW - 86400, 'last': NOW},
              'pi_cpu': {'count': 9000, 'first': NOW - 10 * 86400, 'last': NOW}},
    'nodes': [
        {'name': 'ab01-4', 'slug': 'ab01_4', 'series': OLD, 'count': 1400000, 'first': NOW - 200 * 86400, 'last': NOW - 86400,
         'radios': ['ab01-4'], 'radio_ids': [], 'gateway': 'gw'},
        {'name': 'Shop', 'slug': 'shop', 'series': NEW, 'count': 10000, 'first': NOW - 86400, 'last': NOW,
         'radios': ['ab01-4'], 'radio_ids': ['ab01-4'], 'gateway': 'gw', 'gateways': ['cabin-pi', 'home-pi']},
        {'name': 'Garage', 'slug': 'garage', 'series': [], 'count': 0, 'first': None, 'last': None,
         'radios': ['ab01-9'], 'radio_ids': ['ab01-9'], 'gateway': 'gw'},
    ],
    'external': {
        OLD[0]: {'id': OLD[0], 'name': 'ab01-4 Temperature', 'units': '°F', 'tags': ['ab01-4']},
        OLD[1]: {'id': OLD[1], 'name': 'ab01-4 Humidity', 'units': '%', 'tags': ['ab01-4']},
        NEW[0]: {'id': NEW[0], 'name': 'Shop Temperature', 'units': '°F', 'tags': ['Shop']},
        NEW[1]: {'id': NEW[1], 'name': 'Shop Humidity', 'units': '%', 'tags': ['Shop']},
    },
    'policies': {},
    'disk': {'db_size': 3.4e9, 'free': 8e11, 'total': 1e12, 'backup_needs': 4.5e9, 'can_backup': True},
    'backup': None, 'job': None,
    'schedule': {'next_run': NOW + 3600, 'last_run': None},
    'operations': [],
}
PLAN = {'from': 'ab01-4', 'to': 'Shop', 'merge_into_existing': True, 'samples': 1400000, 'overlap': 12, 'last_sample': NOW - 86400,
        'problems': [], 'moves': [
            {'from_id': OLD[0], 'to_id': NEW[0], 'from_name': 'ab01-4 Temperature', 'to_name': 'Shop Temperature', 'samples': 700000, 'overlap': 6, 'kind': 'merge'},
            {'from_id': OLD[1], 'to_id': NEW[1], 'from_name': 'ab01-4 Humidity', 'to_name': 'Shop Humidity', 'samples': 700000, 'overlap': 6, 'kind': 'merge'}]}

STUB = """
<script>
(function () {
  const OV = __OV__, PLAN = __PLAN__, OLD = __OLD__, NEW = __NEW__;
  function ok(body) {
    return Promise.resolve({ok: true, status: 200, statusText: 'OK',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  }
  window.__req = [];
  let jobPolls = 0, renamed = false;
  window.fetch = function (url, opts) {
    url = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '');
    const path = url.split('?')[0];
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    window.__req.push({method, path, url, body});
    if (path === '/api/timeseries/list') return ok(Object.values(OV.external).concat([{id: 'pi_cpu', name: 'CPU', units: '%'}]));
    if (path === '/api/timeseries/renames') return ok({renames: renamed ? [{seq: 1, old_id: OLD[0], new_id: NEW[0]}, {seq: 2, old_id: OLD[1], new_id: NEW[1]}] : []});
    if (path === '/api/data/overview') return ok(OV);
    if (path === '/api/data/rename/plan') return ok({success: true, plan: Object.assign({}, PLAN, {to: body.to},
      body.to === 'Garage' ? {warnings: ['Different radios: ab01-4 is radio ab01-4, Garage is radio ab01-9']} : {warnings: []})});
    if (path === '/api/data/rename') return ok({success: true, job: {id: 'J1', status: 'running'}});
    if (path === '/api/data/job/J1') {
      jobPolls++;
      const done = jobPolls >= 3;
      if (done) renamed = true;
      return ok({success: true, job: {id: 'J1', kind: 'rename', title: 'Merging ab01-4 → Shop', status: done ? 'done' : 'running',
        result: done ? {moved: 1399988, dropped_duplicates: 12} : null,
        steps: [{key: 'backup', label: 'Backing up the database', state: done || jobPolls > 1 ? 'done' : 'running', progress: jobPolls > 1 ? 1 : 0.5},
                {key: 'work', label: 'Merging ab01-4 → Shop', state: done ? 'done' : jobPolls > 1 ? 'running' : 'pending', progress: done ? 1 : 0.4}]}});
    }
    if (path === '/api/data/delete_node/plan') return ok({success: true, plan: {name: body.name, series_ids: OLD, samples: 1400000,
      first: OV.nodes[0].first, last: OV.nodes[0].last,
      series: OLD.map(id => ({id, name: OV.external[id].name, units: OV.external[id].units, samples: 700000, first: OV.nodes[0].first, last: OV.nodes[0].last}))}});
    if (path === '/api/data/delete_node') return ok({success: true, job: {id: 'J3', status: 'running'}});
    if (path === '/api/data/job/J3') return ok({success: true, job: {id: 'J3', kind: 'delete_node', title: 'Deleting node ab01-4', status: 'done', result: {deleted: 1400000}, steps: []}});
    if (path === '/api/data/clear/plan') return ok({success: true, samples: 4321});
    if (path === '/api/data/clear') return ok({success: true, job: {id: 'J2', status: 'running'}});
    if (path === '/api/data/job/J2') return ok({success: true, job: {id: 'J2', kind: 'clear', title: 'Clearing', status: 'done', result: {deleted: 4321}, steps: []}});
    if (path === '/api/data/retention/preview') return ok({success: true, samples: body.policies['*'] ? 77 : 0, plan: body.policies['*'] ? [{series_id: OLD[0], samples: 77}] : []});
    if (path === '/api/data/retention' && method === 'PUT') return ok({success: true, policies: body.policies});
    if (path === '/api/timeseries/data/batch') return ok([]);
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([{id: 'c1', name: 'Shop temp', seriesIds: [OLD[0], 'pi_cpu'], colors: {[OLD[0]]: '#ff0000'}}]));
  localStorage.setItem('selectedSensors', JSON.stringify([OLD[1], NEW[1], 'pi_cpu']));
})();
</script>
"""

TEST = r"""
const req = (path, method) => window.__req.filter(r => r.path === path && (!method || r.method === method));
const until = async (fn, ms = 4000) => { const t = Date.now(); while (Date.now() - t < ms) { if (fn()) return true; await wait(40); } return false; };
DataManager.open('nodes');
await until(() => document.querySelector('.node-card'));
document.getElementById('dataModal').click();   // the backdrop
await wait(50);
check('a click outside leaves the Data dialog open (only its X closes it)', Cockpit.isModalOpen('dataModal'));
const cards = Array.from(document.querySelectorAll('.node-card'));
check('one card per node', cards.length === 3 && cards[0].dataset.node === 'ab01-4');
check('radio id chip comes from the gateway identity', !cards[0].querySelector('.node-radio')
  && document.querySelector('.node-card[data-node="Shop"] .node-radio').textContent === 'ab01-4');
const twice = document.querySelectorAll('.node-gateways');
check('a node two gateways push says so, no other does', twice.length === 1 && !!twice[0].closest('.node-card[data-node="Shop"]')
  && /Comes from 2 gateways: cabin-pi, home-pi/.test(twice[0].textContent) && twice[0].scrollWidth <= twice[0].clientWidth, twice.length);
check('summary shows totals', /1\.4M/.test(document.getElementById('data-summary').textContent), document.getElementById('data-summary').textContent);

// --- rename ab01-4: autocomplete, preview, confirm, job, remap
const card = cards[0];
card.querySelector('.rename-btn').click();
const input = card.querySelector('.rename-input');
input.dispatchEvent(new Event('focus'));
input.value = 'sh';
input.dispatchEvent(new Event('input'));
const sugg = Array.from(card.querySelectorAll('.suggest-item')).map(e => e.textContent);
check('autocomplete offers existing nodes as merge targets', sugg.length === 1 && /Shop/.test(sugg[0]) && /merge/.test(sugg[0]), sugg);
check('a node on the same radio is marked', /same radio/.test(sugg[0]), sugg);
input.value = '';
input.dispatchEvent(new Event('input'));
const all = Array.from(card.querySelectorAll('.suggest-item')).map(e => e.textContent);
check('same-radio node is suggested first; another radio is named', all.length === 2 && /^Shop/.test(all[0]) && /ab01-9/.test(all[1]) && !/same radio/.test(all[1]), all);
input.value = 'sh';
input.dispatchEvent(new Event('input'));
card.querySelector('.suggest-item').dispatchEvent(new MouseEvent('mousedown', {bubbles: true}));
await until(() => card.querySelector('.plan-row'));
check('picking fills the name and asks the server for a plan', input.value === 'Shop' && req('/api/data/rename/plan').some(r => r.body.from === 'ab01-4' && r.body.to === 'Shop'));
check('preview lists every series move', card.querySelectorAll('.plan-row').length === 2 && /merge/.test(card.querySelector('.plan-row').textContent));
check('preview explains the overlap rule', /12 samples share a timestamp with Shop/.test(card.textContent));
const go = Array.from(card.querySelectorAll('.rename-actions .btn')).find(b => /Merge into Shop/.test(b.textContent));
check('backup is on by default', card.querySelector('.backup-check input').checked);
go.click();
await until(() => Cockpit.isModalOpen('confirmModal'));
check('asks for confirmation before changing anything', req('/api/data/rename').length === 0);
document.getElementById('confirm-ok').click();
await until(() => req('/api/data/rename').length);
check('merge request carries the backup choice', req('/api/data/rename')[0].body.backup === true && req('/api/data/rename')[0].body.to === 'Shop');
await until(() => document.querySelector('#data-job .job-step'));
check('job progress shows the backup and work steps', document.querySelectorAll('#data-job .job-step').length === 2);
check('no stray "null" in the job panel', !/null|undefined/.test(document.getElementById('data-job').textContent), document.getElementById('data-job').textContent);
await until(() => /Finished/.test(document.getElementById('data-job').textContent), 8000);
await until(() => req('/api/timeseries/renames').length >= 2);
await wait(150);
const charts = JSON.parse(localStorage.getItem('chartConfigs'));
check('charts follow the rename (ids + colors)', JSON.stringify(charts[0].seriesIds) === JSON.stringify([__NEW0__, 'pi_cpu'])
  && charts[0].colors[__NEW0__] === '#ff0000' && !(__OLD0__ in charts[0].colors), charts[0]);
check('sensor picks follow the rename without duplicates', localStorage.getItem('selectedSensors') === JSON.stringify([__NEW1__, 'pi_cpu']),
  localStorage.getItem('selectedSensors'));
check('the rename log is applied once per device', localStorage.getItem('cockpit.renames.seq') === '2');

// --- series tab: select, clear older than 6 months
document.querySelector('#data-tabs [data-tab="series"]').click();
await until(() => document.querySelector('.series-row:not(.series-header)'));
const rowsBox = document.querySelector('.series-rows');
check('series rows are their own scroll region under a fixed header', getComputedStyle(rowsBox).overflowY === 'auto'
  && !rowsBox.contains(document.querySelector('.series-header')),
  [getComputedStyle(rowsBox).overflowY, rowsBox.contains(document.querySelector('.series-header'))]);
const sIcon = document.querySelector('.series-toolbar .chip-search .icon').getBoundingClientRect();
const sInput = document.querySelector('.series-toolbar .chip-search .input').getBoundingClientRect();
check('search icon sits inside the field', sIcon.top > sInput.top && sIcon.bottom < sInput.bottom && sIcon.left > sInput.left,
  [sIcon.top, sIcon.bottom, sInput.top, sInput.bottom]);
const row = Array.from(document.querySelectorAll('.series-row:not(.series-header)')).find(r => r.textContent.includes(__OLD1__));
row.querySelector('input').click();
check('selecting shows the selection bar', !document.querySelector('.selection-bar').hidden);
Array.from(document.querySelectorAll('.selection-bar .btn')).find(b => /Clear a range/.test(b.textContent)).click();
Array.from(document.querySelectorAll('.clear-presets button')).find(b => b.textContent === '6 months').click();
await until(() => /Deletes 4,321 samples/.test(document.querySelector('.clear-drawer').textContent));
const cp = req('/api/data/clear/plan').slice(-1)[0];
check('clear preview asks for exactly that range', cp.body.series_ids.length === 1 && cp.body.start === null
  && Math.abs(cp.body.end - (Date.now() / 1000 - 182 * 86400)) < 60, cp.body);
Array.from(document.querySelectorAll('.clear-drawer .btn')).find(b => /Delete/.test(b.textContent)).click();
await until(() => Cockpit.isModalOpen('confirmModal'));
document.getElementById('confirm-ok').click();
await until(() => req('/api/data/clear').length);
check('clear runs only after confirmation', req('/api/data/clear').length === 1 && req('/api/data/clear')[0].body.backup === true);

// --- retention: default 1 year, preview, save
await wait(300);
document.querySelector('#data-tabs [data-tab="retention"]').click();
await until(() => document.querySelector('.retention-seg'));
Array.from(document.querySelector('.retention-seg').querySelectorAll('button')).find(b => b.textContent === '1 year').click();
await until(() => /deletes 77 samples/.test(document.querySelector('.retention-preview').textContent));
check('preview shows what the policy would delete', true);
check('nothing saved by previewing', req('/api/data/retention', 'PUT').length === 0);
Array.from(document.querySelectorAll('.rename-actions .btn')).find(b => /Save policy/.test(b.textContent)).click();
await until(() => req('/api/data/retention', 'PUT').length);
check('save sends the policy', JSON.stringify(req('/api/data/retention', 'PUT')[0].body.policies) === '{"*":365}',
  req('/api/data/retention', 'PUT')[0].body);

// --- delete a node: summary confirm, backup choice, then the job
await wait(300);
document.querySelector('#data-tabs [data-tab="nodes"]').click();
await until(() => document.querySelector('.node-card .node-delete'));
document.querySelector('.node-card[data-node="ab01-4"] .node-delete').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
const cm = document.getElementById('confirmModal'), cbody = document.getElementById('confirm-body');
check('delete asks first, with the server-resolved plan', req('/api/data/delete_node/plan').length === 1
  && req('/api/data/delete_node/plan')[0].body.name === 'ab01-4' && req('/api/data/delete_node').length === 0);
check('the confirm summarises what goes', /Delete ab01-4\?/.test(document.getElementById('confirm-title').textContent)
  && /1\.4M/.test(cbody.querySelector('.delete-stats').textContent) && cbody.querySelectorAll('.delete-series').length === 2
  && document.getElementById('confirm-ok').textContent === 'Delete 1.4M samples'
  && document.querySelector('#confirm-icon use').getAttribute('href') === '#i-trash' && cm.classList.contains('confirm-wide'),
  cbody.textContent);
check('a node that stopped reporting gets no live warning', !cbody.querySelector('.callout.warn'));
await wait(60);
check('focus starts on Cancel, so Enter cannot delete', document.activeElement === document.getElementById('confirm-cancel'), document.activeElement && document.activeElement.id);
const bcb = cbody.querySelector('.backup-check input');
check('backup defaults on in the delete confirm', bcb.checked);
bcb.click();
check('turning the backup off says it cannot be undone', cbody.querySelector('.delete-note').classList.contains('is-bad')
  && /can’t be undone/.test(cbody.querySelector('.delete-note').textContent));
document.getElementById('confirm-ok').click();
await until(() => req('/api/data/delete_node').length);
check('delete sends the node and the backup choice', JSON.stringify(req('/api/data/delete_node')[0].body) === '{"name":"ab01-4","backup":false}',
  req('/api/data/delete_node')[0].body);
await until(() => /Finished/.test(document.getElementById('data-job').textContent));
check('delete job reports completion', /Deleting node ab01-4/.test(document.getElementById('data-job').textContent));
// the shared dialog goes back to plain text for the next caller
const p2 = Cockpit.confirm({title: 'Plain', body: 'Just words'});
await wait(50);
check('the confirm dialog resets after rich content', cbody.textContent === 'Just words' && !cbody.querySelector('.delete-node')
  && !cm.classList.contains('confirm-wide') && document.querySelector('#confirm-icon use').getAttribute('href') === '#i-alert-triangle');
document.getElementById('confirm-cancel').click();
check('cancel resolves false', (await p2) === false);

// --- merging into a different radio: loud warning, "Merge anyway", Cancel focused
await wait(200);
const c4 = document.querySelector('.node-card[data-node="ab01-4"]');
if (!c4.classList.contains('is-renaming')) c4.querySelector('.rename-btn').click();
const in4 = c4.querySelector('.rename-input');
in4.value = 'Garage';
in4.dispatchEvent(new Event('input'));
await until(() => c4.querySelector('.radio-warning'));
check('different radios: red warning in the preview', /Different radios: ab01-4 is radio ab01-4, Garage is radio ab01-9/.test(c4.querySelector('.radio-warning').textContent));
const anyway = Array.from(c4.querySelectorAll('.rename-actions .btn')).find(b => /Merge anyway/.test(b.textContent));
check('the button says Merge anyway, danger-styled', anyway && anyway.classList.contains('btn-danger-solid'));
const renamesBefore = req('/api/data/rename').length;
anyway.click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('the confirm repeats the warning, starting on Cancel', /Different radios/.test(document.getElementById('confirm-body').textContent)
  && document.getElementById('confirm-ok').textContent === 'Merge anyway' && document.activeElement === document.getElementById('confirm-cancel'));
document.getElementById('confirm-cancel').click();
await wait(100);
check('cancelling sends nothing', req('/api/data/rename').length === renamesBefore);
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    subs = {'OV': OVERVIEW, 'PLAN': PLAN, 'OLD': OLD, 'NEW': NEW,
            'NEW0': NEW[0], 'NEW1': NEW[1], 'OLD0': OLD[0], 'OLD1': OLD[1]}
    stub, test = STUB, TEST
    for k, v in subs.items():
        stub = stub.replace(f'__{k}__', json.dumps(v))
        test = test.replace(f'__{k}__', json.dumps(v))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    html = html.replace('</body>', f'<script>window.addEventListener("load", () => setTimeout(async () => {{\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   f'finish(); }}, 1500));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_data_dialog_flows(tmp_path):
    _assert_all(_run(_render(tmp_path), 1440, 2000))
