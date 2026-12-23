"""
Charts → Data → Sources (static/data-sources.js) on the real charts.html in
headless Chromium, against a stateful stub of /api/sources that behaves like
the server (timeseries/sources.py, source_routes.py, ambient.py,
wunderground.py) and records every request.

Ambient Weather: the tab shows before the slow overview lands and keeps a
half-typed key when it does; with no sources, a line per type; refused keys;
connecting makes a card; a new station records nothing until its readings
are chosen (suggested ones ticked, Suggested / All / None, a name on charts
prefilled with the station's own, a bad or taken name refused); then picks
save once per pause, polls patch values in place, the source can be given a
name, history with progress, pause, Rename opens that node's rename field
under Nodes, polling stops off the tab, a second source of the same type is
numbered, and removing one asks first and leaves the others alone.

Weather Underground: key + station ID (the ID is required; a refused key
keeps what was typed); its station waits to be set up, named by its ID;
picks; adding a second station (a refused one, a quiet one, which can't be
set up until it reports) and removing it; a half-typed station ID survives
another source's card arriving; history; changing the key (no station field
once one is saved); removing the source.

Places with a weather forecast: Add a place (named Home at first, a station's
outdoor temperature as the outside and its location chosen; a series of no
station, or none, gets a town to look up or coordinates), numbers checked
before sending, the server's refusal shown with what was typed kept, saving
the station's place sends only that it is the station's, its card (place,
outside, how far ahead, how far off by day), pause, Change; a second place
found by its town, with no thermometer, offered no series another place has;
what's typed survives a poll; Remove says how many predictions it stops.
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

WU_FIELDS = [
    ('temp', 'Outdoor Temperature', 'Outdoor', '°F', 28.4, True),
    ('humidity', 'Outdoor Humidity', 'Outdoor', '%', 81, True),
    ('windChill', 'Wind Chill', 'Outdoor', '°F', 21.0, False),
    ('windSpeed', 'Wind Speed', 'Wind', 'mph', 6, True),
    ('pressure', 'Pressure', 'Pressure', 'hPa', 1019.6, True),
]

STUB = """
<script>
(function () {
  const MAC = __MAC__;
  const FIELDS = __FIELDS__;
  const WU_FIELDS = __WU_FIELDS__;
  const LABELS = {ambient: 'Ambient Weather', wunderground: 'Weather Underground'};
  const TAKEN = ['Shop'];
  function reply(status, body, delay) {
    const r = {ok: status < 400, status, statusText: 'X',
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))};
    return delay ? new Promise(res => setTimeout(() => res(r), delay)) : Promise.resolve(r);
  }
  const ok = (b, d) => reply(200, b, d);
  const bad = (error, d) => reply(400, {success: false, error}, d);
  const now = () => Date.now() / 1000;
  const slug = (n) => n.toLowerCase().replace(/[ -]/g, '_');
  window.__req = [];
  window.__overviewDone = false;
  const S = window.__server = {sources: [], gets: 0};
  const values = window.__values = Object.fromEntries(FIELDS.map(f => [f[0], f[4]]));

  function fieldsView(catalog, vals, entry, node) {
    const picked = Array.isArray(entry.fields) ? entry.fields : null;
    return catalog.map(([key, label, group, units, value, def]) => ({key, label, group, units,
      value: vals ? vals[key] : value, recording: !!picked && picked.includes(key), default: def,
      series_id: slug(node) + '_' + key, description: ''}));
  }
  function awnStatus(src) {
    const configured = src.keys;
    const on = configured && src.enabled;
    const entry = src.devices[MAC] || {};
    const node = entry.node || 'Kalispell PWS';
    const fields = fieldsView(FIELDS, values, entry, node);
    return {keys: {application_key: configured, api_key: configured}, configured,
      state: !on ? 'off' : src.polled ? 'ok' : 'connecting',
      devices: on && src.polled ? [{id: MAC, mac: MAC, name: 'Kalispell PWS', location: 'Kalispell', last_reading: now() - 40,
        node, fields, recording: fields.filter(f => f.recording).length,
        setup: Array.isArray(entry.fields), node_fixed: Array.isArray(entry.fields)}] : [],
      account_url: 'https://ambientweather.net/account'};
  }
  function wuStatus(src) {
    const ids = Object.keys(src.stations);
    const configured = !!(src.keys && ids.length);
    const on = configured && src.enabled;
    const devices = !on ? [] : ids.map(id => {
      const quiet = id === 'KQUIET1';
      const entry = src.stations[id];
      const node = entry.node || id;
      const fields = quiet ? [] : fieldsView(WU_FIELDS, null, entry, node);
      return {id, name: quiet ? null : 'Lakeside', location: null, software: quiet ? null : 'WeatherLink',
        last_reading: quiet ? null : now() - 90, node, fields, recording: fields.filter(f => f.recording).length,
        missing: quiet, setup: Array.isArray(entry.fields), node_fixed: Array.isArray(entry.fields)};
    });
    const n = Math.max(1, ids.length);
    const min = Math.max(1, Math.ceil(n * 1440 / 1450));
    const minutes = Math.max(src.poll_minutes || 2 * n, min);
    const poll = {minutes, saved: src.poll_minutes || null, default: Math.max(2 * n, min), min, max: 1440,
      per_day: Math.ceil(n * 1440 / minutes), max_per_day: 1450, used_24h: 37};
    return {keys: {api_key: src.keys}, configured, state: on ? 'ok' : 'off', stations: ids, devices,
      account_url: 'https://www.wunderground.com/member/api-keys', max_stations: 4, poll};
  }
  // places with a weather forecast (timeseries/forecast.py): their status, and /api/places
  const CANDS = [{id: 'kalispell_pws_outdoor_temperature', name: 'Kalispell PWS Outdoor Temperature', units: '°F', station: true, outdoor: true},
    {id: 'shop_temp', name: 'Shop Temperature', units: '°F', station: false, outdoor: false}];
  const TOWNS = [{name: 'Golden', region: 'Colorado', country: 'United States', latitude: 39.8, longitude: -105.2},
    {name: 'Golden', region: 'British Columbia', country: 'Canada', latitude: 51.3, longitude: -117}];
  const F = window.__fc = {places: [], n: 0};
  function pstatus(c) {
    const s = CANDS.find(x => x.id === c.series);
    const live = c.enabled && c.polled;
    return {id: c.id, name: c.name, configured: true, enabled: c.enabled, state: !c.enabled ? 'off' : live ? 'ok' : 'connecting', error: null,
      latitude: c.latitude, longitude: c.longitude, place: c.place, series: c.series, series_name: s ? s.name : null, units: '°F', now: now(),
      forecast: live ? {fetched_at: now() - 3600, models: ['ncep_nbm_conus', 'ecmwf_ifs025', 'gfs_seamless'],
        until: {ncep_nbm_conus: now() + 11 * 86400, ecmwf_ifs025: now() + 15 * 86400}, elevation: 913} : null,
      ensemble: live ? {fetched_at: now() - 3600, members: 51, until: now() + 15 * 86400} : null,
      verification: live ? {computed_at: 1000, days: 60, series: c.series,
        leads: [0, 1, 2, 3, 4, 5, 6, 7].map(d => ({day: d, n: 1400, bias: 0.5, rmse: 3 + 0.3 * d}))} : null};
  }
  function pupdate(c, body) {      // c changed in place, or an error string
    const others = F.places.filter(x => x.id !== c.id);
    if ('name' in body) {
      if (!body.name) return 'Give the place a name.';
      if (others.some(x => x.name.toLowerCase() === body.name.toLowerCase())) return `There’s already a place called ${body.name}.`;
      c.name = body.name;
    }
    if ('series' in body) {
      if (body.series && !CANDS.some(x => x.id === body.series)) return 'No such series.';
      if (body.series && others.some(x => x.series === body.series)) return 'That is already the outside at another place.';
      c.series = body.series || null;
    }
    if (body.from_station) {
      const s = CANDS.find(x => x.id === c.series);
      if (!s) return 'Pick the station’s outdoor temperature first.';
      if (!s.station) return 'That station doesn’t say where it is. Enter the location instead.';
      Object.assign(c, {latitude: 39.7, longitude: -105.2, place: 'station'});
    } else if ('latitude' in body || 'longitude' in body) {
      if (typeof body.latitude !== 'number' || Math.abs(body.latitude) > 90) return 'Latitude must be between −90 and 90';
      if (typeof body.longitude !== 'number' || Math.abs(body.longitude) > 180) return 'Longitude must be between −180 and 180';
      Object.assign(c, {latitude: body.latitude, longitude: body.longitude, place: 'typed'});
    }
    if ('enabled' in body) c.enabled = body.enabled;
    if (c.latitude == null) return 'Enter the location first.';
    c.polled = false;
    return null;
  }
  function status(src) {
    const base = {id: src.id, type: src.type, label: LABELS[src.type], name: src.name, enabled: src.enabled,
      error: null, last_poll: now(), last_ok: src.polled ? now() - 5 : null, poll_seconds: 60,
      backfill: src.backfill, config_error: null, now: now()};
    return Object.assign(base, src.type === 'ambient' ? awnStatus(src) : wuStatus(src));
  }
  // PUT /api/sources/<id> (and a new source's first save): an error string, or null
  function apply(src, body) {
    if ('name' in body) {
      const n = String(body.name || '').trim().replace(/\\s+/g, ' ');
      if (n.length > 40) return 'Names can be up to 40 characters.';
      src.name = n || null;
    }
    const station = (entry, change) => {
      if ('node' in change) {
        if (TAKEN.includes(change.node)) return `“${change.node}” is already a node’s name; pick another (you can merge them under Nodes later).`;
        entry.node = change.node;
      }
      if ('fields' in change) {
        if (change.fields === null) delete entry.fields;
        else entry.fields = change.fields;
      }
      return null;
    };
    if (src.type === 'ambient') {
      if (body.application_key || body.api_key) {
        if (body.api_key === 'wrong') return 'Ambient Weather doesn’t accept that API key.';
        src.keys = true;
        if (!('enabled' in body)) src.enabled = true;
      }
      for (const [id, change] of Object.entries(body.devices || {})) {
        if (change === null) { delete src.devices[id]; continue; }
        const entry = Object.assign({}, src.devices[id]);
        const err = station(entry, change);
        if (err) return err;
        src.devices[id] = entry;
      }
    } else {
      const key = (body.api_key || '').trim();
      if (key === 'badkey') return 'Weather Underground doesn’t accept that API key.';
      const had = Object.keys(src.stations).length;
      for (const [raw, change] of Object.entries(body.stations || {})) {
        const id = raw.toUpperCase();
        if (change === null) { delete src.stations[id]; continue; }
        if (!src.stations[id] && id === 'KNOPE') return 'Station KNOPE hasn’t reported in the last hour, or that isn’t its ID.';
        const entry = Object.assign({}, src.stations[id]);
        const err = station(entry, change);
        if (err) return err;
        src.stations[id] = entry;
      }
      if (key) src.keys = true;
      if ((key || (!had && Object.keys(src.stations).length)) && !('enabled' in body)) src.enabled = true;
      if ('poll_minutes' in body) {
        const n = Math.max(1, Object.keys(src.stations).length);
        const min = Math.max(1, Math.ceil(n * 1440 / 1450));
        if (body.poll_minutes !== null && body.poll_minutes < min) {
          return `Every ${min} minute${min > 1 ? 's' : ''} at the fastest with ${n} station${n > 1 ? 's' : ''}: Weather Underground allows 1,450 requests a day.`;
        }
        src.poll_minutes = body.poll_minutes;
      }
    }
    if ('enabled' in body) src.enabled = body.enabled;
    return null;
  }
  const order = (a, b) => (a.type === b.type ? a.id.localeCompare(b.id, undefined, {numeric: true}) : a.type === 'ambient' ? -1 : 1);
  function newId(type) {
    for (let n = 1; ; n++) {
      const id = n === 1 ? type : `${type}-${n}`;
      if (!S.sources.some(s => s.id === id)) return id;
    }
  }
  const blank = (type, id) => ({id, type, name: null, keys: false, enabled: false, polled: false, devices: {}, stations: {}, backfill: null});
  window.__addAmbient = () => {
    const src = blank('ambient', newId('ambient'));
    Object.assign(src, {keys: true, enabled: true, polled: true, devices: {[MAC]: {fields: ['tempf']}}});
    S.sources.push(src);
  };

  window.fetch = function (url, opts) {
    url = String(url).replace(/^[a-z]+:\\/\\/[^/]*/, '');
    const path = url.split('?')[0];
    const method = (opts && opts.method) || 'GET';
    const body = opts && opts.body ? JSON.parse(opts.body) : null;
    window.__req.push({method, path, url, body});
    if (path === '/api/timeseries/list') return ok([]);
    if (path === '/api/timeseries/renames') return ok({renames: []});
    if (path === '/api/data/overview') {
      return ok({stats: {}, external: {}, policies: {}, backup: null, job: null, operations: [],
        nodes: [{name: 'Kalispell', series: ['kalispell_tempf'], count: 1200, first: now() - 86400, last: now() - 60, radios: [], radio_ids: []}],
        disk: {db_size: 1e9, free: 8e11, total: 1e12, backup_needs: 2e9, can_backup: true},
        schedule: {next_run: null, last_run: null}}, 1200).then(r => { window.__overviewDone = true; return r; });
    }
    if (path === '/api/sources' && method === 'GET') {
      S.gets++;
      S.sources.sort(order);
      S.sources.forEach(src => {
        if (src.keys && src.enabled) src.polled = true;
        const b = src.backfill;
        if (b && b.running) {
          b.done = Math.min(b.total, b.done + Math.ceil(b.total / 2));
          b.samples += src.type === 'ambient' ? 2016 : 4320;
          if (b.done >= b.total) Object.assign(b, {running: false, finished_at: now()});
        }
      });
      const forecasts = {places: F.places.map(pstatus), candidates: CANDS, config_error: null, max: F.max || 20};
      F.places.forEach(c => { c.polled = true; });          // fetched by the next look
      return ok({types: [{type: 'ambient', label: LABELS.ambient}, {type: 'wunderground', label: LABELS.wunderground}],
        sources: S.sources.map(status), forecasts});
    }
    if (path === '/api/sources' && method === 'POST') {
      const src = blank(body.type, newId(body.type));
      const rest = Object.assign({}, body);
      delete rest.type;
      const err = apply(src, rest);
      if (err) return bad(err, 60);
      if (!status(src).configured) return bad('Enter your API key and a station ID.');
      S.sources.push(src);
      S.sources.sort(order);
      return reply(201, status(src), 80);
    }
    if (path === '/api/places/search') {
      const q = decodeURIComponent(url.split('?q=')[1]).toLowerCase();
      return ok({results: TOWNS.filter(t => t.name.toLowerCase() === q)}, 60);
    }
    if (path === '/api/places' && method === 'POST') {
      const c = {id: `p${++F.n}`, enabled: true, place: 'typed', series: null, latitude: null, longitude: null};
      const err = pupdate(c, body);
      if (err) return bad(err, 60);
      F.places.push(c);
      return reply(201, pstatus(c), 80);
    }
    const pm = path.match(/^\\/api\\/places\\/([a-z0-9]+)$/);
    if (pm) {
      const c = F.places.find(x => x.id === pm[1]);
      if (!c) return reply(404, {success: false, error: 'No such place (it may have been removed).'});
      if (method === 'DELETE') {
        F.places = F.places.filter(x => x !== c);
        return ok({success: true});
      }
      const copy = Object.assign({}, c);
      const err = pupdate(copy, body);
      if (err) return bad(err, 60);
      return ok(pstatus(Object.assign(c, copy)), 80);
    }
    const m = path.match(/^\\/api\\/sources\\/([a-z0-9-]+)(\\/[a-z]+)?$/);
    const src = m && S.sources.find(s => s.id === m[1]);
    if (m && !src) return reply(404, {success: false, error: 'No such source (it may have been removed).'});
    if (src && !m[2] && method === 'PUT') {
      const err = apply(src, body);
      return err ? bad(err, 60) : ok(status(src), 80);
    }
    if (src && !m[2] && method === 'DELETE') {
      S.sources = S.sources.filter(s => s !== src);
      return ok({success: true});
    }
    if (src && m[2] === '/backfill') {
      src.backfill = {running: true, days: body.days, done: 0, total: body.days, samples: 0, error: null, started_at: now(), finished_at: null};
      return ok({success: true, backfill: src.backfill});
    }
    if (path === '/api/timeseries/data/batch') return ok([]);
    return Promise.reject(new TypeError('offline harness: ' + url));
  };
  localStorage.setItem('autoRefreshEnabled', 'false');
  localStorage.setItem('chartConfigs', JSON.stringify([]));
})();
</script>
"""

COMMON = r"""
const req = (path, method) => window.__req.filter(r => r.path === path && (!method || r.method === method));
const until = async (fn, ms = 5000) => { const t = Date.now(); while (Date.now() - t < ms) { if (fn()) return true; await wait(40); } return false; };
const type = (el, text) => { el.focus(); el.value = text; el.dispatchEvent(new Event('input', {bubbles: true})); };
const enter = (el) => el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
const card = (id) => document.querySelector(`#data-body .source-list .source-card[data-source="${id}"]`);
const adder = (t) => document.querySelector(`#data-body .source-add-types .source-card[data-type="${t}"]`);
const keyIn = (root, k) => root && root.querySelector(`input[data-key="${k}"]`);
const posts = () => req('/api/sources', 'POST');
const lastBody = (path) => { const r = req(path, 'PUT'); return r.length ? JSON.stringify(r[r.length - 1].body) : null; };
"""

TEST = COMMON + r"""
const API = '/api/sources/ambient';
const stn = () => card('ambient') && card('ambient').querySelector(`.station[data-id="${__MAC__}"]`);
const cb = (k) => stn().querySelector(`input[data-field="${k}"]`);
const val = (k) => cb(k).closest('.source-field').querySelector('.source-val').textContent;
const rec = () => stn().querySelector('.station-record');
const nameIn = () => stn().querySelector('.station-name-input');

