"""
Analyses on the Charts page (static/analysis.js): the Analyze button, the
dialog, the line under a chart's header and the dashed forecast on the chart.

Real charts.html in headless Chromium. The battery answers are the real ones
(timeseries/battery.py on a made-up cell), worked out before the page loads and
served from a table, so the page is tested against what the server sends. A
second, made-up analysis of any series ("Trend") checks that nothing here
knows the battery by name, and a third ("Drift") has a forecast that starts
after the chart's last fetch and reaches one of the series' alerts. A stateful
stand-in for places (`window.__places`) checks a setting that must be right:
hidden while there's one, saved even as the default, suggested by the others,
asked again once it's gone.
"""
import json
import shutil
import time

import pytest

from tests.test_battery_life import DAY, ask, cell
from tests.test_gradients import _page
from tests.test_sortable import _assert_all, _run

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
needs_chromium = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')

STUB = r"""
<script>
(function () {
  const META = {
    closet_mv: {id: 'closet_mv', name: 'Camper Closet Battery Voltage', units: 'mV', category: 'Camper'},
    closet_temp: {id: 'closet_temp', name: 'Camper Closet Temperature', units: '°F', category: 'Camper'},
    shop_temp: {id: 'shop_temp', name: 'Shop Temperature', units: '°F', category: 'Shop'},
  };
  const READINGS = __READINGS__, ANSWERS = __ANSWERS__, TYPES = __TYPES__, WEATHER = __WEATHER__;
  localStorage.setItem('cockpit.theme', 'graphite');
  localStorage.setItem('cockpit.bg', 'none');
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('smoothingEnabled', 'false');
  localStorage.setItem('cockpit.charts.range', String(30 * 86400));
  localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'B', name: 'Closet', seriesIds: ['closet_temp', 'closet_mv'], nameManuallySet: true, analyses: __SAVED__},
    {id: 'T', name: 'Shop', seriesIds: ['shop_temp'], nameManuallySet: true}]));
  window.__asked = [];          // every item asked, in order
  window.__hold = null;         // a promise: answers wait for it
  window.__down = false;
  const reply = (body, status) => Promise.resolve({ok: !status, status: status || 200, statusText: 'x',
    json: () => Promise.resolve(JSON.parse(JSON.stringify(body))), text: () => Promise.resolve(JSON.stringify(body))});
  const answer = (item) => {
    if (item.type === 'weather' && WEATHER && window.__places) {
      // as the server: a place that must be right, its default taking after the others'
      const P = window.__places;
      const near = (item.others || []).map(o => o.params.place).filter(v => P.some(o => o.value === v)).pop();
      const fields = [{name: 'place', label: 'Weather at', kind: 'select', keep: true, default: near || P[0].value, options: P},
        ...WEATHER.fields.filter(f => f.name !== 'place')];
      const place = item.params.place || fields[0].default;
      const at = P.find(o => o.value === place);
      if (!at) return {error: 'The place this was for has been removed. Pick where the sensor is.', field: 'place', fields};
      return Object.assign({}, WEATHER, {series_id: item.series_id, fields, params: Object.assign({window: null}, item.params, {place}),
        headline: ['Lowest 40 °F at ' + at.label], summary: ['Low 40 °F · ' + at.label]});
    }
    if (item.type === 'weather' && WEATHER) return Object.assign({}, WEATHER, {series_id: item.series_id});
    if (item.type === 'trend') return {state: 'ok', tone: 'info', type: 'trend', label: 'Trend', icon: 'trend-up', headline: ['Steady at 50'],
      summary: ['steady'], stats: [], notes: [], chart: {}, params: {}, series_id: item.series_id, series_name: 'x', units: '°F',
      fields: [{name: 'over', label: 'Over', kind: 'select', default: 'day', options: [{value: 'day', label: 'A day'}, {value: 'week', label: 'A week'}]}]};
    if (item.type === 'drift') {
      // starts at a reading newer than the chart's fetch, crosses 45 in two days
      const t0 = Date.now() / 1000 + 120;
      const forecast = Array.from({length: 91}, (_, i) => [t0 + i * 4 * 3600, 51 - i * 0.15]);
      return {state: 'ok', tone: 'warn', type: 'drift', label: 'Drift', icon: 'trend-up', headline: ['Below 45 °F from ', {time: t0 + 40 * 3600}],
        summary: ['Below 45 °F ', {time: t0 + 40 * 3600}], stats: [], notes: [], params: {}, fields: [], series_id: item.series_id,
        series_name: 'Camper Closet Temperature', units: '°F',
        chart: {history: [[t0 - 86400, 51], [t0, 51]], forecast, levels: [{value: 45, label: 'Alert below'}],
                marks: [{t: t0 + 40 * 3600, label: 'Below 45 °F', value: 45, alert: true, tone: 'warn'}]}};
    }
    const key = JSON.stringify(item.params);
    return ANSWERS[key] || {error: 'no canned answer for ' + key};
  };
  window.fetch = async function (url, opts) {
    const path = String(url).replace(/^[a-z]+:\/\/[^/]*/, '').split('?')[0];
    if (path === '/api/timeseries/list') return reply(Object.values(META));
    if (path === '/api/timeseries/data/batch') {
      const q = JSON.parse(opts.body);
      const now = Date.now() / 1000;
      const flat = Array.from({length: 60}, (_, i) => ({timestamp: q.start + (now - q.start) * i / 59, value: 50 + i % 3}));
      return reply(q.timeseries_ids.map(id => Object.assign({}, META[id], {data: id === 'closet_mv' ? READINGS.filter(p => p.timestamp >= q.start) : flat})));
    }
    if (path === '/api/timeseries/analyses') return reply({analyses: TYPES});
    if (path === '/api/timeseries/analyze') {
      const items = JSON.parse(opts.body).items;
      window.__asked.push(...items);
      if (window.__hold) await window.__hold;
      if (window.__down) throw new TypeError('Failed to fetch');
      return reply({results: items.map(answer)});
    }
    if (path === '/api/timeseries/renames') return reply({renames: [], seq: 0});
    if (path === '/api/notify/rules') return reply({rules: []});
    if (path === '/api/ui_state') return reply({revision: 0, values: {}});
    return Promise.reject(new TypeError('offline harness: ' + path));
  };
})();
</script>
"""

