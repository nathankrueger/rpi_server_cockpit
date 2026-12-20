"""
The formula series editor (static/formulas.js) on the real charts.html in
headless Chromium, against a stubbed API that records every request: from
"Edit chart" → New formula with the chart's series as A and B, the live
preview and units hint, an error from the server, templates, creating it
(added to the chart), editing it from its pill, picking an input by search,
and deleting it.
"""
import json
import pathlib
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SERIES = [
    {'id': 'inside', 'name': 'Inside', 'units': '°F', 'category': 'Remote Sensors', 'tags': []},
    {'id': 'outside', 'name': 'Outside', 'units': '°F', 'category': 'Weather', 'tags': []},
    {'id': 'humid', 'name': 'Shop Humidity', 'units': '%', 'category': 'Remote Sensors', 'tags': []},
]

STUB = """
<script>
(function () {
  const BASE = __SERIES__;
  let formulas = [];
  function reply(status, body) {
    return Promise.resolve({ok: status < 400, status, statusText: 'X',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  }
  const ok = (b) => reply(200, b);
  window.__req = [];
  const entry = (id, d) => ({id, name: d.name, units: d.units, category: 'Formulas', tags: ['formula'],
    description: '= ' + d.expr, derived: {expr: d.expr, inputs: d.inputs, missing: []}});
  window.fetch = function (url, opts) {
    url = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '');
    const path = url.split('?')[0];
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    window.__req.push({method, path, url, body});
    if (path === '/api/timeseries/list') return ok(BASE.concat(formulas));
    if (path === '/api/timeseries/renames') return ok({renames: []});
    if (path === '/api/timeseries/derived/preview') {
      if (/-\\s*$/.test(body.expr)) return reply(400, {success: false, error: 'That isn’t a formula near character 4: check the brackets and operators', field: 'expr'});
      const now = Date.now() / 1000;
      const pts = Array.from({length: 30}, (_, i) => ({timestamp: now - (29 - i) * 600, value: 50 + i / 10}));
      const mixed = Object.values(body.inputs).includes('humid');
      return ok({success: true, points: pts, latest: pts[pts.length - 1], min: 50, max: 52.9, count: 1440, hours: 24,
        units_hint: mixed ? '' : '°F'});
    }
    if (path === '/api/timeseries/derived' && method === 'POST') {
      const e = entry('fx_inside_outside', body);
      formulas = [e];
      return reply(201, {success: true, series: e});
    }
    if (path.startsWith('/api/timeseries/derived/') && method === 'PUT') {
      const e = entry(path.split('/').pop(), body);
      formulas = [e];
      return ok({success: true, series: e});
    }
    if (path.startsWith('/api/timeseries/derived/') && method === 'DELETE') {
      formulas = [];
      return ok({success: true});
    }
    if (path === '/api/timeseries/data/batch') return ok([]);
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([{id: 'c1', name: 'Temps', seriesIds: ['inside', 'outside'], nameManuallySet: true}]));
})();
</script>
"""

