"""
The Alerts dialog (static/alerts.js) and its Charts integration, on the real
charts.html in headless Chromium against a stubbed /api/notify/* that records
every request:

- bells: red with a count on a chart whose rule is firing, plain on one with
  none; the header button's badge
- threshold lines: a dotted Plotly shape at the threshold, red while firing; a
  threshold far outside the data draws nothing (it would squash the chart)
- a chart's bell opens a new rule prefilled with its series and latest value;
  the plain-language sentence and the 7-day backtest follow every edit; Save
  sends exactly the rule built in the form, and the new line appears
- an existing rule round-trips through the editor unchanged
- channels: schema-driven ntfy form, random topic, draft test, save (link base
  filled from this page), saved-channel test showing the server's error
- system: reboot switch, services (status, watch switches, the dashboard's own
  switch, hold; saved in place without scrolling the dialog), pause; history;
  the #alerts hash
"""
import json
import pathlib
import shutil

import jinja2
import pytest

from notify.channels import channel_types
from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

SERIES = [
    {'id': 'garage_temperature', 'name': 'Garage Temperature', 'units': '°F', 'category': 'Sensors'},
    {'id': 'pi_cpu', 'name': 'CPU Usage', 'units': '%', 'category': 'System'},
]

FREEZE = {'id': 'garage-freeze', 'name': 'Garage freezing', 'enabled': True, 'series': ['garage_temperature'],
          'condition': {'op': 'below', 'value': 34}, 'smooth': {'reduce': 'avg', 'window': '5m'},
          'hold': '10m', 'repeat': '1h', 'notify_resolved': True, 'hysteresis': 1, 'clear_hold': '5m',
          'priority': 'high', 'channels': []}
HOT = {'id': 'garage-hot', 'name': 'Garage hot', 'enabled': True, 'series': ['garage_temperature'],
       'condition': {'op': 'above', 'value': 120}, 'smooth': {'reduce': 'latest'},
       'hold': '0', 'repeat': '0', 'notify_resolved': False, 'hysteresis': 0, 'clear_hold': '0',
       'priority': 'default', 'channels': []}