DataManager.open('sources');
await until(() => adder('ambient'));
check('the Sources tab draws before the slow overview lands', !!adder('ambient') && !window.__overviewDone);
check('the tab is selected', document.querySelector('#data-tabs [data-tab="sources"]').getAttribute('aria-selected') === 'true');
check('no sources yet: a line per type, each with Connect, no form', adder('ambient').classList.contains('is-compact')
  && adder('wunderground').classList.contains('is-compact') && !document.querySelector('#data-body input')
  && adder('ambient').querySelector('.source-open') && !document.querySelector('.source-add-title'));
adder('ambient').querySelector('.source-open').click();
await until(() => keyIn(adder('ambient'), 'application_key'));
const appKey = keyIn(adder('ambient'), 'application_key');
check('Connect opens the keys form, focused on the first key', document.activeElement === appKey);
const link = adder('ambient').querySelector('.source-steps a');
check('the steps link to the account page, in a new tab', link && link.href === 'https://ambientweather.net/account' && link.target === '_blank');
check('keys are password fields', appKey.type === 'password' && keyIn(adder('ambient'), 'api_key').type === 'password');

// a half-typed key survives the overview landing
type(appKey, 'app-123');
await until(() => window.__overviewDone);
await wait(150);
check('the overview landing keeps what was typed', keyIn(adder('ambient'), 'application_key') === appKey && appKey.value === 'app-123');