TREND = {'type': 'trend', 'label': 'Trend', 'icon': 'trend-up', 'description': '', 'units': None, 'units_help': ''}
DRIFT = {'type': 'drift', 'label': 'Drift', 'icon': 'trend-up', 'description': '', 'units': ['°F'], 'units_help': ''}

JS = r"""
const $ = (id) => document.getElementById(id);
const chart = (id) => $('chart-' + id);
const button = (id) => chart(id).querySelector('.analyze-btn');
const shown = (el) => !!el && el.offsetParent !== null;
const saved = (i) => JSON.parse(localStorage.getItem('chartConfigs'))[i || 0].analyses;
const strip = () => Array.from(chart('B').querySelectorAll('.chart-analysis'));
const forecast = () => $('chart-plot-B').data.filter(t => t.line && t.line.dash === 'dash');
const row = (name) => document.querySelector(`#analysis-form [data-field="${name}"]`);
const says = () => $('analysis-headline').textContent;
const isOpen = () => $('analysis-modal').classList.contains('active') || shown($('analysis-modal').querySelector('.modal-content'));
const type = (input, text) => { input.focus(); input.value = text; input.dispatchEvent(new Event('input', {bubbles: true})); };
const pick = (name, v) => { const s = row(name).querySelector('select'); s.value = v; s.dispatchEvent(new Event('change', {bubbles: true})); };
const cards = () => Array.from(document.querySelectorAll('#analysis-list .analysis-card'));
const listed = () => shown($('analysis-list')) && !shown($('analysis-edit-view'));
const editing = () => shown($('analysis-edit-view')) && !shown($('analysis-list'));
const confirmIt = async () => { await wait(150); $('confirm-ok').click(); await wait(250); };
const bare = (list) => (list || []).map(a => { const c = Object.assign({}, a); delete c.id; return c; });
"""


@pytest.fixture
def answers(timeseries_pkg):
    """The server's answers for the settings the page tests pick, and the readings."""
    from timeseries import analysis as an
    from timeseries import battery as bat
    now = time.time()
    data = {'closet_mv': cell(bat.CURVES['liion'], 120, start=now - 48 * DAY, until=0.4)}
    out = {}
    for params in ({}, {'curve': 'liion-power'}, {'empty': 3400}, {'curve': 'liion-power', 'empty': 3400}):
        r = ask(an, data, params, sid='closet_mv', now=now)
        r['series_name'] = 'Camper Closet Battery Voltage'
        out[json.dumps(params, separators=(',', ':'))] = r
    with pytest.raises(an.AnalysisError) as e:
        ask(an, data, {'curve': 'liion-power', 'empty': 9000}, sid='closet_mv', now=now)
    out[json.dumps({'curve': 'liion-power', 'empty': 9000}, separators=(',', ':'))] = {'error': str(e.value), 'field': e.value.field}
    # the battery is the one kind these tests know (Predict from weather has its own)
    types = [an.REGISTRY['battery'].info()]
    return out, [{'timestamp': t, 'value': v} for t, v in data['closet_mv'][::4]], types


def page(tmp_path, answers, test, saved=(), types=(), weather=None):
    canned, readings, real = answers
    stub = (STUB.replace('__READINGS__', json.dumps(readings)).replace('__ANSWERS__', json.dumps(canned))
            .replace('__TYPES__', json.dumps([*real, *types])).replace('__SAVED__', json.dumps(list(saved)))
            .replace('__WEATHER__', json.dumps(weather)))
    return _page('charts.html', stub, JS + test, tmp_path, 'charts')