STUB = """
<script>
(function () {
  const SERIES = __SERIES__, TYPES = __TYPES__, FREEZE = __FREEZE__, HOT = __HOT__;
  function ok(body) {
    return Promise.resolve({ok: true, status: 200, statusText: 'OK',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  }
  const now = () => Date.now() / 1000;
  const S = window.__S = {
    rules: [
      Object.assign({}, FREEZE, {error: null, state: 'firing',
        status: {garage_temperature: {state: 'firing', value: 33.1, fired_at: now() - 600}}}),
      Object.assign({}, HOT, {error: null, state: 'ok', status: {garage_temperature: {state: 'ok', value: 36}}}),
    ],
    channels: [], muted_until: null,
    system: {reboot_alert: true, notify_dashboard_reboot: false, crash_priority: 'high', reboot_priority: 'default'},
    settings: {link_base: '', max_per_hour: 30, eval_interval: '30s'},
    services: {
      settings: {watch: ['gateway'], dashboard: true, hold: '30s', repeat: '0', notify_recovered: true, priority: 'high', crash_priority: 'default'},
      services: [
        {id: '_dashboard', name: 'This dashboard', unit: 'pi-dashboard.service', self: true, watched: true, running: true,
          last_event: {kind: 'restarted', at: now() - 86400, text: 'Restarted unexpectedly'}},
        {id: 'gateway', name: 'Gateway', unit: 'gateway', self: false, watched: true, running: false, state: 'failed',
          substate: 'failed', since: null, restarts: 0, episode: 'down', down_since: now() - 900, reason: 'exited with status 1',
          last_event: {kind: 'down', at: now() - 870, text: 'Went down: exited with status 1'}},
        {id: 'smbd', name: 'SAMBA', unit: 'smbd', self: false, watched: false, running: true, state: 'active', substate: 'running',
          since: now() - 3 * 86400, restarts: 2, episode: null, down_since: null, reason: null, last_event: null}]},
    history: [{id: 'h1', at: now() - 3600, title: 'Garage freezing', message: 'Garage Temperature below 34 °F\\ntesthost',
      priority: 'high', severity: 'critical', source: 'alert', status: 'partial',
      results: {phone: {status: 'delivered'}, mail: {status: 'failed', error: 'ntfy: unauthorized (HTTP 401)'}}},
      {id: 'h2', at: now() - 3500, title: 'Resolved: Garage freezing', message: 'Back to normal\\ntesthost', priority: 'low',
        severity: 'ok', source: 'alert', status: 'delivered', results: {phone: {status: 'delivered'}}},
      {id: 'h3', at: now() - 3400, title: 'Gateway silent', message: 'no data\\ntesthost', priority: 'default',
        severity: 'warning', source: 'alert', status: 'delivered', results: {phone: {status: 'delivered'}}},
      {id: 'h4', at: now() - 3300, title: 'testhost rebooted', message: 'Clean shutdown\\ntesthost', priority: 'low',
        severity: 'info', source: 'system', status: 'delivered', results: {phone: {status: 'delivered'}}},
      {id: 'h5', at: now() - 3200, title: 'Test from testhost', message: 'If you can read this', priority: 'default',
        severity: 'info', source: 'test', status: 'delivered', results: {phone: {status: 'delivered'}}}],
  };
  window.__req = [];
  window.fetch = function (url, opts) {
    url = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '');
    const path = url.split('?')[0];
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    window.__req.push({method, path, url, body});
    if (path === '/api/timeseries/list') return ok(SERIES);
    if (path === '/api/timeseries/renames') return ok({renames: []});
    if (path === '/api/timeseries/data/batch') {
      return ok(body.timeseries_ids.map(id => {
        const meta = SERIES.find(s => s.id === id);
        const data = [];
        for (let i = 0; i < 60; i++) {
          const t = body.start + (body.end - body.start) * i / 59;
          data.push({timestamp: t, value: id === 'pi_cpu' ? (i === 59 ? 25.5 : 20 + (i % 10)) : 35 + 5 * Math.sin(i / 6)});
        }
        return Object.assign({}, meta, {data});
      }));
    }
    if (path === '/api/notify/rules' && method === 'GET') return ok({rules: S.rules, channels: S.channels.length, muted_until: S.muted_until, evaluated_at: now()});
    if (path === '/api/notify/overview') return ok({rules: S.rules, channels: S.channels, channel_types: TYPES, system: S.system,
      services: S.services, settings: S.settings, errors: [], muted_until: S.muted_until, sending_enabled: true, history: S.history,
      host: {booted_at: now() - 5 * 86400, last_reboot: {how: 'crash', booted_at: now() - 5 * 86400}}, evaluated_at: now()});
    if (path === '/api/notify/rules/preview') {
      const r = body.rule, stale = r.condition.op === 'stale';
      const end = now(), start = end - 7 * 86400;
      const current = {};
      r.series.forEach(id => { current[id] = {value: stale ? 40 : 25.5, breached: false}; });
      return ok({valid: true, rule: r, current, days: 7, backtest: {start, end, step: 60,
        counts: {firing: 3, reminder: 0, resolved: 3}, firing_seconds: 5400,
        series: Object.fromEntries(r.series.map(id => [id, {samples: 10080, firing_seconds: 5400,
          intervals: [[start + 86400, start + 88200], [start + 3 * 86400, start + 3 * 86400 + 1800], [end - 1800, null]]}])),
        events: [{at: start + 86400, kind: 'firing', series: r.series[0], value: 81}, {at: start + 88200, kind: 'resolved', series: r.series[0], value: 70}]}});
    }
    if (path === '/api/notify/rules' && method === 'POST') {
      const rule = Object.assign({id: 'cpu-hot-1a2b'}, body);
      S.rules.push(Object.assign({}, rule, {error: null, state: 'ok', status: {pi_cpu: {state: 'ok', value: 25.5}}}));
      return ok({success: true, rule});
    }
    let m = /^\\/api\\/notify\\/rules\\/([^/]+)$/.exec(path);
    if (m && method === 'PUT') {
      const i = S.rules.findIndex(r => r.id === m[1]);
      S.rules[i] = Object.assign({}, S.rules[i], body, {state: body.enabled === false ? 'disabled' : S.rules[i].state});
      return ok({success: true, rule: body});
    }
    if (m && method === 'DELETE') {
      S.rules = S.rules.filter(r => r.id !== m[1]);
      return ok({success: true});
    }
    if (path === '/api/notify/channels/test') {
      if (body.channel) return ok({success: true, ok: true});
      return ok({success: true, ok: false, error: 'ntfy: topic is reserved (HTTP 401)', retriable: false});
    }
    if (path === '/api/notify/channels/lookup') {
      S.lookups = (S.lookups || 0) + 1;
      const bot = {bot: 'cockpit_test_bot', open_url: 'https://t.me/cockpit_test_bot', open_label: 'Open @cockpit_test_bot in Telegram'};
      if (S.lookups === 1) return ok(Object.assign({success: true, options: [], message: 'No messages yet. Send @cockpit_test_bot any message.'}, bot));
      return ok(Object.assign({success: true, message: 'Chats that messaged @cockpit_test_bot in the last 24 hours:',
        options: [{value: '5550001', label: 'Nate K', detail: '@natek'}]}, bot));
    }
    if (path === '/api/notify/channels' && method === 'POST') {
      const ch = body.type === 'telegram'
        ? {id: 'nate-k-77aa', type: 'telegram', name: body.name, enabled: true, chat_id: body.chat_id, bot_token_set: true, summary: `chat ${body.chat_id}`}
        : {id: 'my-phone-9f3c', type: body.type, name: body.name, enabled: true, server: body.server, topic: body.topic,
          token_set: false, summary: `${body.topic} on ntfy.sh`};
      S.channels.push(ch);
      return ok({success: true, channel: ch});
    }
    if (path === '/api/notify/settings' && method === 'PUT') {
      Object.assign(S.settings, body);
      return ok({success: true, settings: S.settings});
    }
    if (path === '/api/notify/services' && method === 'PUT') {
      Object.assign(S.services.settings, body);
      S.services.services.forEach(x => { x.watched = x.self ? S.services.settings.dashboard : S.services.settings.watch.includes(x.id); });
      return ok({success: true, services: JSON.parse(JSON.stringify(S.services))});
    }
    if (path === '/api/notify/system' && method === 'PUT') {
      Object.assign(S.system, body);
      return ok({success: true, system: S.system});
    }
    if (path === '/api/notify/mute') {
      S.muted_until = body.minutes ? now() + body.minutes * 60 : null;
      return ok({success: true, muted_until: S.muted_until});
    }
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([
    {id: 'c1', name: 'Garage', seriesIds: ['garage_temperature']},
    {id: 'c2', name: 'CPU', seriesIds: ['pi_cpu']}]));
})();
</script>
"""