// refused keys
adder('ambient').querySelector('.source-connect').click();
await wait(30);
check('Connect with one key asks for both, without a request', posts().length === 0
  && /both keys/.test(adder('ambient').querySelector('.callout.bad').textContent));
type(keyIn(adder('ambient'), 'api_key'), 'wrong');
enter(keyIn(adder('ambient'), 'api_key'));
await until(() => posts().length === 1 && !adder('ambient').querySelector('.source-connect').disabled);
check('Enter connects with both keys', JSON.stringify(posts()[0].body) === JSON.stringify({type: 'ambient', application_key: 'app-123', api_key: 'wrong'}),
  posts()[0].body);
check('a refused key shows Ambient Weather’s reason', /doesn’t accept that API key/.test(adder('ambient').querySelector('.callout.bad').textContent));
check('…and the form keeps both keys to fix', keyIn(adder('ambient'), 'application_key').value === 'app-123'
  && keyIn(adder('ambient'), 'api_key').value === 'wrong');

// connect: a card of its own, its station waiting to be set up
type(keyIn(adder('ambient'), 'api_key'), 'api-456');
adder('ambient').querySelector('.source-connect').click();
await until(() => stn(), 6000);
check('connected: the source has its own card, and its type is one line again', !!card('ambient') && adder('ambient').classList.contains('is-compact')
  && !!document.querySelector('.source-add-title'));
