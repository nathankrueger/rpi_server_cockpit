"""
Charts → Data → Sources (static/data-sources.js) on the real charts.html in
headless Chromium, against a stub of /api/sources/ambient that behaves like
the server (timeseries/ambient.py) and records every request: it shows
before the slow overview lands and keeps a half-typed key when it does;
refused keys, connecting, the station and its readings, picking readings
(one save per pause), polls patching values in place, fetching history with
progress, pausing, the Rename shortcut, and disconnecting (asked first).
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
MAC = '00:0E:C6:20:0F:7B'

FIELDS = [
    # key, label, group, units, value, default
    ('tempf', 'Outdoor Temperature', 'Outdoor', '°F', 41.2, True),
    ('humidity', 'Outdoor Humidity', 'Outdoor', '%', 55, True),
    ('tempinf', 'Indoor Temperature', 'Indoor', '°F', 68.9, True),
    ('windspeedmph', 'Wind Speed', 'Wind', 'mph', 3.4, True),
    ('baromrelin', 'Pressure', 'Pressure', 'hPa', 1013.21, True),
    ('battout', 'Outdoor Battery', 'Battery', '', 1, False),
]

STUB = """
<script>
(function () {
  const MAC = __MAC__;
  const FIELDS = __FIELDS__;
  function reply(status, body, delay) {
    const r = {ok: status < 400, status, statusText: 'X',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))};
    return delay ? new Promise(res => setTimeout(() => res(r), delay)) : Promise.resolve(r);
  }
  const ok = (b, d) => reply(200, b, d);
  window.__req = [];
  window.__overviewDone = false;
  const S = window.__server = {configured: false, enabled: false, polled: false, picks: null, backfill: null, gets: 0};
  const values = Object.fromEntries(FIELDS.map(f => [f[0], f[4]]));
  window.__values = values;
  function status() {
    const on = S.configured && S.enabled;
    const recording = (k) => S.picks ? S.picks.includes(k) : FIELDS.find(f => f[0] === k)[5];
    const fields = FIELDS.map(([key, label, group, units, _v, def]) => ({key, label, group, units, value: values[key],
      recording: recording(key), default: def, series_id: 'weather_station_' + key, description: ''}));
    return {configured: S.configured, enabled: S.enabled,
      keys: {application_key: S.configured, api_key: S.configured},
      state: !on ? 'off' : S.polled ? 'ok' : 'connecting', error: null,
      last_poll: Date.now() / 1000, last_ok: S.polled ? Date.now() / 1000 - 5 : null, poll_seconds: 60,
      devices: on && S.polled ? [{mac: MAC, name: 'Kalispell PWS', location: 'Kalispell', last_reading: Date.now() / 1000 - 40,
        node: 'Weather station', fields, recording: fields.filter(f => f.recording).length}] : [],
      backfill: S.backfill, config_error: null, account_url: 'https://ambientweather.net/account', now: Date.now() / 1000};
  }
  window.fetch = function (url, opts) {
    url = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '');
    const path = url.split('?')[0];
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    window.__req.push({method, path, url, body});
    if (path === '/api/timeseries/list') return ok([]);
    if (path === '/api/timeseries/renames') return ok({renames: []});
    if (path === '/api/data/overview') {
      return ok({stats: {}, nodes: [], external: {}, policies: {}, backup: null, job: null, operations: [],
        disk: {db_size: 1e9, free: 8e11, total: 1e12, backup_needs: 2e9, can_backup: true},
        schedule: {next_run: null, last_run: null}}, 1200).then(r => { window.__overviewDone = true; return r; });
    }
    if (path === '/api/sources/ambient' && method === 'GET') {
      S.gets++;
      if (S.configured && S.enabled) S.polled = true;
      if (S.backfill && S.backfill.running) {
        S.backfill.done = Math.min(S.backfill.total, S.backfill.done + Math.ceil(S.backfill.total / 2));
        S.backfill.samples += 2016;
        if (S.backfill.done >= S.backfill.total) Object.assign(S.backfill, {running: false, finished_at: Date.now() / 1000});
      }
      return ok(status());
    }
    if (path === '/api/sources/ambient' && method === 'PUT') {
      if (body.application_key || body.api_key) {
        if (body.api_key === 'wrong') return reply(400, {success: false, error: 'Ambient Weather doesn’t accept that API key.'});
        S.configured = true; S.enabled = true;
      }
      if (body.forget) { S.configured = false; S.enabled = false; S.polled = false; }
      if ('enabled' in body) S.enabled = body.enabled;
      if (body.devices) S.picks = body.devices[MAC].fields;
      return ok(status(), 80);
    }
    if (path === '/api/sources/ambient/backfill') {
      S.backfill = {running: true, days: body.days, done: 0, total: body.days, samples: 0, error: null, started_at: Date.now() / 1000, finished_at: null};
      return ok({success: true, backfill: S.backfill});
    }
    if (path === '/api/timeseries/data/batch') return ok([]);
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([]));
})();
</script>
"""

TEST = r"""
const req = (path, method) => window.__req.filter(r => r.path === path && (!method || r.method === method));
const until = async (fn, ms = 5000) => { const t = Date.now(); while (Date.now() - t < ms) { if (fn()) return true; await wait(40); } return false; };
const card = () => document.querySelector('#data-body .source-card');
const type = (el, text) => { el.focus(); el.value = text; el.dispatchEvent(new Event('input', {bubbles: true})); };
const API = '/api/sources/ambient';