TEST = r"""
const req = (path, method) => window.__req.filter(r => r.path === path && (!method || r.method === method));
const last = (path, method) => req(path, method).slice(-1)[0];
const until = async (fn, ms = 5000) => { const t = Date.now(); while (Date.now() - t < ms) { if (fn()) return true; await wait(40); } return false; };
const $ = (s, root) => (root || document).querySelector(s);
const $$ = (s, root) => Array.from((root || document).querySelectorAll(s));
const btn = (re, root) => $$('button', root).find(b => re.test(b.textContent));
const plot = id => document.getElementById('chart-plot-' + id);
const bad = Cockpit.cssVar('--bad');

await until(() => plot('c1') && plot('c1').dataset.plotted === '1' && plot('c2') && plot('c2').dataset.plotted === '1');

// --- bells, badge, threshold lines
const bell1 = $('#chart-c1 .chart-bell'), bell2 = $('#chart-c2 .chart-bell');
check('a chart with a firing rule rings, with a count', bell1.classList.contains('is-firing') && $('.chart-bell-count', bell1).textContent === '1'
  && !$('.chart-bell-count', bell1).hidden && /Garage freezing/.test(bell1.title), bell1.className);
check('a chart without rules has a plain bell', !bell2.classList.contains('has-rules') && !bell2.classList.contains('is-firing')
  && $('.chart-bell-count', bell2).hidden);
check('the header button counts firing alerts', $('#alerts-firing').textContent === '1' && !$('#alerts-firing').hidden
  && $('#alerts-btn').classList.contains('is-firing'));
const shapes1 = plot('c1').layout.shapes || [];
check('the threshold is a dotted line (dashes are forecasts), red while firing', shapes1.length === 1 && shapes1[0].y0 === 34 && shapes1[0].y1 === 34
  && shapes1[0].line.dash === 'dot' && shapes1[0].line.color === bad, shapes1);
check('a threshold far outside the data draws no line', !shapes1.some(s => s.y0 === 120));
check('the line is labelled with its condition', (plot('c1').layout.annotations || []).some(a => a.text === '&lt; 34'
  && $$('#chart-plot-c1 .annotation-text').some(t => t.textContent === '< 34')),
  [(plot('c1').layout.annotations || []).map(a => a.text), $$('#chart-plot-c1 .annotation-text').map(t => t.textContent)]);
check('no lines on a chart without rules', !(plot('c2').layout.shapes || []).length);

// --- a chart's bell: new rule for its series, prefilled
bell2.click();
await until(() => $('.alert-editor'));
check('the dialog opens on a new rule', Cockpit.isModalOpen('alertsModal') && !!$('.alert-editor'));
document.getElementById('alertsModal').click();   // the backdrop
await wait(50);
check('a click outside leaves it open, the half-made rule too', Cockpit.isModalOpen('alertsModal') && !!$('.alert-editor'));
check('it watches the chart’s series', $$('.alert-series-pick .series-pill-name').map(e => e.textContent).join() === 'CPU Usage');
const value = $('.alert-value');
check('the threshold starts at the latest value', value.value === '25.5', value.value);
check('units follow the series', $('.alert-units').textContent === '%');
check('no channel yet: the footer still offers Create', !!btn(/Create alert/, $('#alerts-footer')));
await until(() => last('/api/notify/rules/preview'));
value.value = '28';
value.dispatchEvent(new Event('input'));
const sentence = () => $('.alert-sentence').textContent;
check('the sentence reads the rule', /^Notify when CPU Usage stays above 28% for 5 minutes\. One notification per episode, no reminders\. Notify again when it recovers\.$/.test(sentence()), sentence());
await until(() => last('/api/notify/rules/preview').body.rule.condition.value === 28);
const pv = last('/api/notify/rules/preview').body;
check('the preview replays the draft over 7 days', pv.days === 7 && JSON.stringify(pv.rule.series) === '["pi_cpu"]'
  && pv.rule.condition.op === 'above' && pv.rule.hold === '5m' && pv.rule.smooth.reduce === 'latest', pv);
await until(() => $('.preview-verdict'));
check('the backtest counts notifications', /6 notifications/.test($('.preview-verdict').textContent)
  && /3 alerts, 3 resolved/.test($('.preview-verdict').textContent) && /1h 30m|1h 30/.test($('.preview-verdict').textContent),
  $('.preview-verdict').textContent);
check('firing intervals on a 7-day bar', $$('.bt-seg').length === 3 && /now/.test($('.bt-axis').textContent));
check('now: the current value against the threshold', /25\.5%/.test($('.preview-now').textContent) && /OK/.test($('.preview-now').textContent));

const hold = $('select[aria-label="Must hold for"]');
hold.value = '10m';
hold.dispatchEvent(new Event('change'));
check('the sentence follows the hold', /stays above 28% for 10 minutes/.test(sentence()), sentence());
const smooth = $('select[aria-label="Compare"]');
smooth.value = 'median';
smooth.dispatchEvent(new Event('change'));
check('smoothing shows its window and reads in the sentence', !$('select[aria-label="Smoothing window"]').closest('span').hidden
  && /the 5-minute median of CPU Usage stays above 28%/.test(sentence()), sentence());
smooth.value = 'latest';
smooth.dispatchEvent(new Event('change'));

$('.alert-condition .segmented button[data-value="stale"]').click();
check('“No data” swaps the threshold for a duration', $('.alert-threshold').hidden && !$('select[aria-label="No data for"]').closest('.field-inline').hidden
  && $('select[aria-label="Compare"]').closest('.field').hidden);
check('the stale sentence', /^Notify when CPU Usage sends no data for 30 minutes, and that lasts another 10 minutes\./.test(sentence()), sentence());
await until(() => last('/api/notify/rules/preview').body.rule.condition.op === 'stale');
check('stale previews send no smoothing', !('smooth' in last('/api/notify/rules/preview').body.rule)
  && last('/api/notify/rules/preview').body.rule.condition.after === '30m');
$('.alert-condition .segmented button[data-value="above"]').click();

const prioSeg = $('.segmented[aria-label="Priority"]');
const prioHint = () => $('.priority-hint').textContent;
check('Normal warns that Android may hold it', /Android/.test(prioHint()), prioHint());
prioSeg.querySelector('button[data-value="high"]').click();
check('High says it wakes the phone', /Wakes a locked phone/.test(prioHint()), prioHint());
prioSeg.querySelector('button[data-value="default"]').click();

check('a blank name suggests one', $('input[aria-label="Alert name"]').placeholder === 'CPU Usage above 28%', $('input[aria-label="Alert name"]').placeholder);
btn(/Create alert/, $('#alerts-footer')).click();
await until(() => req('/api/notify/rules', 'POST').length);
const created = last('/api/notify/rules', 'POST').body;
check('save sends exactly the rule in the form', JSON.stringify(created) === JSON.stringify({
  name: 'CPU Usage above 28%', enabled: true, series: ['pi_cpu'], hold: '10m', repeat: '0', notify_resolved: true, clear_hold: '0',
  priority: 'default', channels: [], condition: {op: 'above', value: 28}, smooth: {reduce: 'latest'}, hysteresis: 0}), created);
await until(() => !$('.alert-editor') && $$('.alert-rule').length === 3);
check('back on the list with the new rule', $$('.alert-rule').length === 3 && !!$('.alert-rule[data-rule="cpu-hot-1a2b"]'));
await until(() => (plot('c2').layout.shapes || []).length === 1);
check('the new threshold line appears on its chart', (plot('c2').layout.shapes || [])[0].y0 === 28
  && plot('c2').layout.shapes[0].line.color !== bad, plot('c2').layout.shapes);
check('its bell now marks the chart as watched', bell2.classList.contains('has-rules') && !bell2.classList.contains('is-firing'));
check('the line for an unchanged chart wasn’t redrawn into something else', (plot('c1').layout.shapes || []).length === 1);
check('no channel: the rules tab says so', /No channel yet/.test($('#alerts-body').textContent));

// --- an existing rule round-trips through the editor unchanged
$('.alert-rule[data-rule="garage-freeze"] .edit-alert-btn').click();
await until(() => $('.alert-editor'));
check('the editor loads the rule', $('.alert-value').value === '34'
  && $('.alert-condition .segmented button[aria-pressed="true"]').dataset.value === 'below'
  && $('select[aria-label="Compare"]').value === 'avg' && $('select[aria-label="Must hold for"]').value === '10m');
check('its sentence', /^Notify when the 5-minute average of Garage Temperature stays below 34 °F for 10 minutes\. Remind every hour while it lasts\. Notify again when it recovers \(back above 35 °F\) and stays that way for 5 minutes\.$/.test(sentence()), sentence());
btn(/^Save$/, $('#alerts-footer')).click();
await until(() => req('/api/notify/rules/garage-freeze', 'PUT').length);
const saved = last('/api/notify/rules/garage-freeze', 'PUT').body;
const pick = r => JSON.stringify(['id', 'name', 'enabled', 'series', 'condition', 'smooth', 'hold', 'repeat', 'notify_resolved', 'hysteresis', 'clear_hold', 'priority', 'channels'].map(k => r[k]));
check('saving untouched sends the same rule', pick(saved) === pick(__FREEZE__), [saved, __FREEZE__]);

// --- a chart with rules: its bell filters the list
await until(() => !$('.alert-editor'));
Cockpit.closeModal('alertsModal');
bell1.click();
await until(() => $$('.alert-rule').length === 2);
check('a watched chart’s bell lists its alerts', $$('.alert-rule').map(r => r.dataset.rule).join() === 'garage-freeze,garage-hot'
  && /Garage/.test($('.alerts-toolbar .chip').textContent));
btn(/Show all alerts/).click();
check('show all', $$('.alert-rule').length === 3);

// --- switch and delete
$('.alert-rule[data-rule="garage-hot"] .switch').click();
await until(() => req('/api/notify/rules/garage-hot', 'PUT').length);
check('the switch turns a rule off', last('/api/notify/rules/garage-hot', 'PUT').body.enabled === false);
await until(() => $('.alert-rule[data-rule="garage-hot"][data-state="disabled"]'));
$('.alert-rule[data-rule="garage-hot"] .delete-alert-btn').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
check('delete asks first', req('/api/notify/rules/garage-hot', 'DELETE').length === 0);
document.getElementById('confirm-ok').click();
await until(() => req('/api/notify/rules/garage-hot', 'DELETE').length && $$('.alert-rule').length === 2);
check('delete removes it', !$('.alert-rule[data-rule="garage-hot"]'));

// --- channels: add ntfy, test the draft, save, test the saved one
$('#alerts-tabs [data-tab="channels"]').click();
check('no channels yet', /No channels yet/.test($('#alerts-body').textContent));
btn(/Add channel/).click();
await until(() => $('.channel-form input[data-field="topic"]'));
const topic = $('.channel-form input[data-field="topic"]');
check('the form comes from the type schema', $('.channel-form input[data-field="server"]').value === 'https://ntfy.sh'
  && $('.channel-form input[data-field="token"]').type === 'password');
check('a random, unguessable topic is suggested', /^cockpit-testhost-[a-z0-9]{8}$/.test(topic.value), topic.value);
check('setup help says where to subscribe', $('.channel-subscribe code').textContent === topic.value
  && $('.channel-subscribe a').href === 'https://ntfy.sh/' + topic.value && $$('.channel-steps li').length === 4);
check('setup help tells Android to turn on instant delivery', /Enable instant delivery/.test($$('.channel-steps li')[3].textContent));
const nm = $('.channel-form input[aria-label="Name"]');
nm.value = 'My phone';
nm.dispatchEvent(new Event('input'));
btn(/Send test/, $('.alert-editor')).click();
await until(() => req('/api/notify/channels/test').length && /Delivered/.test($('.channel-test-result').textContent));
const t1 = last('/api/notify/channels/test').body.channel;
check('the draft test sends the form', t1.type === 'ntfy' && t1.name === 'My phone' && t1.topic === topic.value && t1.server === 'https://ntfy.sh' && t1.token === '', t1);
check('a delivered test says so', /Delivered/.test($('.channel-test-result').textContent));
btn(/Add channel/, $('#alerts-footer')).click();
await until(() => req('/api/notify/channels', 'POST').length && $('.channel-card'));
check('save adds the channel', last('/api/notify/channels', 'POST').body.topic === topic.value && $$('.channel-card').length === 1);
check('links in notifications point at this address', req('/api/notify/settings', 'PUT').length === 1
  && last('/api/notify/settings', 'PUT').body.link_base === location.origin);
btn(/Send test/, $('.channel-card')).click();
await until(() => $('.channel-card .channel-test-result .callout'));
check('a failed test shows the server’s error', last('/api/notify/channels/test').body.id === 'my-phone-9f3c'
  && /topic is reserved \(HTTP 401\)/.test($('.channel-card .channel-test-result').textContent));
check('the subtitle names the channel', /sending to My phone/.test($('#alerts-subtitle').textContent), $('#alerts-subtitle').textContent);

// --- a second channel: Telegram, its chat found with "Find my chat"
btn(/Add channel/).click();
await until(() => $('.channel-form select[aria-label="Channel type"]'));
const typeSel = $('.channel-form select[aria-label="Channel type"]');
check('both channel types are offered, ntfy first', [...typeSel.options].map(o => o.value).join() === 'ntfy,telegram' && typeSel.value === 'ntfy');
typeSel.value = 'telegram';
typeSel.dispatchEvent(new Event('change'));
await until(() => $('.channel-form input[data-field="bot_token"]'));
const tok = $('.channel-form input[data-field="bot_token"]');
check('the Telegram form: a secret token, a chat with Find my chat, BotFather steps', tok.type === 'password'
  && !!btn(/Find my chat/, $('.channel-form')) && /@BotFather/.test($('.channel-steps').textContent) && !$('.channel-form input[data-field="topic"]'));
tok.value = '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw';
tok.dispatchEvent(new Event('input'));
btn(/Find my chat/, $('.channel-form')).click();
await until(() => $('.lookup-open'));
const lk = last('/api/notify/channels/lookup').body;
check('Find my chat sends the draft and the field', lk.field === 'chat_id' && lk.channel.type === 'telegram' && lk.channel.bot_token === tok.value, lk);
check('no messages yet: says what to do, links to the bot', /No messages yet/.test($('.lookup-results').textContent)
  && $('.lookup-open').href === 'https://t.me/cockpit_test_bot' && /Open @cockpit_test_bot/.test($('.lookup-open').textContent));
btn(/Find my chat/, $('.channel-form')).click();
await until(() => $('.lookup-option'));
const chatIn = $('.channel-form input[data-field="chat_id"]');
check('one chat found: picked, and it names the channel', chatIn.value === '5550001'
  && $('.channel-form input[aria-label="Name"]').value === 'Nate K' && $('.lookup-option').getAttribute('aria-pressed') === 'true'
  && /@natek/.test($('.lookup-option').textContent) && !$('.lookup-open'));
btn(/Add channel/, $('#alerts-footer')).click();
await until(() => req('/api/notify/channels', 'POST').length === 2 && $$('.channel-card').length === 2);
const tgSaved = last('/api/notify/channels', 'POST').body;
check('save sends the Telegram channel', tgSaved.type === 'telegram' && tgSaved.name === 'Nate K' && tgSaved.chat_id === '5550001'
  && tgSaved.bot_token === tok.value && !('topic' in tgSaved), tgSaved);
check('its card shows the chat', /chat 5550001/.test($('.channel-card[data-channel="nate-k-77aa"]').textContent));

// --- system: reboot switch, pause
$('#alerts-tabs [data-tab="system"]').click();
check('reboot and service priorities say what wakes Android', $$('.reboot-section .priority-note, .services-section .priority-note').length === 2
  && /High and Urgent wake a locked Android phone/.test($('.reboot-section .priority-note').textContent));
check('last reboot is explained', /no clean shutdown/.test($('.reboot-section').textContent));
$('.reboot-section .switch').click();
await until(() => req('/api/notify/system', 'PUT').length);
check('the reboot switch saves', JSON.stringify(last('/api/notify/system', 'PUT').body) === '{"reboot_alert":false}');
// the first switch is the one clicked (others in the section may already read false)
await until(() => $('.reboot-section .switch').getAttribute('aria-checked') === 'false');

// --- system: services
const svcRow = (id) => $(`.services-section .svc-watch-row[data-id="${id}"]`);
check('services: the dashboard first, then each configured service',
  $$('.services-section .svc-watch-row').map(r => r.dataset.id).join() === '_dashboard,gateway,smbd');
check('a reported outage reads as down, with systemd’s reason', svcRow('gateway').querySelector('.alert-dot.firing')
  && /Down since .*: it exited with status 1/.test(svcRow('gateway').textContent), svcRow('gateway').textContent);
check('the last unexpected event is shown', /Last: restarted unexpectedly, /.test(svcRow('_dashboard').textContent));
check('a running service shows uptime and systemd restarts, its name humanized',
  /^Samba/.test(svcRow('smbd').querySelector('.svc-watch-name').textContent)
  && /Running · up 3d · systemd restarted it 2×/.test(svcRow('smbd').textContent)
  && !svcRow('smbd').classList.contains('is-watched'), svcRow('smbd').textContent);
$('#alerts-body').scrollTop = 200;
const scrolled = $('#alerts-body').scrollTop;
svcRow('smbd').querySelector('.switch').click();
await until(() => req('/api/notify/services', 'PUT').length);
check('watching a service saves the whole list', JSON.stringify(last('/api/notify/services', 'PUT').body) === '{"watch":["gateway","smbd"]}',
  JSON.stringify(last('/api/notify/services', 'PUT').body));
await until(() => svcRow('smbd').classList.contains('is-watched'));
check('…and redraws in place, without scrolling the dialog', $('#alerts-body').scrollTop === scrolled
  && svcRow('smbd').querySelector('.switch').getAttribute('aria-checked') === 'true', [scrolled, $('#alerts-body').scrollTop]);
svcRow('_dashboard').querySelector('.switch').click();
await until(() => req('/api/notify/services', 'PUT').length === 2);
check('the dashboard’s own switch', JSON.stringify(last('/api/notify/services', 'PUT').body) === '{"dashboard":false}');
const svcHold = $('.services-section select[aria-label="Notify once it’s been down for"]');
check('hold shows the saved value', svcHold && svcHold.value === '30s');
svcHold.value = '2m';
svcHold.dispatchEvent(new Event('change'));
await until(() => req('/api/notify/services', 'PUT').length === 3);
check('hold saves', JSON.stringify(last('/api/notify/services', 'PUT').body) === '{"hold":"2m"}');

btn(/^1 hour$/, $('.pause-section')).click();
await until(() => req('/api/notify/mute').length && !$('#alerts-banner').hidden);
check('pause for an hour', last('/api/notify/mute').body.minutes === 60 && /paused until/.test($('#alerts-banner').textContent));
btn(/Resume/, $('#alerts-banner')).click();
await until(() => last('/api/notify/mute').body.minutes === 0 && $('#alerts-banner').hidden);
check('resume', $('#alerts-banner').hidden);

// --- history
$('#alerts-tabs [data-tab="history"]').click();
const item = $('.alert-history .timeline-item');
check('history lists each channel’s result', /phone: delivered/.test(item.textContent) && /unauthorized \(HTTP 401\)/.test(item.textContent));
const items = $$('.alert-history .timeline-item');
check('each level is labelled', items.map(i => i.querySelector('.hist-level').textContent).join() === 'Critical,Resolved,Warning,Info,Test',
  items.map(i => i.querySelector('.hist-level').textContent));
const dotColors = items.map(i => getComputedStyle(i.querySelector('.timeline-dot')).color);
check('each level has its own color', new Set(dotColors).size === 5, dotColors);
check('critical is red, resolved green', dotColors[0] === getComputedStyle($('.hist-level.lvl-critical')).color
  && /248, 113, 113|rgb\(2[0-9]{2}, 1[0-9]{2}, 1[0-9]{2}\)/.test(dotColors[0]) && dotColors[1] !== dotColors[0], dotColors);
const chipOf = (i, re) => Array.from(i.querySelectorAll('.chip')).find(c => re.test(c.textContent));
check('a delivered chip stays neutral; a failure is red', !chipOf(items[0], /phone: delivered/).classList.contains('ok')
  && chipOf(items[0], /mail: failed/).classList.contains('bad'));
check('a test isn’t labelled with its source twice', !/· test/.test(items[4].querySelector('.hist-meta').textContent),
  items[4].querySelector('.hist-meta').textContent);
check('no stray null/undefined anywhere in the dialog', !/\bnull\b|undefined/.test($('#alertsModal').textContent));

// --- the #alerts hash opens the dialog (palette / Server dialog on other pages, notification links)
Cockpit.closeModal('alertsModal');
check('closing clears the hash', !location.hash);
location.hash = '#alerts/channels';
await until(() => Cockpit.isModalOpen('alertsModal') && $('.channel-card'));
check('#alerts/<tab> opens that tab', $('#alerts-tabs [data-tab="channels"]').getAttribute('aria-selected') === 'true');
Cockpit.closeModal('alertsModal');
check('the Server dialog’s bell opens the System tab', !!document.getElementById('srv-alerts-btn'));
document.getElementById('srv-alerts-btn').click();
await until(() => Cockpit.isModalOpen('alertsModal') && $('.reboot-section'));
check('…on this page, in place', Cockpit.isModalOpen('alertsModal') && !Cockpit.isModalOpen('serverModal'));
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    subs = {'SERIES': SERIES, 'TYPES': channel_types(), 'FREEZE': FREEZE, 'HOT': HOT}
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
def test_alerts_dialog_and_chart_integration(tmp_path):
    _assert_all(_run(_render(tmp_path), 1440, 2000))