check('the card is named for its type', card('ambient').querySelector('.ret-title').textContent === 'Ambient Weather');
check('the chip says Live', /Live/.test(card('ambient').querySelector('.source-state').textContent));
check('the station shows', /Kalispell PWS/.test(stn().querySelector('.station-name').textContent)
  && /Kalispell · 00:0E:C6:20:0F:7B/.test(stn().querySelector('.station-id .hint').textContent));
check('nothing is recorded until readings are chosen', stn().classList.contains('is-new') && !req(API, 'PUT').length
  && /Nothing is recorded until you do/.test(stn().textContent));
check('the name on charts starts as the station’s own', nameIn().value === 'Kalispell PWS'
  && /Kalispell PWS Outdoor Temperature/.test(stn().querySelector('.station-name-preview').textContent));
const groups = Array.from(stn().querySelectorAll('.source-group-title')).map(e => e.textContent);
check('readings are grouped in catalog order', JSON.stringify(groups) === JSON.stringify(['Outdoor', 'Indoor', 'Wind', 'Pressure', 'Battery']), groups);
check('values carry their units', val('tempf') === '41.2°F' && val('baromrelin') === '1013.21 hPa' && val('humidity') === '55%' && val('battout') === '1',
  [val('tempf'), val('baromrelin'), val('humidity'), val('battout')]);
check('suggested readings are ticked, batteries aren’t', cb('tempf').checked && !cb('battout').checked && /Record 5 readings/.test(rec().textContent));
check('the keys never show again', !/app-123|api-456/.test(document.getElementById('data-body').innerHTML));

// quick picks
stn().querySelector('.pick-none').click();
check('None: nothing to record', rec().disabled && /Pick a reading/.test(rec().textContent) && !cb('tempf').checked);
stn().querySelector('.pick-all').click();
check('All: every reading', /Record 6 readings/.test(rec().textContent) && cb('battout').checked && !rec().disabled);
stn().querySelector('.pick-suggested').click();
check('Suggested: back to the suggested ones', /Record 5 readings/.test(rec().textContent) && !cb('battout').checked);
cb('humidity').click();
check('a tick counts', /Record 4 readings/.test(rec().textContent));
cb('humidity').click();

// the name
type(nameIn(), 'Bad/name');
check('a name with other characters is refused before sending', rec().disabled
  && stn().querySelector('.station-name-preview').classList.contains('is-bad'));
type(nameIn(), 'Shop');
rec().click();
await until(() => stn().querySelector('.callout.bad'));
check('a name that’s another node’s is refused, with the reason', /already a node’s name/.test(stn().querySelector('.callout.bad').textContent)
  && stn().classList.contains('is-new'));
check('…keeping the name and the picks', nameIn().value === 'Shop' && cb('tempf').checked && !cb('battout').checked);
type(nameIn(), 'Kalispell');
enter(nameIn());
await until(() => stn() && !stn().classList.contains('is-new'));
check('Enter records the picks under the name', lastBody(API) === JSON.stringify({devices: {[__MAC__]:
  {fields: ['tempf', 'humidity', 'tempinf', 'windspeedmph', 'baromrelin'], node: 'Kalispell'}}}), lastBody(API));
check('recording: the node and the count', stn().querySelector('.station-node-name').textContent === 'Kalispell'
  && /5 of 6 readings recorded/.test(stn().querySelector('.station-node').textContent), stn().querySelector('.station-node').textContent);
check('…with a toast', /Recording 5 readings as Kalispell/.test(document.body.textContent));

// the checklist folds: collapsed to start with, opened by its toggle
const fold = () => stn().querySelector('.source-fields-toggle');
const list = () => stn().querySelector('.source-fields');
check('a recording station’s readings start folded away', fold().getAttribute('aria-expanded') === 'false'
  && list().hidden && list().offsetParent === null && !!stn().querySelector('.station-node'));
fold().click();
check('…and open with a click', fold().getAttribute('aria-expanded') === 'true' && !list().hidden && list().offsetParent !== null
  && fold().getAttribute('aria-controls') === list().id);

// pick readings: one save per pause
const puts0 = req(API, 'PUT').length;
cb('humidity').click();
await wait(100);
cb('battout').click();
await until(() => req(API, 'PUT').length > puts0);
await wait(200);
check('two quick ticks save once', req(API, 'PUT').length === puts0 + 1, req(API, 'PUT').length - puts0);
check('the save names the picked readings', lastBody(API)
  === JSON.stringify({devices: {[__MAC__]: {fields: ['tempf', 'tempinf', 'windspeedmph', 'baromrelin', 'battout']}}}), lastBody(API));
await until(() => !DataSources._state().cards.ambient.busy);
check('…and the list stays open through the save', fold().getAttribute('aria-expanded') === 'true' && !list().hidden);

// a poll patches values in place
await until(() => !DataSources._state().cards.ambient.busy);
const station = stn();
window.__values.tempf = 50.5;
await DataSources.refresh();
await wait(50);
check('a new reading updates the value', val('tempf') === '50.5°F', val('tempf'));
fold().click();
await DataSources.refresh();
await wait(50);
check('folded again, it stays folded through a poll', fold().getAttribute('aria-expanded') === 'false' && list().hidden);
fold().click();
check('…without rebuilding the card', station.isConnected && stn() === station);

// a name for the source
card('ambient').querySelector('.source-rename').click();
await until(() => card('ambient').querySelector('.source-name-input'));
await wait(30);
const srcName = card('ambient').querySelector('.source-name-input');
check('the pencil opens a name field, focused', document.activeElement === srcName && srcName.placeholder === 'Ambient Weather');
type(srcName, '  Cabin   station ');
enter(srcName);
await until(() => card('ambient').querySelector('.source-title-row .ret-title'));
check('the source takes the name', card('ambient').querySelector('.ret-title').textContent === 'Cabin station'
  && card('ambient').querySelector('.source-title .hint').textContent === 'Ambient Weather', card('ambient').querySelector('.source-title').textContent);
check('…sent as typed (the server tidies it)', lastBody(API) === JSON.stringify({name: '  Cabin   station '}));

// history
const sel = card('ambient').querySelector('.source-days');
sel.value = '7';
sel.dispatchEvent(new Event('change'));
card('ambient').querySelector('.source-fetch').click();
await until(() => req(API + '/backfill', 'POST').length && card('ambient').querySelector('.source-history-status .meter'));
check('Fetch asks for the days picked', req(API + '/backfill', 'POST')[0].body.days === 7);
check('progress shows while it runs', /Fetching history: 0 of 7 days/.test(card('ambient').querySelector('.source-history-status').textContent)
  && card('ambient').querySelector('.source-fetch').disabled, card('ambient').querySelector('.source-history-status').textContent);