DIALOG = r"""
check('only a chart with a voltage has the button', shown(button('B')) && !shown(button('T')));
check('no Ahead buttons while no chart has a forecast', !shown($('ahead-group')));
check('nothing is asked before anyone does', __asked.length === 0 && !strip().length);
const plotTop = () => $('chart-plot-B').getBoundingClientRect().top - chart('B').getBoundingClientRect().top;

button('B').click();
await wait(400);
check('it opens on the voltage, named', isOpen() && $('analysis-title').textContent === 'Battery life' && $('analysis-subtitle').textContent === 'Closet');
check('it asked once, of that series', __asked.length === 1 && __asked[0].series_id === 'closet_mv' && __asked[0].type === 'battery', __asked);
check('the answer, in this viewer’s words', /^About 2½? months left, empty around \w+ \d+/.test(says()), says());
const stat = (label) => { const s = Array.from(document.querySelectorAll('.analysis-stat')).find(x => x.firstChild.textContent === label); return s && s.children[1].textContent; };
check('its numbers', /^\d\d%$/.test(stat('Charge left')) && /–/.test(stat('Empty between')) && /% a day$/.test(stat('Uses')) && /months$/.test(stat('Full charge lasts')),
  ['Charge left', 'Empty between', 'Uses', 'Full charge lasts'].map(stat));
check('one series and one kind of analysis: neither is asked about', !row('series') && !row('type'));
check('the settings the server described', !!row('curve') && !!row('window') && !!row('empty'));
check('an empty number shows its automatic value', row('empty').querySelector('input').placeholder === '3000', row('empty').querySelector('input').placeholder);
const help = row('empty').querySelector('.analysis-help'), info = row('empty').querySelector('.analysis-help-btn');
check('a setting’s help waits behind its ⓘ', !!help && !shown(help) && shown(info) && /voltage where it stops/.test(info.title));
info.click();
check('…and opens under it when asked', shown(help) && info.getAttribute('aria-expanded') === 'true');
info.click();
check('…and closes', !shown(help));
const plot = $('analysis-plot');
check('drawn: readings, fit, forecast and range', plot.data.length === 6 && plot.layout.shapes.length === 1, plot.data.length);
check('the key names what’s drawn', $('analysis-key').textContent === 'ReadingsFitForecastLikely range', $('analysis-key').textContent);
flush();       // the opening slide: its clock can stand still under virtual time
const modal = $('analysis-modal').querySelector('.modal-content').getBoundingClientRect();
check('the dialog fits the screen', modal.left >= 0 && modal.right <= innerWidth && modal.bottom <= innerHeight + 0.5, [modal.left, modal.right, modal.bottom, innerWidth, innerHeight]);
const body = document.querySelector('.analysis-body');
check('…without scrolling sideways', body.scrollWidth <= body.clientWidth, [body.scrollWidth, body.clientWidth]);

// the readout names the readings and the forecast, not the band's edges or the fit
const box = plot.querySelector('.main-svg').getBoundingClientRect();
const fl = plot._fullLayout;
const px = box.left + fl.xaxis._offset + fl.xaxis._length * 0.2, py = box.top + fl.yaxis._offset + fl.yaxis._length * 0.5;
(document.elementFromPoint(px, py) || plot).dispatchEvent(new PointerEvent('pointermove', {bubbles: true, cancelable: true, pointerId: 1, pointerType: 'mouse', isPrimary: true, clientX: px, clientY: py, buttons: 0}));
await wait(50);
const read = () => Array.from(plot.querySelectorAll('.chart-readout-row')).map(r => r.textContent);
check('the readout reads only the readings there', read().length === 1 && /mV/.test(plot.querySelector('.chart-readout').textContent), read());
const qx = box.left + fl.xaxis._offset + fl.xaxis._length * 0.7;
(document.elementFromPoint(qx, py) || plot).dispatchEvent(new PointerEvent('pointermove', {bubbles: true, cancelable: true, pointerId: 1, pointerType: 'mouse', isPrimary: true, clientX: qx, clientY: py, buttons: 0}));
await wait(50);
check('…and only the forecast ahead', read().length === 1, read());

// another battery
const before = says();
pick('curve', 'liion-power');
await wait(300);
check('another curve, another answer', __asked.length === 2 && __asked[1].params.curve === 'liion-power' && says() !== before, [__asked[1], says()]);
check('…and the choice stays', row('curve').querySelector('select').value === 'liion-power');

// typing: one question per pause, the field keeps its text and focus
const answered = says();
const input = row('empty').querySelector('input');
for (const t of ['9', '90', '900', '9000']) { type(input, t); await wait(40); }
await wait(600);
check('typing asks once it pauses', __asked.length === 3 && __asked[2].params.empty === 9000, __asked.slice(2));
check('a refused value says why, at its field', shown($('analysis-error')) && /below a full battery/.test($('analysis-error').textContent)
  && input.classList.contains('is-invalid') && input.isConnected && document.activeElement === input && input.value === '9000', $('analysis-error').textContent);
check('…keeps the last answer, and can’t be saved', says() === answered && $('analysis-save').disabled);
type(input, '3400');
await wait(600);
check('a good one clears it', !shown($('analysis-error')) && !input.classList.contains('is-invalid') && !$('analysis-save').disabled && says() !== answered);

// an outside click is not "never mind"
$('analysis-modal').dispatchEvent(new MouseEvent('click', {bubbles: true}));
$('analysis-modal').dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
await wait(100);
check('a click outside doesn’t close it', isOpen());
check('it offers to add it', $('analysis-save').textContent === 'Add to chart' && !shown($('analysis-remove')));
$('analysis-save').click();
await wait(300);
check('saved with the chart, settings that differ from the defaults only', !isOpen()
  && JSON.stringify(bare(saved())) === JSON.stringify([{type: 'battery', seriesId: 'closet_mv', params: {curve: 'liion-power', empty: 3400}}])
  && typeof saved()[0].id === 'string', saved());
check('its line is under the chart’s header, by the short name', strip().length === 1 && /^Battery Voltage\d+%, .+ left$/.test(strip()[0].textContent), strip().map(s => s.textContent));
check('…with the answer it already has', __asked.length === 4, __asked.length);
check('…and the Ahead buttons with it', shown($('ahead-group')));
check('the forecast is on the chart, in the series’ color', forecast().length === 1 && forecast()[0].line.color === $('chart-plot-B').data[1].line.color && !forecast()[0].showlegend);
const f = forecast()[0];
check('…from the last reading, no further ahead than the chart looks back', f.x[0] <= new Date() && f.x[f.x.length - 1] - Date.now() <= 30.1 * 864e5 && f.y[0] > f.y[f.y.length - 1],
  [f.x[0], f.x[f.x.length - 1], f.y[0], f.y[f.y.length - 1]]);

setQuickRange(3600);
await wait(400);
check('a short range draws a short forecast, and keeps the line under the header', forecast().length === 1 && strip().length === 1);
setQuickRange(30 * 86400);
await wait(400);
check('a long one does', forecast().length === 1);
check('ranges don’t ask again', __asked.length === 4, __asked.length);

// reopened from its line
strip()[0].click();
await wait(400);
check('its line opens it with its settings', isOpen() && row('curve').querySelector('select').value === 'liion-power' && row('empty').querySelector('input').value === '3400'
  && $('analysis-save').textContent === 'Save' && shown($('analysis-remove')));
$('analysis-forecast').click();
check('the forecast can stay off the chart', $('analysis-forecast').getAttribute('aria-checked') === 'false');
$('analysis-save').click();
await wait(300);
check('…saved, one entry still', saved().length === 1 && saved()[0].forecast === false && !forecast().length && strip().length === 1, saved());
strip()[0].click();
await wait(400);
check('…and remembered', $('analysis-forecast').getAttribute('aria-checked') === 'false');

// Cancel changes nothing
pick('window', '7');
await wait(100);
Array.from(document.querySelectorAll('.analysis-footer button')).find(b => b.textContent === 'Cancel').click();
await wait(100);
check('Cancel leaves it as it was', !isOpen() && !saved()[0].params.window);
strip()[0].click();
await wait(400);
$('analysis-remove').click();
await confirmIt();
check('Remove takes it off the chart', !isOpen() && !saved() && !strip().length && !chart('B').querySelector('.chart-analyses') && !forecast().length, saved());
"""


