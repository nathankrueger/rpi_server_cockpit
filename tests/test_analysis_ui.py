"""
Analyses on the Charts page (static/analysis.js): the Analyze button, the
dialog, the line under a chart's header and the dashed forecast on the chart.

Real charts.html in headless Chromium. The battery answers are the real ones
(timeseries/battery.py on a made-up cell), worked out before the page loads and
served from a table, so the page is tested against what the server sends. A
second, made-up analysis of any series ("Trend") checks that nothing here
knows the battery by name.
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
  const READINGS = __READINGS__, ANSWERS = __ANSWERS__, TYPES = __TYPES__;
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
    if (item.type === 'trend') return {state: 'ok', tone: 'info', type: 'trend', label: 'Trend', icon: 'trend-up', headline: ['Steady at 50'],
      summary: ['steady'], stats: [], notes: [], chart: {}, params: {}, series_id: item.series_id, series_name: 'x', units: '°F',
      fields: [{name: 'over', label: 'Over', kind: 'select', default: 'day', options: [{value: 'day', label: 'A day'}, {value: 'week', label: 'A week'}]}]};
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
    types = [cls.info() for cls in an.REGISTRY.values()]
    return out, [{'timestamp': t, 'value': v} for t, v in data['closet_mv'][::4]], types


def page(tmp_path, answers, test, saved=(), types=()):
    canned, readings, real = answers
    stub = (STUB.replace('__READINGS__', json.dumps(readings)).replace('__ANSWERS__', json.dumps(canned))
            .replace('__TYPES__', json.dumps([*real, *types])).replace('__SAVED__', json.dumps(list(saved))))
    return _page('charts.html', stub, JS + test, tmp_path, 'charts')


DIALOG = r"""
check('only a chart with a voltage has the button', shown(button('B')) && !shown(button('T')));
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
  && JSON.stringify(saved()) === JSON.stringify([{type: 'battery', seriesId: 'closet_mv', params: {curve: 'liion-power', empty: 3400}}]), saved());
check('its line is under the chart’s header, by the short name', strip().length === 1 && /^Battery Voltage\d+%, .+ left$/.test(strip()[0].textContent), strip().map(s => s.textContent));
check('…with the answer it already has', __asked.length === 4, __asked.length);
check('the forecast is on the chart, in the series’ color', forecast().length === 1 && forecast()[0].line.color === $('chart-plot-B').data[1].line.color && !forecast()[0].showlegend);
const f = forecast()[0];
check('…from the last reading, no further ahead than the chart looks back', f.x[0] <= new Date() && f.x[f.x.length - 1] - Date.now() <= 30.1 * 864e5 && f.y[0] > f.y[f.y.length - 1],
  [f.x[0], f.x[f.x.length - 1], f.y[0], f.y[f.y.length - 1]]);

// an hour of a months-long forecast is a flat line: not drawn
setQuickRange(3600);
await wait(400);
check('a short range draws no forecast, but keeps the line under the header', !forecast().length && strip().length === 1);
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
await wait(200);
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