DataManager.open('sources');
await until(() => card());
check('the Sources tab draws before the slow overview lands', !!card() && !window.__overviewDone);
check('the tab is selected', document.querySelector('#data-tabs [data-tab="sources"]').getAttribute('aria-selected') === 'true');
check('not connected: the chip says so', /Not connected/.test(card().querySelector('.source-state').textContent));
const link = card().querySelector('.source-steps a');
check('the steps link to the account page, in a new tab', link && link.href === 'https://ambientweather.net/account' && link.target === '_blank');
const appKey = document.getElementById('awn-application-key');
check('keys are password fields', appKey.type === 'password' && document.getElementById('awn-api-key').type === 'password');

// a half-typed key survives the overview landing
type(appKey, 'app-123');
await until(() => window.__overviewDone);
await wait(150);
check('the overview landing keeps what was typed', document.getElementById('awn-application-key').value === 'app-123'
  && document.getElementById('awn-application-key') === appKey);

// refused keys
check('Connect with one key asks for both, without a request', (() => {
  card().querySelector('.source-connect').click();
  return req(API, 'PUT').length === 0;
})());
await wait(30);
check('…and says what’s missing', /both keys/.test(card().querySelector('.callout.bad').textContent));
type(document.getElementById('awn-api-key'), 'wrong');
document.getElementById('awn-api-key').dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
await until(() => req(API, 'PUT').length === 1 && !card().querySelector('.source-connect').disabled);
check('Enter connects with both keys', JSON.stringify(req(API, 'PUT')[0].body) === JSON.stringify({application_key: 'app-123', api_key: 'wrong'}));
check('a refused key shows Ambient Weather’s reason', /doesn’t accept that API key/.test(card().querySelector('.callout.bad').textContent));
check('…and the form keeps both keys to fix', document.getElementById('awn-application-key').value === 'app-123'
  && document.getElementById('awn-api-key').value === 'wrong');

// connect
type(document.getElementById('awn-api-key'), 'api-456');
card().querySelector('.source-connect').click();
await until(() => card() && card().querySelector('.station'), 6000);
check('connected: the station shows', /Kalispell PWS/.test(card().querySelector('.station-name').textContent)
  && /Kalispell · 00:0E:C6:20:0F:7B/.test(card().querySelector('.station-id .hint').textContent));
check('the chip says Live', /Live/.test(card().querySelector('.source-state').textContent) && card().querySelector('.source-state').classList.contains('ok'));
check('the node it records under is named', card().querySelector('.station-node-name').textContent === 'Weather station'
  && /5 of 6 readings recorded/.test(card().querySelector('.station-node').textContent), card().querySelector('.station-node').textContent);
const groups = Array.from(card().querySelectorAll('.source-group-title')).map(e => e.textContent);
check('readings are grouped in catalog order', JSON.stringify(groups) === JSON.stringify(['Outdoor', 'Indoor', 'Wind', 'Pressure', 'Battery']), groups);
const val = (k) => card().querySelector(`input[data-field="${k}"]`).closest('.source-field').querySelector('.source-val').textContent;
check('values carry their units', val('tempf') === '41.2°F' && val('baromrelin') === '1013.21 hPa' && val('humidity') === '55%' && val('battout') === '1',
  [val('tempf'), val('baromrelin'), val('humidity'), val('battout')]);
check('defaults are ticked, batteries aren’t', card().querySelector('input[data-field="tempf"]').checked && !card().querySelector('input[data-field="battout"]').checked);
check('no Defaults button while on the defaults', !card().querySelector('.source-defaults'));
check('the keys never show again', !/app-123|api-456/.test(document.getElementById('data-body').innerHTML));