@needs_chromium
@pytest.mark.parametrize('width', [1280, 600])
def test_ask_adjust_add_and_remove(tmp_path, answers, width):
    _assert_all(_run(page(tmp_path, answers, DIALOG), width, 1000))


SAVED = r"""
const plotTop = () => $('chart-plot-B').getBoundingClientRect().top - chart('B').getBoundingClientRect().top;
const height = () => chart('B').getBoundingClientRect().height;
check('a saved analysis has its line before the answer', strip().length === 1 && /Working it out/.test(strip()[0].textContent), strip().map(s => s.textContent));
const [top, tall, node] = [plotTop(), height(), strip()[0]];
check('…of one text line', strip()[0].offsetHeight === 28, strip()[0].offsetHeight);
__release();
await wait(400);
check('the answer lands without moving the chart', plotTop() === top && height() === tall && strip()[0] === node && /\d+%, .+ left/.test(node.textContent), [top, plotTop(), node.textContent]);
check('…and its forecast is drawn', forecast().length === 1);

// a failed refresh keeps the last answer
__down = true;
const text = node.textContent;
await Analysis.refresh({force: true});
check('offline keeps the last answer', strip()[0].textContent === text && forecast().length === 1);
__down = false;

// a merge: both the series and a recording it uses follow
Cockpit.applySeriesRenameMap({closet_mv: 'attic_mv', old_run: 'new_run'});
check('a rename moves the analysis and the recording it uses', saved()[0].seriesId === 'attic_mv' && saved()[0].params.curve === 'new_run', saved());

// taken off with its series
removeSeriesFromChart('closet_mv', 'B');
await wait(400);
check('it goes with its series', !(saved() || []).length && !strip().length && !shown(button('B')), saved());
"""


@needs_chromium
def test_a_saved_analysis_loads_quietly_and_follows_its_series(tmp_path, answers):
    canned, *rest = answers
    canned['{"curve":"old_run"}'] = canned['{}']
    hold = '<script>window.addEventListener("DOMContentLoaded", () => {}); window.__hold = new Promise(r => { window.__release = r; });</script>'
    html = page(tmp_path, (canned, *rest), SAVED, saved=[{'type': 'battery', 'seriesId': 'closet_mv', 'params': {'curve': 'old_run'}}])
    html.write_text(html.read_text().replace('window.__hold = null;', '').replace('<head>', '<head>' + hold, 1))
    _assert_all(_run(html, 1280, 1000))