await until(() => card('ambient').querySelector('.source-history-status .callout'), 8000);
check('done: says how much it fetched', /Fetched 7 days of history: 4,032 samples/.test(card('ambient').querySelector('.source-history-status').textContent),
  card('ambient').querySelector('.source-history-status').textContent);
check('…with a toast', /History fetched: 4,032 samples/.test(document.body.textContent));
check('…and Fetch works again', !card('ambient').querySelector('.source-fetch').disabled);

// pause and resume
card('ambient').querySelector('.source-switch').click();
await until(() => req(API, 'PUT').some(r => r.body.enabled === false) && /Paused/.test(card('ambient').querySelector('.source-state').textContent));
check('the switch pauses recording', card('ambient').querySelector('.source-switch').getAttribute('aria-checked') === 'false' && !stn());
card('ambient').querySelector('.source-switch').click();
await until(() => req(API, 'PUT').some(r => r.body.enabled === true) && stn(), 6000);
check('…and resumes it', card('ambient').querySelector('.source-switch').getAttribute('aria-checked') === 'true');

// Rename opens that node's rename field under Nodes
stn().querySelector('.station-rename').click();
await until(() => document.querySelector('#data-body .node-card[data-node="Kalispell"].is-renaming'));
check('Rename opens the node’s rename field under Nodes', document.querySelector('#data-tabs [data-tab="nodes"]').getAttribute('aria-selected') === 'true'
  && !!document.querySelector('#data-body .node-card[data-node="Kalispell"].is-renaming'));
const getsAfterLeave = window.__server.gets;
await wait(1700);
check('leaving the tab stops its polling', window.__server.gets === getsAfterLeave);
document.querySelector('#data-tabs [data-tab="sources"]').click();
await until(() => stn());

// a second source of the same type
const first = card('ambient');
adder('ambient').querySelector('.source-open').click();
await until(() => keyIn(adder('ambient'), 'api_key'));
check('a second form starts empty', keyIn(adder('ambient'), 'application_key').value === '');
type(keyIn(adder('ambient'), 'application_key'), 'app-2');
type(keyIn(adder('ambient'), 'api_key'), 'api-2');
adder('ambient').querySelector('.source-connect').click();
await until(() => card('ambient-2'));
check('a second source gets a card of its own', card('ambient-2').querySelector('.ret-title').textContent === 'Ambient Weather');
const order = Array.from(document.querySelectorAll('#data-body .source-list .source-card')).map(c => c.dataset.source);
check('…after the first', JSON.stringify(order) === JSON.stringify(['ambient', 'ambient-2']), order);
check('…and the first card isn’t rebuilt', card('ambient') === first);

// a blank name goes back to the type's, numbered now that two are unnamed
card('ambient').querySelector('.source-rename').click();
await until(() => card('ambient').querySelector('.source-name-input'));
type(card('ambient').querySelector('.source-name-input'), '');
card('ambient').querySelector('.source-name-save').click();
await until(() => card('ambient').querySelector('.source-title-row'));
const titles = () => ['ambient', 'ambient-2'].map(id => card(id).querySelector('.ret-title').textContent);
check('two unnamed sources of a type are numbered', JSON.stringify(titles()) === JSON.stringify(['Ambient Weather 1', 'Ambient Weather 2']), titles());
check('…the blank sent as a blank', lastBody(API) === JSON.stringify({name: ''}));

const body = document.getElementById('data-body');
check('nothing overflows sideways', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);

// remove it (set up already, it came in folded)
check('a source added elsewhere, already set up, comes in folded', card('ambient-2').classList.contains('is-collapsed'));
card('ambient-2').querySelector('.source-collapse').click();
card('ambient-2').querySelector('.source-forget').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('removing asks first, starting on Cancel', document.activeElement === document.getElementById('confirm-cancel')
  && /Remove Ambient Weather 2/.test(document.getElementById('confirmModal').textContent) && !req('/api/sources/ambient-2', 'DELETE').length);
document.getElementById('confirm-ok').click();
await until(() => !card('ambient-2'));
check('removed: its card goes, the other stays', req('/api/sources/ambient-2', 'DELETE').length === 1 && !!card('ambient')
  && !!card('ambient').querySelector('.station'));
check('…and is the only one again, so not numbered', card('ambient').querySelector('.ret-title').textContent === 'Ambient Weather');
Cockpit.closeModal('dataModal');
"""

TEST_WU = COMMON + r"""
const API = '/api/sources/wunderground';
const wu = () => card('wunderground');
const st = (id) => wu() && wu().querySelector(`.station[data-id="${id}"]`);
const addField = () => wu().querySelector('.source-add-station');

DataManager.open('sources');
await until(() => adder('wunderground'));
adder('wunderground').querySelector('.source-open').click();
await until(() => keyIn(adder('wunderground'), 'api_key'));
const keyEl = keyIn(adder('wunderground'), 'api_key');
const sidEl = keyIn(adder('wunderground'), 'station_id');
check('a password field for the key, a plain one for the station ID', keyEl.type === 'password' && sidEl.type === 'text'
  && /KMTKALIS335/.test(sidEl.placeholder));
const link = adder('wunderground').querySelector('.source-steps a');
check('the steps link to the API keys page', link && link.href === 'https://www.wunderground.com/member/api-keys' && link.target === '_blank');
check('Ambient Weather’s line stays one line', adder('ambient').classList.contains('is-compact'));

// the station ID is required
type(keyEl, 'badkey');
adder('wunderground').querySelector('.source-connect').click();
await wait(40);
check('Connect without a station ID asks for it, without a request', posts().length === 0
  && /station ID too/.test(adder('wunderground').querySelector('.callout.bad').textContent));
type(keyIn(adder('wunderground'), 'station_id'), 'kmtkalis335');
enter(keyIn(adder('wunderground'), 'station_id'));
await until(() => posts().length === 1 && !adder('wunderground').querySelector('.source-connect').disabled);
check('Enter connects with the key and the station', JSON.stringify(posts()[0].body)
  === JSON.stringify({type: 'wunderground', api_key: 'badkey', stations: {kmtkalis335: {}}}), posts()[0].body);
check('a refused key shows the reason', /doesn’t accept that API key/.test(adder('wunderground').querySelector('.callout.bad').textContent));
check('…and keeps what was typed', keyIn(adder('wunderground'), 'api_key').value === 'badkey'
  && keyIn(adder('wunderground'), 'station_id').value === 'kmtkalis335');