TEST = r"""
const req = (path, method) => window.__req.filter(r => r.path === path && (!method || r.method === method));
const until = async (fn, ms = 4000) => { const t = Date.now(); while (Date.now() - t < ms) { if (fn()) return true; await wait(40); } return false; };
const body = () => document.getElementById('formula-body');
const letters = () => Array.from(body().querySelectorAll('.fx-input')).map(r => [r.dataset.letter, r.querySelector('.fx-pick-input').value]);
const type = (el, v) => { el.value = v; el.dispatchEvent(new Event('input', {bubbles: true})); };

openManageChartsModal(false, 'c1');
await wait(100);
document.querySelector('#manage-charts-modal .new-formula-btn').click();
await until(() => Cockpit.isModalOpen('formula-modal') && body().querySelector('.fx-input'));
check('Edit chart → New formula seeds A and B with the chart’s series', JSON.stringify(letters()) === JSON.stringify([['A', 'Inside'], ['B', 'Outside']]), letters());
check('the formula starts as A - B', document.getElementById('formula-expr').value === 'A - B');
check('it stacks over Manage charts', Cockpit.isModalOpen('manage-charts-modal'));
document.getElementById('formula-modal').click();
document.getElementById('manage-charts-modal').click();
await wait(50);
check('a click outside closes neither (only the X does)', Cockpit.isModalOpen('formula-modal') && Cockpit.isModalOpen('manage-charts-modal'));
await until(() => document.querySelector('#formula-preview .fx-now-val'));
const pv = req('/api/timeseries/derived/preview')[0];
check('the preview asks the server for that draft', pv && pv.body.expr === 'A - B' && pv.body.inputs.A === 'inside' && pv.body.inputs.B === 'outside' && pv.body.hours === 24, pv && pv.body);
check('the preview shows the latest value, a sparkline and the range',
  document.querySelector('#formula-preview .fx-now-val').textContent === '52.90'
  && document.querySelector('#formula-preview .fx-spark path.line').getAttribute('d').length > 20
  && /Low 50\.00/.test(document.getElementById('formula-preview').textContent), document.getElementById('formula-preview').textContent);
check('units follow the inputs’ (°F − °F = °F)', document.getElementById('formula-units').value === '°F');
check('the name suggests itself from the inputs', document.getElementById('formula-name').placeholder === 'Inside − Outside', document.getElementById('formula-name').placeholder);
const previewBox = document.getElementById('formula-preview').getBoundingClientRect().height;

// an error from the server shows under the formula, and the preview keeps its size
type(document.getElementById('formula-expr'), 'A -');
await until(() => !document.getElementById('formula-error').hidden);
check('a bad formula says why', /isn’t a formula/.test(document.getElementById('formula-error').textContent)
  && document.getElementById('formula-expr').classList.contains('is-invalid'));
check('the preview box keeps its height', Math.abs(document.getElementById('formula-preview').getBoundingClientRect().height - previewBox) < 1,
  [previewBox, document.getElementById('formula-preview').getBoundingClientRect().height]);
check('typing is debounced: one request per pause', req('/api/timeseries/derived/preview').length === 2, req('/api/timeseries/derived/preview').length);

// templates
document.querySelector('.fx-template[data-expr="(A + B) / 2"]').click();
await until(() => document.getElementById('formula-error').hidden);
check('a template fills the formula and clears the error', document.getElementById('formula-expr').value === '(A + B) / 2');
check('…and the name suggestion follows', document.getElementById('formula-name').placeholder === 'Average of Inside and Outside');
document.querySelector('.fx-template[data-expr="(A - 32) * 5 / 9"]').click();
await wait(50);
check('a one-input template keeps a picked B (it’s not empty), so the server can say it’s unused', letters().length === 2);
const placeholder = () => document.getElementById('formula-name').placeholder;
document.querySelector('.fx-template[data-expr="max(A, B)"]').click();
await until(() => placeholder() === 'Highest of Inside and Outside');
check('Highest: max of every input, named for them', document.getElementById('formula-expr').value === 'max(A, B)'
  && placeholder() === 'Highest of Inside and Outside', placeholder());
check('…and Lowest beside it', !!document.querySelector('.fx-template[data-expr="min(A, B)"]'));
document.querySelector('.fx-template[data-expr="deriv(A - B)"]').click();
await until(() => placeholder() === 'Rate of change of Inside − Outside');
check('a derivative template, named for what it measures', document.getElementById('formula-expr').value === 'deriv(A - B)'
  && placeholder() === 'Rate of change of Inside − Outside', placeholder());
type(document.getElementById('formula-expr'), 'deriv(deriv(A), 1, 60)');
await until(() => placeholder() === '2nd derivative of Inside');
check('nested derivatives add up their orders in the name', placeholder() === '2nd derivative of Inside', placeholder());
check('the help says how derivatives work', /deriv\(x\) is how fast x changes, per hour/.test(body().textContent)
  && /deriv\(A, 2, 120\)/.test(body().textContent));
document.querySelector('.fx-template[data-expr="A - B"]').click();
await until(() => req('/api/timeseries/derived/preview').slice(-1)[0].body.expr === 'A - B');

// create
document.getElementById('formula-save').click();
await until(() => !Cockpit.isModalOpen('formula-modal'));
const post = req('/api/timeseries/derived', 'POST')[0];
check('Create sends the suggested name, units, formula and inputs', post && JSON.stringify(post.body) === JSON.stringify(
  {name: 'Inside − Outside', units: '°F', expr: 'A - B', inputs: {A: 'inside', B: 'outside'}}), post && post.body);
await until(() => document.querySelector('#charts-list .series-pill-formula'));
const cfg = JSON.parse(localStorage.getItem('chartConfigs'))[0];
check('the new series is added to the chart it was made for', JSON.stringify(cfg.seriesIds) === JSON.stringify(['inside', 'outside', 'fx_inside_outside']), cfg.seriesIds);
check('its pill is marked as a formula and opens the editor', !!document.querySelector('#charts-list .series-pill-formula .series-pill-fx'));

// edit it from the pill
document.querySelector('#charts-list .series-pill-formula').click();
await until(() => Cockpit.isModalOpen('formula-modal') && body().querySelector('.fx-input'));
check('the editor opens on the saved formula', document.getElementById('formula-title').textContent === 'Edit formula'
  && document.getElementById('formula-save').textContent === 'Save' && !document.getElementById('formula-delete').hidden
  && document.getElementById('formula-name').value === 'Inside − Outside');

// add an input by searching for it
body().querySelector('.fx-add-input').click();
await wait(50);
const pickC = body().querySelector('.fx-input[data-letter="C"] .fx-pick-input');
check('Add input adds C and focuses its search', !!pickC && document.activeElement === pickC);
type(pickC, 'hum');
const results = body().querySelectorAll('.fx-input[data-letter="C"] .search-result-item');
check('search finds stored series, never formulas', results.length === 1 && /Shop Humidity/.test(results[0].textContent), results.length);
results[0].click();
await wait(50);
check('picking fills C and moves on to the formula', JSON.stringify(letters()[2]) === JSON.stringify(['C', 'Shop Humidity'])
  && document.activeElement === document.getElementById('formula-expr'));
check('Highest and Lowest take every input', !!document.querySelector('.fx-template[data-expr="max(A, B, C)"]')
  && !!document.querySelector('.fx-template[data-expr="min(A, B, C)"]'));
type(document.getElementById('formula-expr'), 'A - B + C * 0');
await until(() => (req('/api/timeseries/derived/preview').slice(-1)[0] || {body: {}}).body.expr === 'A - B + C * 0');
await wait(100);
check('edited units stay as the user left them', document.getElementById('formula-units').value === '°F');
document.getElementById('formula-save').click();
await until(() => req('/api/timeseries/derived/fx_inside_outside', 'PUT').length);
const put = req('/api/timeseries/derived/fx_inside_outside', 'PUT')[0];
check('Save updates the same series', put.body.expr === 'A - B + C * 0' && put.body.inputs.C === 'humid' && put.body.name === 'Inside − Outside', put.body);
await until(() => !Cockpit.isModalOpen('formula-modal'));

// every chart's series search ends with "New formula…"
const search = document.querySelector('#charts-list .chart-series-search');
search.dispatchEvent(new Event('focus'));
await wait(30);
const last = Array.from(document.querySelectorAll('#charts-list .chart-search-results .search-result-item')).pop();
check('series search offers a new formula last', last && last.classList.contains('formula-result') && /New formula/.test(last.textContent));

// delete
document.querySelector('#charts-list .series-pill-formula').click();
await until(() => Cockpit.isModalOpen('formula-modal') && !document.getElementById('formula-delete').hidden);
document.getElementById('formula-delete').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('delete asks first, starting on Cancel', document.activeElement === document.getElementById('confirm-cancel')
  && req('/api/timeseries/derived/fx_inside_outside', 'DELETE').length === 0);
document.getElementById('confirm-ok').click();
await until(() => req('/api/timeseries/derived/fx_inside_outside', 'DELETE').length && !Cockpit.isModalOpen('formula-modal'));
check('deleted after confirming', req('/api/timeseries/derived/fx_inside_outside', 'DELETE').length === 1);
await wait(100);
check('its pill now reads missing', /fx_inside_outside \(missing\)/.test(document.getElementById('charts-list').textContent));
"""


def _render(tmp_path, test=TEST):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    stub = STUB.replace('__SERIES__', json.dumps(SERIES))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    html = html.replace('</body>', f'<script>window.addEventListener("load", () => setTimeout(async () => {{\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   f'finish(); }}, 1500));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 600])
def test_formula_editor(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 1600))