AHEAD = r"""
const group = $('ahead-group');
const btn = (v) => group.querySelector(`[data-ahead="${v}"]`);
const pressed = () => Array.from(group.querySelectorAll('[aria-pressed="true"]')).map(b => b.textContent);
const reach = () => { const f = forecast(); return f.length ? (f[0].x[f[0].x.length - 1] - Date.now()) / 864e5 : null; };
let batches = 0;
const fetch0 = window.fetch;
window.fetch = (u, o) => { if (String(u).includes('/data/batch')) batches++; return fetch0(u, o); };
await wait(500);
check('Ahead once one has', shown(group) && JSON.stringify(pressed()) === '["Auto"]', pressed());
check('Auto: a third of what the range looks back (30 days), a quarter of the chart', Math.abs(reach() - 10) < 0.1, reach());
const small = btn('259200').getBoundingClientRect(), big = document.querySelector('#quick-ranges button').getBoundingClientRect();
check('smaller than Range', small.height < big.height && parseFloat(getComputedStyle(btn('259200')).fontSize) < parseFloat(getComputedStyle(document.querySelector('#quick-ranges button')).fontSize), [small.height, big.height]);
const bar = document.querySelector('.chart-toolbar').getBoundingClientRect(), g = group.getBoundingClientRect();
check('inside the toolbar', g.left >= bar.left && g.right <= bar.right + 0.5, [g.left, g.right, bar.left, bar.right]);

btn('259200').click();
await wait(300);
check('3d: the forecast reaches three days', Math.abs(reach() - 3) < 0.1 && JSON.stringify(pressed()) === '["3d"]', [reach(), pressed()]);
check('…kept', localStorage.getItem('cockpit.charts.ahead') === '259200');
check('…and nothing fetched again', batches === 0, batches);
setQuickRange(3600);
await wait(400);
check('a chosen Ahead draws on a short range too', Math.abs(reach() - 3) < 0.1, reach());
btn('auto').click();
await wait(300);
check('Auto again: forgotten, and even an hour’s chart gets its third (never none)', localStorage.getItem('cockpit.charts.ahead') === null
  && Math.abs(reach() * 24 - 1 / 3) < 0.1 && shown(group), reach() * 24);
setQuickRange(86400);
await wait(400);
check('…a day’s, eight hours', Math.abs(reach() * 24 - 8) < 0.1, reach() * 24);
setQuickRange(30 * 86400);
await wait(400);

// its forecast switched off: nothing for Ahead to reach
strip()[0].click();
await wait(400);
$('analysis-forecast').click();
$('analysis-save').click();
await wait(300);
check('gone when no chart draws a forecast', !shown(group) && !forecast().length);
"""


@needs_chromium
@pytest.mark.parametrize('width', [1280, 600])
def test_ahead_buttons(tmp_path, answers, width):
    _assert_all(_run(page(tmp_path, answers, AHEAD, saved=[{'type': 'battery', 'seriesId': 'closet_mv', 'params': {}}]), width, 1000))


AHEAD_SAVED = r"""
await wait(500);
const btn = (v) => $('ahead-group').querySelector(`[data-ahead="${v}"]`);
const f = forecast()[0];
check('a saved Ahead is used from the start', btn('604800').getAttribute('aria-pressed') === 'true'
  && Math.abs((f.x[f.x.length - 1] - Date.now()) / 864e5 - 7) < 0.1);
"""


@needs_chromium
def test_ahead_is_remembered(tmp_path, answers):
    html = page(tmp_path, answers, AHEAD_SAVED, saved=[{'type': 'battery', 'seriesId': 'closet_mv', 'params': {}}])
    html.write_text(html.read_text().replace("localStorage.setItem('cockpit.charts.range'",
                                             "localStorage.setItem('cockpit.charts.ahead', '604800');\n  localStorage.setItem('cockpit.charts.range'", 1))
    _assert_all(_run(html, 1280, 1000))


GENERIC = r"""
check('an analysis of any series puts the button on every chart', shown(button('B')) && shown(button('T')));
button('T').click();
await wait(300);
check('a new kind needs nothing here: its name, answer and form', $('analysis-title').textContent === 'Trend' && says() === 'Steady at 50'
  && row('over').querySelector('select').value === 'day' && !row('type') && !document.querySelector('.analysis-stat'), [says()]);
check('no forecast, no switch for one', !shown($('analysis-forecast')));
$('analysis-save').click();
await wait(200);
check('…its line, by its own name on a chart of one series', chart('T').querySelector('.chart-analysis').textContent === 'Trendsteady', chart('T').querySelector('.chart-analysis').textContent);

button('B').click();
await wait(300);
check('with more to choose from, it asks which series', row('series').querySelector('select').value === 'closet_temp' && !row('type'));
pick('series', 'closet_mv');
await wait(300);
check('…keeping the analysis picked while it suits', $('analysis-title').textContent === 'Trend' && row('type').querySelector('select').value === 'trend');
pick('type', 'battery');
await wait(300);
check('…and which analysis, where two suit', row('type').querySelectorAll('option').length === 2 && $('analysis-title').textContent === 'Battery life' && /left, empty around/.test(says()),
  [$('analysis-title').textContent, says()]);
pick('type', 'trend');
await wait(300);
check('…switching form and answer', $('analysis-title').textContent === 'Trend' && says() === 'Steady at 50' && !!row('over') && !row('empty') && !$('analysis-plot').querySelector('.main-svg'));

// answers in the wrong order: the last question wins
let release;
__hold = new Promise(r => { release = r; });
pick('type', 'battery');
await wait(50);
__hold = null;
pick('type', 'trend');
await wait(300);
release();
await wait(300);
check('a late answer to an old question is dropped', $('analysis-title').textContent === 'Trend' && says() === 'Steady at 50');
"""


@needs_chromium
def test_any_kind_of_analysis_on_any_series(tmp_path, answers):
    _assert_all(_run(page(tmp_path, answers, GENERIC, types=[TREND]), 1280, 1000))


# ------------------------------------------------------------------ Predict from weather
def _shift(value, by, key=None):
    """An answer worked out at the tests' fixed NOW, moved to the real now."""
    if isinstance(value, dict):
        return {k: (v + by if k in ('time', 'date', 't', 'at') and isinstance(v, (int, float)) else _shift(v, by, k))
                for k, v in value.items()}
    if isinstance(value, list):
        if key in ('history', 'fit', 'left_out', 'forecast', 'band'):
            return [[p[0] + by, *p[1:]] for p in value]
        return [_shift(v, by, key) for v in value]
    return value