// connect
type(keyIn(adder('wunderground'), 'api_key'), 'good-key');
adder('wunderground').querySelector('.source-connect').click();
await until(() => st('KMTKALIS335'), 6000);
check('connected: the station shows', /Lakeside/.test(st('KMTKALIS335').querySelector('.station-name').textContent)
  && st('KMTKALIS335').querySelector('.station-id .hint').textContent === 'WeatherLink · KMTKALIS335',
  st('KMTKALIS335').querySelector('.station-id .hint').textContent);
check('it waits to be set up, named by its ID', st('KMTKALIS335').classList.contains('is-new')
  && st('KMTKALIS335').querySelector('.station-name-input').value === 'KMTKALIS335'
  && /Record 4 readings/.test(st('KMTKALIS335').querySelector('.station-record').textContent));
check('the key never shows again', !/good-key|badkey/.test(document.getElementById('data-body').innerHTML));
st('KMTKALIS335').querySelector('.station-record').click();
await until(() => st('KMTKALIS335') && !st('KMTKALIS335').classList.contains('is-new'));
check('recording the suggested readings, under its ID (no name sent when unchanged)', lastBody(API)
  === JSON.stringify({stations: {KMTKALIS335: {fields: ['temp', 'humidity', 'windSpeed', 'pressure']}}}), lastBody(API));
check('the node and the readings', st('KMTKALIS335').querySelector('.station-node-name').textContent === 'KMTKALIS335'
  && /4 of 5 readings recorded/.test(st('KMTKALIS335').querySelector('.station-node').textContent));

// pick readings
await until(() => !DataSources._state().cards.wunderground.busy);
const puts0 = req(API, 'PUT').length;
check('its readings start folded away', st('KMTKALIS335').querySelector('.source-fields').hidden);
st('KMTKALIS335').querySelector('.source-fields-toggle').click();
st('KMTKALIS335').querySelector('input[data-field="windChill"]').click();
await until(() => req(API, 'PUT').length > puts0);
check('a pick saves under the station', lastBody(API)
  === JSON.stringify({stations: {KMTKALIS335: {fields: ['temp', 'humidity', 'windChill', 'windSpeed', 'pressure']}}}), lastBody(API));

// a second station: refused, then a quiet one
await until(() => !DataSources._state().cards.wunderground.busy && wu().querySelector('.source-add-open'));
wu().querySelector('.source-add-open').click();
await until(() => addField());
await wait(30);
check('Add another station opens a focused field', document.activeElement === addField());
type(addField(), 'KNOPE');
enter(addField());
await until(() => wu().querySelector('.source-add .callout.bad'));
check('a refused station says why and keeps the ID', /KNOPE hasn’t reported/.test(wu().querySelector('.source-add .callout.bad').textContent)
  && addField().value === 'KNOPE');

// a half-typed ID survives another source's card arriving
const field = addField();
type(field, 'KQUIET1');
const wuCard = wu();
window.__addAmbient();
await DataSources.refresh();
await until(() => card('ambient'));
const order = Array.from(document.querySelectorAll('#data-body .source-list .source-card')).map(c => c.dataset.source);
check('another source’s card arrived above', JSON.stringify(order) === JSON.stringify(['ambient', 'wunderground']), order);
check('…and the half-typed ID is still there, focused', addField() === field && field.value === 'KQUIET1' && wu() === wuCard
  && document.activeElement === field);

enter(addField());
await until(() => st('KQUIET1'));
check('the second station waits to be set up, named by its ID', st('KQUIET1').classList.contains('is-new')
  && st('KQUIET1').querySelector('.station-name-input').value === 'KQUIET1');
check('a quiet station says so, and can’t be set up yet', /No report in the last hour/.test(st('KQUIET1').querySelector('.station-seen').textContent)
  && st('KQUIET1').querySelector('.station-seen').classList.contains('is-warn')
  && /hasn’t reported in the last hour/.test(st('KQUIET1').textContent) && st('KQUIET1').querySelector('.station-record').disabled);
check('the station name falls back to its ID', st('KQUIET1').querySelector('.station-name').textContent === 'KQUIET1');
st('KQUIET1').querySelector('.station-remove').click();
await until(() => !st('KQUIET1'));
check('Remove takes it off', lastBody(API) === JSON.stringify({stations: {KQUIET1: null}}) && !!st('KMTKALIS335'));

// how often it checks
const pollIn = () => wu().querySelector('.source-poll-minutes');
check('it says how often it checks, and what that costs', pollIn() && pollIn().value === '2' && pollIn().min === '1'
  && /720 requests a day of the 1,450 Weather Underground allows \(37 in the last 24 hours\)/.test(wu().querySelector('.source-poll').textContent)
  && /Every 1 minute at the fastest with 1 station\./.test(wu().querySelector('.source-poll').textContent)
  && !wu().querySelector('.source-poll-default'), wu().querySelector('.source-poll') && wu().querySelector('.source-poll').textContent);
pollIn().focus();
pollIn().value = '5';
pollIn().dispatchEvent(new Event('input', {bubbles: true}));
pollIn().dispatchEvent(new Event('change', {bubbles: true}));
await until(() => req(API, 'PUT').some(r => r.body.poll_minutes === 5) && pollIn() && pollIn().value === '5' && wu().querySelector('.source-poll-default'));
check('a new period saves itself', lastBody(API) === JSON.stringify({poll_minutes: 5})
  && /288 requests a day/.test(wu().querySelector('.source-poll').textContent)
  && /2 is the default/.test(wu().querySelector('.source-poll').textContent));
pollIn().value = '0';
pollIn().dispatchEvent(new Event('input', {bubbles: true}));
enter(pollIn());
await until(() => wu().querySelector('.source-poll .callout.bad'));
check('too fast is refused, and says why', /at the fastest with 1 station: Weather Underground allows 1,450/.test(wu().querySelector('.source-poll .callout.bad').textContent)
  && pollIn().value === '0');
pollIn().dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true, cancelable: true}));
await until(() => !wu().querySelector('.source-poll .callout.bad'));
check('Escape puts the saved period back', pollIn().value === '5');
wu().querySelector('.source-poll-default').click();
await until(() => !wu().querySelector('.source-poll-default'));
check('Default goes back to the default', lastBody(API) === JSON.stringify({poll_minutes: null}) && pollIn().value === '2');

// history
check('history explains its pace', /one request per day/.test(wu().querySelector('.source-history').textContent));
wu().querySelector('.source-fetch').click();
await until(() => req(API + '/backfill', 'POST').length);
check('Fetch asks for 30 days by default', req(API + '/backfill', 'POST')[0].body.days === 30);
await until(() => wu().querySelector('.source-history-status .callout'), 8000);
check('done: says how much it fetched', /Fetched 30 days of history: 8,640 samples/.test(wu().querySelector('.source-history-status').textContent),
  wu().querySelector('.source-history-status').textContent);

// change the key: no station field once one is saved
wu().querySelector('.source-change-keys').click();
await until(() => keyIn(wu(), 'api_key'));
check('Change key shows only the key', !keyIn(wu(), 'station_id')
  && /Saved/.test(keyIn(wu(), 'api_key').placeholder) && /Save key/.test(wu().querySelector('.source-connect').textContent));