// pick readings: one save per pause
const puts0 = req(API, 'PUT').length;
card().querySelector('input[data-field="humidity"]').click();
await wait(100);
card().querySelector('input[data-field="battout"]').click();
await until(() => req(API, 'PUT').length > puts0);
await wait(200);
check('two quick ticks save once', req(API, 'PUT').length === puts0 + 1, req(API, 'PUT').length - puts0);
check('the save names the picked readings', JSON.stringify(req(API, 'PUT').slice(-1)[0].body)
  === JSON.stringify({devices: {[__MAC__]: {fields: ['tempf', 'tempinf', 'windspeedmph', 'baromrelin', 'battout']}}}), req(API, 'PUT').slice(-1)[0].body);
await until(() => card().querySelector('.source-defaults'));
check('a custom pick offers Defaults', !!card().querySelector('.source-defaults'));

// a poll patches values in place
const station = card().querySelector('.station');
window.__values.tempf = 50.5;
await DataSources.refresh();
await wait(50);
check('a new reading updates the value', val('tempf') === '50.5°F', val('tempf'));
check('…without rebuilding the card', station.isConnected);

// history
const sel = card().querySelector('.source-days');
sel.value = '7';
sel.dispatchEvent(new Event('change'));
card().querySelector('.source-fetch').click();
await until(() => req(API + '/backfill', 'POST').length && card().querySelector('.source-history-status .meter'));
check('Fetch asks for the days picked', req(API + '/backfill', 'POST')[0].body.days === 7);
check('progress shows while it runs', /Fetching history: 0 of 7 days/.test(card().querySelector('.source-history-status').textContent)
  && card().querySelector('.source-fetch').disabled, card().querySelector('.source-history-status').textContent);
await until(() => card().querySelector('.source-history-status .callout'), 8000);
check('done: says how much it fetched', /Fetched 7 days of history: 4,032 samples/.test(card().querySelector('.source-history-status').textContent),
  card().querySelector('.source-history-status').textContent);
check('…with a toast', /History fetched: 4,032 samples/.test(document.body.textContent));
check('…and Fetch works again', !card().querySelector('.source-fetch').disabled);

// pause and resume
card().querySelector('.source-switch').click();
await until(() => req(API, 'PUT').some(r => r.body.enabled === false) && /Paused/.test(card().querySelector('.source-state').textContent));
check('the switch pauses recording', card().querySelector('.source-switch').getAttribute('aria-checked') === 'false' && !card().querySelector('.station'));
card().querySelector('.source-switch').click();
await until(() => req(API, 'PUT').some(r => r.body.enabled === true) && card().querySelector('.station'), 6000);
check('…and resumes it', card().querySelector('.source-switch').getAttribute('aria-checked') === 'true');

// Rename goes to the Nodes tab
Array.from(card().querySelectorAll('.station-node .btn')).find(b => /Rename/.test(b.textContent)).click();
await wait(50);
check('Rename opens the Nodes tab', document.querySelector('#data-tabs [data-tab="nodes"]').getAttribute('aria-selected') === 'true'
  && !document.querySelector('#data-body .source-card'));
const getsAfterLeave = window.__server.gets;
await wait(1700);
check('leaving the tab stops its polling', window.__server.gets === getsAfterLeave);
document.querySelector('#data-tabs [data-tab="sources"]').click();
await until(() => card() && card().querySelector('.station'));

// no sideways scrolling
const body = document.getElementById('data-body');
check('nothing overflows sideways', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);

// disconnect
card().querySelector('.source-forget').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('disconnecting asks first, starting on Cancel', document.activeElement === document.getElementById('confirm-cancel')
  && !req(API, 'PUT').some(r => r.body.forget));
document.getElementById('confirm-ok').click();
await until(() => req(API, 'PUT').some(r => r.body.forget) && card().querySelector('.source-keys'));
check('disconnected: back to the keys form', /Not connected/.test(card().querySelector('.source-state').textContent)
  && document.getElementById('awn-application-key').value === '');
Cockpit.closeModal('dataModal');
"""


def _render(tmp_path, test=TEST):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    stub = STUB.replace('__MAC__', json.dumps(MAC)).replace('__FIELDS__', json.dumps(FIELDS))
    html = html.replace('<head>', '<head>' + stub + HELPERS, 1)
    test = test.replace('__MAC__', json.dumps(MAC))
    html = html.replace('</body>', f'<script>window.addEventListener("load", () => setTimeout(async () => {{\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   f'finish(); }}, 1500));</script></body>', 1)
    page = tmp_path / 'charts.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 600])
def test_sources_tab(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 1600))