@pytest.fixture
def weather(timeseries_pkg):
    from tests.test_weather_forecast import HOUR as H, NOW as WNOW, World, ask as wask
    from timeseries import analysis as an
    from timeseries import forecast as fmod
    from tests.test_weather_forecast import FREEZE
    w = World(snap=lambda k: 0 if k < 24 else 35 * min(1.0, (k - 24) / 24))
    w.space('closet', 0.6, 12.0, 30.0)
    try:
        r = wask(an, fmod, w, 'closet', alerts=FREEZE)
    finally:
        fmod.set_places(None)
    # a door left open for hours, two or three days ago (as the fit would leave it out)
    r['chart']['left_out'] = [[t, v + 6] for t, v in r['chart']['history'][-60:-48]]
    r = _shift(r, round((time.time() - WNOW) / H) * H)
    r['series_name'] = 'Shop Temperature'
    return r, an.REGISTRY['weather'].info()


WEATHER = r"""
check('a temperature chart has the button now', shown(button('T')));
button('T').click();
await wait(400);
check('its answer, with the crossing by weekday and hour', /^Below 32 °F from \w{3},? \d{1,2}\s?[AP]M$/.test(says()), [says()]);
const how = $('analysis-help');
check('how it works is a click away, in a tab of its own', shown(how) && how.getAttribute('href') === '/help/predictions' && how.target === '_blank'
  && how.getBoundingClientRect().right <= document.querySelector('#analysis-modal .modal-close').getBoundingClientRect().left);
const stats = Array.from(document.querySelectorAll('.analysis-stat')).map(s => s.textContent);
check('the stats, the lowest by weekday and hour too', stats.length === 4 && /Lowest, next 7 days.*°F\w{3},? \d{1,2}\s?[AP]M/.test(stats[1]), stats);
check('its form: how much to learn from, nothing else (no path, no threshold of its own: that’s the alert’s)',
  !row('via') && !!row('window') && !row('below'));
const days = row('window').querySelector('input');
check('…a number of days, showing what automatic came to while it’s blank', !!days && days.value === '' && days.placeholder === WX.placeholders.window
  && /Learn from the last/.test(row('window').textContent) && /days/.test(row('window').textContent), days && days.placeholder);
const gd = $('analysis-plot');
const mark = gd.data.find(t => t.mode === 'markers');
check('the mark is where it crosses, at 32', mark && mark.y[0] === 32 && Math.abs(mark.x[0] - new Date(WX.chart.marks[0].t * 1000)) < 1000 && WX.chart.marks[0].label === "Below 32 °F", mark && mark.y);
const left = gd.data.find(t => t.name === 'Left out');
check('what the fit left out is a dotted line, in the key too', !!left && left.mode === 'lines' && left.line.dash === 'dot'
  && left.y[0] === WX.chart.left_out[0][1] && /Left out/.test($('analysis-key').textContent), left && left.line);
const line = gd.layout.annotations.find(a => /^Alert below 32/.test(a.text));
check('the alert’s line is labelled', !!line && gd.layout.shapes.some(s => s.y0 === 32), gd.layout.annotations.map(a => a.text));
check('…and the mark is in the alert’s colors', mark.marker.color === getComputedStyle(document.documentElement).getPropertyValue('--' + WX.chart.marks[0].tone).trim(), mark.marker.color);
const label = gd.layout.annotations.find(a => a.xshift === 7);
check('the mark says when, by weekday and hour', !!label && /^\w{3},? \d{1,2}\s?[AP]M$/.test(label.text), label && label.text);
check('the range is drawn, and the forecast', gd.data.some(t => t.fill === 'tonexty') && gd.data.some(t => t.line && t.line.dash === 'dash'));
$('analysis-save').click();
await wait(400);
const dot = $('chart-plot-T').data.find(t => t.mode === 'markers+text');
check('on the chart: a dot where the forecast reaches the alert, with when', !!dot && dot.y[0] === 32 && /^\w{3},? \d{1,2}\s?[AP]M$/.test(dot.text[0])
  && dot.meta.readout === false, dot && [dot.y, dot.text]);
"""


@needs_chromium
def test_predict_from_weather(tmp_path, answers, weather):
    r, info = weather
    test = f'const WX = {json.dumps(r)};\n' + WEATHER
    _assert_all(_run(page(tmp_path, answers, test, types=[info], weather=r), 1280, 1000))