wu().querySelector('.source-cancel').click();
await until(() => st('KMTKALIS335'));
check('Cancel goes back to the station', !keyIn(wu(), 'api_key'));

const body = document.getElementById('data-body');
check('nothing overflows sideways', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);

// remove the source
wu().querySelector('.source-forget').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('removing asks first', /Remove Weather Underground/.test(document.getElementById('confirmModal').textContent));
document.getElementById('confirm-ok').click();
await until(() => !wu());
check('removed: its card goes, Connect is back', req(API, 'DELETE').length === 1 && adder('wunderground').classList.contains('is-compact')
  && !!card('ambient'));
Cockpit.closeModal('dataModal');
"""


def _render(tmp_path, test=TEST):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('charts.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost')
    stub = (STUB.replace('__MAC__', json.dumps(MAC)).replace('__FIELDS__', json.dumps(FIELDS))
            .replace('__WU_FIELDS__', json.dumps(WU_FIELDS)))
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


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 600])
def test_wunderground_source(tmp_path, width):
    _assert_all(_run(_render(tmp_path, TEST_WU), width, 1600))


TEST_FC = COMMON + r"""
const pcard = (id) => document.querySelector(`#data-body .place-list .forecast-card[data-place="${id}"]`);
const addRow = () => adder('forecast');
const field = (root, cls) => root.querySelector(`.forecast-form .${cls}`);
const choice = (root, v) => root.querySelector(`.forecast-form input[type="radio"][value="${v}"]`);
const shown = (el) => !!el && el.offsetParent !== null;
const pickSeries = (root, id) => { const s = field(root, 'forecast-series'); s.value = id; s.dispatchEvent(new Event('change', {bubbles: true})); };
const POST = () => req('/api/places', 'POST');
const OUT = 'kalispell_pws_outdoor_temperature';

DataManager.open('sources');
await until(() => addRow());
check('no place yet: a line with Add a place, after the sources’', addRow().classList.contains('is-compact') && !!addRow().querySelector('.forecast-open')
  && !addRow().querySelector('input') && addRow() === document.querySelector('#data-body .source-add-types').lastElementChild
  && !document.querySelector('.place-list .source-card'));
addRow().querySelector('.forecast-open').click();
await until(() => field(addRow(), 'forecast-series'));
check('Add a place: a form named Home, on a station’s outdoor temperature', document.activeElement === field(addRow(), 'place-name')
  && field(addRow(), 'place-name').value === 'Home' && field(addRow(), 'forecast-series').value === OUT);
check('…offering where the station is, chosen', shown(choice(addRow(), 'station')) && choice(addRow(), 'station').checked
  && !shown(field(addRow(), 'forecast-lat')) && /about 10 km/.test(addRow().textContent));
pickSeries(addRow(), 'shop_temp');
check('a series of no station: a town or coordinates', !shown(choice(addRow(), 'station')) && !shown(choice(addRow(), 'typed'))
  && shown(field(addRow(), 'forecast-lat')) && shown(field(addRow(), 'place-q')));
type(field(addRow(), 'forecast-lat'), 'abc');
field(addRow(), 'forecast-save').click();
await wait(100);
check('not numbers: said so, nothing sent', /latitude and longitude as numbers/.test(addRow().textContent) && !POST().length);
type(field(addRow(), 'forecast-lat'), '95');
type(field(addRow(), 'forecast-lon'), '-105.2');
enter(field(addRow(), 'forecast-lon'));
await until(() => POST().length && /between/.test(addRow().textContent));
check('the server’s refusal shows in the form, what was typed kept', /Latitude must be between/.test(addRow().textContent)
  && field(addRow(), 'forecast-lat').value === '95'
  && JSON.stringify(POST()[0].body) === JSON.stringify({name: 'Home', series: 'shop_temp', latitude: 95, longitude: -105.2}), POST()[0].body);
pickSeries(addRow(), OUT);
choice(addRow(), 'station').click();
field(addRow(), 'forecast-save').click();
await until(() => pcard('p2') && pcard('p2').querySelector('.forecast-kv'));
check('saved from the station: only that it is, never a place', JSON.stringify(POST()[1].body) === JSON.stringify({name: 'Home', series: OUT, from_station: true}), POST()[1].body);
const home = () => pcard('p2');
const text = (el) => el.textContent;
check('its card, open: its name, the place to a tenth, the outside', home().querySelector('.ret-title').textContent === 'Home'
  && /39\.7° N, 105\.2° W \(the station’s/.test(text(home())) && /Kalispell PWS Outdoor Temperature/.test(text(home())), text(home()));
check('…and the form a line again, to add another', addRow().classList.contains('is-compact') && !addRow().querySelector('input')
  && document.querySelector('.source-add-title').textContent === 'Add a source or a place');
await until(() => home().querySelector('.forecast-lead'), 15000);
const leads = Array.from(home().querySelectorAll('.forecast-lead')).map(l => l.textContent);
check('live: how far ahead, from what, the runs', /Live/.test(home().querySelector('.source-state').textContent)
  && /15 days ahead/.test(text(home())) && /51 runs of ECMWF’s ensemble/.test(text(home())) && /National Blend of Models, carried on/.test(text(home())), text(home()));
check('…and how far off it has been, a day to a week ahead', leads.length === 7 && leads[0] === '1 day±3.3' && leads[6] === '7 days±5.1'
  && /How far off it has been at Kalispell PWS/.test(text(home())), leads);
home().querySelector('.forecast-switch').click();
await until(() => lastBody('/api/places/p2') === '{"enabled":false}' && home().querySelector('.forecast-switch').getAttribute('aria-checked') === 'false');
check('paused with its switch', /Paused/.test(text(home())) && home().querySelector('.forecast-switch').getAttribute('aria-checked') === 'false');
home().querySelector('.forecast-change').click();
await until(() => field(home(), 'forecast-series'));
check('Change opens the form as saved', field(home(), 'place-name').value === 'Home' && field(home(), 'forecast-series').value === OUT && choice(home(), 'station').checked);
field(home(), 'forecast-cancel').click();
await until(() => home().querySelector('.forecast-kv'));

// a second place, found by its town, with no thermometer
addRow().querySelector('.forecast-open').click();
await until(() => field(addRow(), 'forecast-series'));
check('a second one: no name yet, and not the outside another place has', field(addRow(), 'place-name').value === ''
  && field(addRow(), 'forecast-series').value === '' && Array.from(field(addRow(), 'forecast-series').options).map(o => o.value).join() === ',shop_temp');
type(field(addRow(), 'place-q'), 'nowhere');
enter(field(addRow(), 'place-q'));
await until(() => /No place called “nowhere”/.test(text(addRow())));
check('a town that isn’t found says so', /No place called “nowhere” found/.test(text(addRow())) && POST().length === 2);
type(field(addRow(), 'place-q'), 'golden');
field(addRow(), 'place-find').click();
await until(() => addRow().querySelectorAll('.place-hit').length);
const hits = Array.from(addRow().querySelectorAll('.place-hit'));
check('towns by that name, told apart', hits.map(b => b.textContent).join('|') === 'Golden, Colorado, United States|Golden, British Columbia, Canada', hits.map(b => b.textContent));
await DataSources.refresh();
await wait(50);
check('a poll leaves the form alone', field(addRow(), 'place-q').value === 'golden' && addRow().querySelectorAll('.place-hit').length === 2);
hits[0].click();
check('picking one fills in where it is, and the name', field(addRow(), 'forecast-lat').value === '39.8' && field(addRow(), 'forecast-lon').value === '-105.2'
  && field(addRow(), 'place-name').value === 'Golden' && !addRow().querySelector('.place-hit'));
type(field(addRow(), 'place-name'), 'home');
field(addRow(), 'forecast-save').click();
await until(() => /already a place called/.test(text(addRow())));
check('a name that’s taken is refused, the rest kept', field(addRow(), 'forecast-lat').value === '39.8' && field(addRow(), 'place-name').value === 'home');
type(field(addRow(), 'place-name'), 'Cabin');
const body = document.getElementById('data-body');
check('nothing overflows sideways, the form open', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);
field(addRow(), 'forecast-save').click();
await until(() => pcard('p4') && pcard('p4').querySelector('.forecast-kv'));
check('saved with no thermometer', JSON.stringify(POST()[3].body) === JSON.stringify({name: 'Cabin', series: null, latitude: 39.8, longitude: -105.2}), POST()[3].body);
await until(() => pcard('p4').querySelector('.forecast-lead'), 15000);
check('its card says so, and what its misses are against', /No thermometer there/.test(text(pcard('p4')))
  && /against what it said on the day itself/.test(text(pcard('p4'))) && !/How far off it has been at/.test(text(pcard('p4'))), text(pcard('p4')));
check('the first is as it was', home().querySelector('.ret-title').textContent === 'Home' && home().querySelector('.forecast-switch').getAttribute('aria-checked') === 'false');
check('nothing overflows sideways', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);

const confirming = () => document.getElementById('confirmModal').textContent;
window.Analysis.using = (name, value) => (name === 'place' && value === 'p4' ? 2 : 0);
pcard('p4').querySelector('.forecast-remove').click();
await until(() => Cockpit.isModalOpen('confirmModal'));
await wait(60);
check('removing asks first, saying what it stops', /Remove the forecast for Cabin/.test(confirming())
  && /2 predictions on your charts are for Cabin: they stop until you pick another place/.test(confirming()) && !req('/api/places/p4', 'DELETE').length, confirming());
document.getElementById('confirm-ok').click();
await until(() => !pcard('p4'));
check('removed, the other one stays', req('/api/places/p4', 'DELETE').length === 1 && !!home() && document.querySelectorAll('.place-list .source-card').length === 1);
window.__fc.max = 1;
await DataSources.refresh();
await wait(50);
check('no more than the server takes', !addRow());
Cockpit.closeModal('dataModal');
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 600])
def test_weather_places(tmp_path, width):
    _assert_all(_run(_render(tmp_path, TEST_FC), width, 1600))


TEST_FOLD = COMMON + r"""
// a source and a place already set up, as on any later visit
window.__addAmbient();
window.__fc.places = [{id: 'first', name: 'Home', polled: true, enabled: true, place: 'station', latitude: 39.7, longitude: -105.2, series: 'kalispell_pws_outdoor_temperature'}];
const fcard = () => document.querySelector('#data-body .place-list .forecast-card');
const fold = (el) => el.querySelector(':scope > .source-head > .source-collapse');
const height = (el) => el.getBoundingClientRect().height;
DataManager.open('sources');
await until(() => card('ambient') && fcard() && fcard().classList.contains('is-collapsed'));
const row = adder('ambient');
check('a set-up source starts folded to one line', card('ambient').classList.contains('is-collapsed') && !card('ambient').querySelector('.station')
  && fold(card('ambient')).getAttribute('aria-expanded') === 'false');
check('…as thin as an "Add a source" row', Math.abs(height(card('ambient')) - height(row)) <= 1, [height(card('ambient')), height(row)]);
check('…with what it records, its state and its switch', card('ambient').querySelector('.source-title .hint').textContent === 'Kalispell PWS · 1 of 6 readings'
  && /Live/.test(card('ambient').querySelector('.source-state').textContent) && !!card('ambient').querySelector('.source-switch'),
  card('ambient').querySelector('.source-title .hint').textContent);
check('a place too', fcard().classList.contains('is-collapsed') && !fcard().querySelector('.forecast-kv')
  && Math.abs(height(fcard()) - height(row)) <= 1
  && fcard().querySelector('.source-title .hint').textContent === 'Weather forecast · checked against Kalispell PWS Outdoor Temperature · ±3.3 °F a day ahead',
  [height(fcard()), fcard().querySelector('.source-title .hint').textContent]);
const body = document.getElementById('data-body');
check('nothing overflows sideways', body.scrollWidth <= body.clientWidth + 1, [body.scrollWidth, body.clientWidth]);

fold(card('ambient')).click();
await wait(50);
check('the chevron opens it, keeping the focus', !card('ambient').classList.contains('is-collapsed') && !!card('ambient').querySelector('.station')
  && fold(card('ambient')).getAttribute('aria-expanded') === 'true' && document.activeElement === fold(card('ambient')));
check('…its readings folded inside it still', card('ambient').querySelector('.source-fields').hidden);
card('ambient').querySelector('.source-fields-toggle').click();
check('…and opening them too', !card('ambient').querySelector('.source-fields').hidden);
await DataSources.refresh();
await wait(50);
check('both stay open through a poll', !card('ambient').classList.contains('is-collapsed') && !card('ambient').querySelector('.source-fields').hidden);
card('ambient').querySelector('.source-head .source-title .hint').click();
await wait(50);
check('a click on the head folds it', card('ambient').classList.contains('is-collapsed'));
card('ambient').querySelector('.source-switch').click();
await until(() => lastBody('/api/sources/ambient') === '{"enabled":false}' && !DataSources._state().cards.ambient.busy);
await wait(50);
check('its switch pauses it without opening it', card('ambient').classList.contains('is-collapsed')
  && card('ambient').querySelector('.source-title .hint').textContent === 'Paused');
card('ambient').querySelector('.source-rename').click();
await wait(50);
check('the pencil renames it in place', !!card('ambient').querySelector('.source-name-input') && card('ambient').classList.contains('is-collapsed'));
Cockpit.closeModal('dataModal');
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1280, 600])
def test_cards_fold(tmp_path, width):
    _assert_all(_run(_render(tmp_path, TEST_FOLD), width, 1600))