PLACES = r"""
// saved before there were places to pick from
check('one place: written into the analysis, so another place later can’t move it', saved()[0].params.place === 'first', saved());
strip()[0].click();
await wait(400);
check('…and not a question', isOpen() && !row('place') && !!row('window'));
$('analysis-cancel').click();
await wait(100);

__places.push({value: 'cabin', label: 'Cabin'});
await Analysis.refresh({force: true});
await wait(100);
strip()[0].click();
await wait(400);
const at = () => row('place') && row('place').querySelector('select');
check('two places: which one is a setting, as saved', shown(at()) && at().value === 'first' && /Weather at/.test(row('place').textContent)
  && Array.from(at().options).map(o => o.text).join() === 'Home,Cabin');
check('…and one that’s saved asks no advice', !__asked[__asked.length - 1].others, __asked[__asked.length - 1]);
pick('place', 'cabin');
await wait(300);
check('picking the other asks again', says() === 'Lowest 40 °F at Cabin', says());
$('analysis-save').click();
await wait(300);
check('saved', saved()[0].params.place === 'cabin' && /Cabin/.test(strip()[0].textContent), saved());

// a new one, on another chart: starts where its neighbours are
button('T').click();
await wait(400);
const last = __asked[__asked.length - 1];
check('a new one sends the others’ places', last.series_id === 'shop_temp' && last.params.place === undefined
  && JSON.stringify(last.others) === JSON.stringify([{series_id: 'closet_temp', params: {place: 'cabin'}}]), last);
check('…and starts at the place that suggests', at().value === 'cabin');
$('analysis-save').click();
await wait(300);
check('saved with it, though nobody picked it', saved(1)[0].params.place === 'cabin', saved(1));
check('how many use a place', Analysis.using('place', 'cabin') === 2 && Analysis.using('place', 'first') === 0);

// one chart, one series, two places: told apart by the place
button('B').click();
await wait(300);
$('analysis-add').click();
await wait(400);
pick('series', 'closet_temp');
await wait(400);
pick('place', 'first');
await wait(300);
$('analysis-save').click();
await wait(300);
check('two of one series are told apart by the place', cards().length === 2 && /· Cabin$/.test(cards()[0].querySelector('.analysis-card-name').textContent)
  && /· Home$/.test(cards()[1].querySelector('.analysis-card-name').textContent) && /^Weather at: Home/.test(cards()[1].querySelector('.analysis-card-sub').textContent),
  cards().map(c => c.textContent));
cards()[1].querySelector('[data-act="remove"]').click();
await confirmIt();
$('analysis-done').click();
await wait(100);

// the place goes: never swapped for the one that's left
__places.pop();
await Analysis.refresh({force: true});
await wait(100);
check('a removed place: its predictions say so, and stay as they were', /has been removed/.test(strip()[0].textContent) && saved()[0].params.place === 'cabin'
  && !$('chart-plot-B').data.some(t => t.line && t.line.dash === 'dash'), strip()[0].textContent);
strip()[0].click();
await wait(400);
check('…to pick again, the only one left too', shown(at()) && at().value === '' && at().selectedOptions[0].text === 'Choose…' && at().classList.contains('is-invalid')
  && $('analysis-save').disabled && /Pick where the sensor is/.test($('analysis-error').textContent), at() && at().value);
pick('place', 'first');
await wait(300);
check('picked: an answer again', says() === 'Lowest 40 °F at Home' && !shown($('analysis-error')) && !$('analysis-save').disabled, says());
$('analysis-save').click();
await wait(300);
check('…and saved', saved()[0].params.place === 'first' && saved(1)[0].params.place === 'cabin', [saved(), saved(1)]);
"""


@needs_chromium
@pytest.mark.parametrize('width', [1280, 600])
def test_which_place_a_prediction_is_for(tmp_path, answers, weather, width):
    r, info = weather
    saved = [{'id': 'w', 'type': 'weather', 'seriesId': 'closet_temp', 'params': {}}]
    p = page(tmp_path, answers, PLACES, saved=saved, types=[info], weather=r)
    p.write_text(p.read_text().replace('window.__asked = [];', "window.__places = [{value: 'first', label: 'Home'}]; window.__asked = [];", 1))
    _assert_all(_run(p, width, 1000))


LIST = r"""
// the chart already has one (saved before analyses had ids)
button('B').click();
await wait(400);
check('the button opens the chart’s analyses', isOpen() && listed() && $('analysis-title').textContent === 'Analyses' && cards().length === 1
  && shown($('analysis-add')) && shown($('analysis-done')) && !shown($('analysis-save')) && !shown($('analysis-cancel')));
const c0 = cards()[0];
check('a card: series, kind, the answer, its settings', /Camper Closet Battery Voltage/.test(c0.querySelector('.analysis-card-name').textContent)
  && c0.querySelector('.chip').textContent === 'Battery life' && /left, empty around/.test(c0.querySelector('.analysis-card-says').textContent)
  && /^Battery: Automatic/.test(c0.querySelector('.analysis-card-sub').textContent), c0.textContent);
check('…and an id of its own now', saved()[0].id === 'battery:closet_mv' || !saved()[0].id);

// its line, right there
c0.querySelector('.switch').click();
await wait(200);
check('the forecast line goes off from the list', saved()[0].forecast === false && !forecast().length && listed()
  && cards()[0].querySelector('.switch').getAttribute('aria-checked') === 'false');
cards()[0].querySelector('.switch').click();
await wait(200);
check('…and on', saved()[0].forecast === undefined && forecast().length === 1);

// Add: a second analysis, of the other series
$('analysis-add').click();
await wait(400);
check('Add: a new one, for a series that has none yet', editing() && $('analysis-title').textContent === 'Trend'
  && row('series').querySelector('select').value === 'closet_temp' && $('analysis-save').textContent === 'Add to chart' && shown($('analysis-back')));
$('analysis-save').click();
await wait(400);
check('…back to the list with it', listed() && cards().length === 2 && strip().length === 2 && saved().length === 2);

// and a third: the battery again, another curve (any number, of one series too)
$('analysis-add').click();
await wait(400);
pick('series', 'closet_mv');
await wait(300);
pick('type', 'battery');
await wait(400);
pick('curve', 'liion-power');
await wait(400);
$('analysis-save').click();
await wait(400);
const ids = saved().map(a => a.id);
check('two of one series, three in all', cards().length === 3 && saved().filter(a => a.seriesId === 'closet_mv').length === 2
  && new Set(ids).size === 3, saved());
const names = strip().map(b => b.querySelector('.chart-analysis-name').textContent);
check('their lines tell them apart by the setting that differs', names[0] !== names[2] && /^Battery Voltage · /.test(names[0]) && /^Battery Voltage · /.test(names[2])
  && names[1] === 'Temperature', names);
check('two forecasts drawn', forecast().length === 2);

// change one: never turns into another
cards()[2].querySelector('.analysis-card-main').click();
await wait(400);
check('a card opens its own settings', editing() && row('curve').querySelector('select').value === 'liion-power' && $('analysis-save').textContent === 'Save');
pick('series', 'closet_temp');
await wait(400);
check('another series is this one’s series (not another analysis’ settings)', $('analysis-title').textContent === 'Trend' && $('analysis-save').textContent === 'Save'
  && shown($('analysis-remove')));
pick('over', 'week');
await wait(400);
$('analysis-save').click();
await wait(400);
const after = saved();
check('saved in its place, the others as they were', listed() && after.length === 3 && after[2].id === ids[2] && after[2].type === 'trend'
  && after[2].seriesId === 'closet_temp' && after[2].params.over === 'week' && after[0].id === ids[0] && after[0].type === 'battery'
  && JSON.stringify(after[0].params) === '{}', after);
const names2 = strip().map(b => b.querySelector('.chart-analysis-name').textContent);
check('…its line too', names2[1] === 'Temperature · A day' && names2[2] === 'Temperature · A week' && names2[0] === 'Battery Voltage', names2);

// Cancel and All analyses go back to the list; nothing changes
cards()[0].querySelector('[data-act="edit"].btn').click();
await wait(400);
pick('curve', 'liion-power');
await wait(300);
$('analysis-cancel').click();
await wait(200);
check('Cancel goes back to the list, unchanged', listed() && JSON.stringify(saved()) === JSON.stringify(after));
cards()[1].querySelector('.analysis-card-main').click();
await wait(300);
$('analysis-back').click();
await wait(200);
check('All analyses goes back too', listed());

// remove one from the list (asks first)
cards()[1].querySelector('[data-act="remove"]').click();
await wait(150);
check('Remove asks', $('confirmModal').classList.contains('active') || shown($('confirmModal').querySelector('.modal-content')));
$('confirm-ok').click();
await wait(300);
check('…and it’s gone', listed() && cards().length === 2 && saved().length === 2 && strip().length === 2 && !saved().some(a => a.id === after[1].id));
$('analysis-done').click();
await wait(200);
check('Done closes', !isOpen());

// a line under the header opens that one alone; All analyses is there
strip()[1].click();
await wait(400);
check('its line opens its settings', editing() && $('analysis-title').textContent === 'Trend' && shown($('analysis-back')));
$('analysis-cancel').click();
await wait(200);
check('…and Cancel goes back to the chart', !isOpen());
"""


@needs_chromium
@pytest.mark.parametrize('width', [1280, 600])
def test_a_chart_has_any_number_of_analyses(tmp_path, answers, width):
    _assert_all(_run(page(tmp_path, answers, LIST, saved=[{'type': 'battery', 'seriesId': 'closet_mv', 'params': {}}], types=[TREND]), width, 1000))


EARLY_SAVE = r"""
await wait(500);
const before = strip()[0].textContent;
strip()[0].click();
await wait(400);
let release;
__hold = new Promise(r => { release = r; });
pick('curve', 'liion-power');
await wait(50);
$('analysis-save').click();                  // before its answer is in
await wait(100);
check('saved at once, with the new setting', !isOpen() && saved()[0].params.curve === 'liion-power');
check('its line doesn’t show the answer to the old settings', /Working it out/.test(strip()[0].textContent), strip()[0].textContent);
__hold = null;
release();
await wait(500);
check('…but the new one, once in', strip()[0].textContent !== before && /left/.test(strip()[0].textContent), [before, strip()[0].textContent]);
"""


@needs_chromium
def test_saving_before_the_answer_lands(tmp_path, answers):
    _assert_all(_run(page(tmp_path, answers, EARLY_SAVE, saved=[{'type': 'battery', 'seriesId': 'closet_mv', 'params': {}}]), 1280, 1000))


LATE_START = r"""
await wait(600);
const lines = forecast();
check('a forecast that starts after the chart’s last fetch is still drawn', lines.length === 1 && lines[0].x[0] > new Date(Date.now() + 60e3), lines.length);
const dot = $('chart-plot-B').data.find(t => t.mode === 'markers+text');
check('a dot where it reaches the alert, in its tone, with when', !!dot && dot.y[0] === 45 && /^\w{3},? \d{1,2}\s?[AP]M$/.test(dot.text[0])
  && dot.marker.color === getComputedStyle(document.documentElement).getPropertyValue('--warn').trim(), dot && [dot.y, dot.text, dot.marker.color]);
check('…not read out as a series', dot.meta.readout === false);
// the Ahead reach doesn't cover it: no dot
$('ahead-group').querySelector('[data-ahead="86400"]').click();
await wait(300);
check('a crossing past what’s drawn gets no dot', forecast().length === 1 && !$('chart-plot-B').data.some(t => t.mode === 'markers+text'));
"""


@needs_chromium
def test_a_forecast_from_a_newer_reading_and_its_alert(tmp_path, answers):
    _assert_all(_run(page(tmp_path, answers, LATE_START, saved=[{'type': 'drift', 'seriesId': 'closet_temp', 'params': {}}], types=[DRIFT]), 1280, 1000))
