/**
 * Charts → Data → Sources (window.DataSources): weather-station services
 * whose readings are recorded as series. One card per source in SOURCES:
 * Ambient Weather Network (/api/sources/ambient) and Weather Underground
 * (/api/sources/wunderground), both served by timeseries/source_routes.py.
 *
 * data-manager.js owns the dialog and its tabs: it calls render(el) when the
 * Sources tab shows (again: a refetch) and stop() when it hides or the dialog
 * closes. Each source has its own state, card and poll (10 s; 1.5 s while
 * its history job runs). A poll that changes only values (a new reading, a
 * history job's progress) patches them in place; a card is rebuilt only when
 * its own structure changes, so a poll never wipes a half-typed key, in its
 * card or the other. A source that isn't connected is one line with a
 * Connect button until it's clicked. The keys never come back from the
 * server: it only says whether each is set.
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const POLL_MS = 10000;
    const POLL_FAST_MS = 1500;
    const DAY_CHOICES = [[1, '1 day'], [7, '7 days'], [30, '30 days'], [90, '90 days'], [365, '1 year']];
    const GROUP_ORDER = ['Outdoor', 'Indoor', 'Wind', 'Rain', 'Pressure', 'Sun', 'Air quality', 'Lightning',
        'Extra sensors', 'Soil', 'Leak', 'Battery'];
    const TIGHT_UNITS = new Set(['°F', '°', '%']);

    const SOURCES = [
        {
            key: 'ambient', prefix: 'awn', api: '/api/sources/ambient', icon: 'cloud-sun',
            title: 'Ambient Weather Network',
            sub: 'A weather station’s readings, every minute, from ambientweather.net.',
            site: 'ambientweather.net',
            keyFields: [['application_key', 'Application key'], ['api_key', 'API key']],
            picks: 'devices',
            steps: (link) => [
                h('li', 'Sign in to ', link('your ambientweather.net account page'), '.'),
                h('li', { text: 'Under API Keys, create an API key, and an Application key (any description will do).' }),
                h('li', { text: 'Paste both here. They stay on this server; only the readings reach your browser.' })],
            historyHint: 'Ambient Weather keeps your station’s past readings (5-minute steps, 30-minute for older ones). Fetching again is harmless: nothing is doubled. A year takes a few minutes.',
        },
        {
            key: 'wunderground', prefix: 'wu', api: '/api/sources/wunderground', icon: 'cloud',
            title: 'Weather Underground',
            sub: 'Your own station’s readings from wunderground.com, every couple of minutes.',
            site: 'wunderground.com',
            keyFields: [['api_key', 'API key']],
            stationField: true,
            picks: 'stations',
            steps: (link) => [
                h('li', 'Sign in to wunderground.com and open ', link('your API keys page'), '; generate a key if there isn’t one. Keys are for members whose station uploads to Weather Underground.'),
                h('li', { text: 'Your station ID is on your station’s page and under My Devices (e.g. KMTKALIS335).' }),
                h('li', { text: 'Enter both here. The key stays on this server; only the readings reach your browser.' })],
            historyHint: 'Weather Underground keeps your station’s past readings at its own interval (usually 5 minutes), one request per day. Fetching again is harmless: nothing is doubled. A year takes about 15 minutes.',
        },
    ];

    let host = null;       // the element drawn into (#data-body) while the tab shows
    const state = {};      // source key -> its state
    SOURCES.forEach(src => {
        state[src.key] = {
            src, el: null, st: null, editing: false, draft: {}, busy: null, formError: null,
            adding: false, addDraft: '', addError: null, days: 30, timer: null, seq: 0, sig: '',
            patchers: [], saveTimer: null, wasRunning: false,
        };
    });
    const all = () => SOURCES.map(src => state[src.key]);

    const send = (method, url, body) => C.fetchJSON(url, {
        method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body || {}),
    }, 30000);

    // ------------------------------------------------------------ format
    function fmtValue(f) {
        if (f.value === null || f.value === undefined) return '—';
        const v = Number.isInteger(f.value) ? String(f.value) : String(Math.round(f.value * 100) / 100);
        if (!f.units) return v;
        return TIGHT_UNITS.has(f.units) ? `${v}${f.units}` : `${v} ${f.units}`;
    }
    const ago = (t) => (t ? C.formatAgo(t * 1000) : 'never');
    const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`;

    // ------------------------------------------------------------ lifecycle
    function render(el) {
        if (host === el && el.querySelector('.source-slot')) {
            refresh();               // shown again / the dialog's refresh button
            return;
        }
        host = el;
        C.clear(el).append(h('p.data-intro', { text: 'Readings from weather-station services, recorded as series like any sensor’s: chart them, use them in formulas and alerts, and rename or merge the node under Nodes.' }));
        all().forEach(s => {
            s.el = h('div.source-slot', { dataset: { source: s.src.key } });
            s.sig = '';
            el.appendChild(s.el);
            if (s.st) draw(s, true);
            else s.el.appendChild(h('div.skeleton', { style: { height: '72px' } }));
        });
        refresh();
    }

    function stop() {
        host = null;
        all().forEach(s => { s.seq++; clearTimeout(s.timer); });
    }

    function refresh() {
        return Promise.all(all().map(refreshOne));
    }

    async function refreshOne(s) {
        const my = ++s.seq;
        clearTimeout(s.timer);
        try {
            const st = await C.fetchJSON(s.src.api, { cache: 'no-store' }, 15000);
            if (my !== s.seq || !host) return;
            // a pick or a switch on its way would be undone by this, then redone
            if (!s.busy && !s.saveTimer) {
                s.st = st;
                draw(s);
            }
        } catch (e) {
            if (my !== s.seq || !host) return;
            if (!s.st) {
                C.clear(s.el).appendChild(h('div.callout.bad', icon('alert-triangle'),
                    h('span', { text: `Couldn’t load ${s.src.title}: ${e.message}` })));
            }
        }
        if (host && my === s.seq) schedule(s);
    }

    function schedule(s, ms) {
        clearTimeout(s.timer);
        const running = s.st && s.st.backfill && s.st.backfill.running;
        s.timer = setTimeout(() => refreshOne(s), ms || (running ? POLL_FAST_MS : POLL_MS));
    }

    // ------------------------------------------------------------ draw
    function signature(s) {
        const st = s.st;
        return JSON.stringify([
            st.configured, st.enabled, st.state === 'connecting', st.state === 'error' && st.error ? st.error.message : '',
            st.config_error, s.editing, s.busy, s.formError, s.adding, s.addError, (st.stations || []).length,
            (st.devices || []).map(d => [d.id, d.node, d.name, d.location, d.software, !!d.missing,
                d.fields.map(f => f.key + (f.recording ? '+' : '-'))]),
            st.backfill ? [st.backfill.running, st.backfill.error, st.backfill.finished_at] : null,
        ]);
    }

    function draw(s, force) {
        if (!host || !s.st || !s.el) return;
        noticeHistoryEnd(s);
        const sig = signature(s);
        if (!force && sig === s.sig) {
            s.patchers.forEach(p => p());
            return;
        }
        s.sig = sig;
        s.patchers = [];
        C.clear(s.el).appendChild(card(s));
    }

    function noticeHistoryEnd(s) {
        const b = s.st.backfill;
        const running = !!(b && b.running);
        if (s.wasRunning && !running && b) {
            if (b.error) C.toast(`${s.src.title} history: ${b.error}`, 'error', 8000);
            else C.toast(`History fetched: ${plural(b.samples, 'sample', 'samples')}`, 'success', 5000);
        }
        s.wasRunning = running;
    }

    function callout(tone, iconName, ...children) {
        return h(`div.callout.${tone}`, icon(iconName), h('span', ...children));
    }

    function statusChip(s) {
        const chip = h('span.chip.source-state');
        const set = () => {
            const st = s.st;
            const m = st.state;
            const label = m === 'ok' ? 'Live' : m === 'connecting' ? 'Connecting…' : m === 'error' ? 'Not working'
                : st.configured ? 'Paused' : 'Not connected';
            const tone = m === 'ok' ? 'ok' : m === 'error' ? 'bad' : m === 'connecting' ? 'info' : '';
            chip.className = `chip source-state ${tone}`;
            chip.title = st.last_ok ? `Last answered ${ago(st.last_ok)}` : '';
            C.clear(chip).append(h('span', { class: `dot ${tone} ${m === 'ok' || m === 'connecting' ? 'live' : ''}` }), label);
        };
        set();
        s.patchers.push(set);
        return chip;
    }

    function card(s) {
        const { src, st } = s;
        const compact = !st.configured && !s.editing && !st.config_error;
        const sw = st.configured ? h('button.switch.source-switch', {
            type: 'button', role: 'switch', 'aria-checked': st.enabled ? 'true' : 'false',
            'aria-label': `Record ${src.title} readings`, title: st.enabled ? 'Recording' : 'Paused',
            disabled: !!s.busy, onclick: () => setEnabled(s, !st.enabled),
        }) : null;
        const head = h('div.ret-head.source-head',
            h('span.icon-chip.accent', icon(src.icon)),
            h('div.source-title',
                h('div.ret-title', { text: src.title }),
                h('div.hint', { text: src.sub })),
            h('span.spacer'), statusChip(s), sw,
            compact ? h('button.btn.btn-sm.source-open', { type: 'button', onclick: () => openKeys(s) }, icon('plus'), 'Connect') : null);
        const parts = [head];
        const box = (...children) => h('section.ret-section.source-card', { class: compact ? 'is-compact' : '', dataset: { source: src.key } }, ...children);
        if (st.config_error) parts.push(callout('bad', 'alert-circle', st.config_error));
        if (compact) return box(...parts);
        if (!st.configured || s.editing) {
            parts.push(keysForm(s));
            return box(...parts);
        }
        if (st.state === 'error' && st.error) {
            parts.push(callout('bad', 'alert-circle', h('b', { text: st.error.message }), ' ',
                h('span.subtle', { text: `Tried ${ago(st.error.at)}; trying again ${/Key|key/.test(st.error.code || '') || st.error.code === 'forbidden' ? 'when the key changes' : 'shortly'}.` })));
        }
        if (!st.enabled) {
            parts.push(h('p.hint.source-paused', { text: 'Paused: nothing is being recorded. Turn it back on to carry on; the gap can be filled in from history.' }));
        } else if (!st.devices.length) {
            parts.push(st.state === 'connecting'
                ? h('div.source-waiting', icon('refresh', 'spin'), 'Looking for your station…')
                : h('p.hint', { text: 'No stations on this account yet. Once yours is uploading, it shows up here.' }));
        }
        (st.devices || []).forEach(d => parts.push(station(s, d)));
        if (src.stationField && st.enabled) parts.push(addStation(s));
        if (st.enabled && st.devices.length) parts.push(history(s));
        parts.push(h('div.source-foot',
            h('button.btn.btn-ghost.btn-sm.source-change-keys', { type: 'button', onclick: () => openKeys(s) }, icon('pencil'), src.keyFields.length > 1 ? 'Change keys' : 'Change key'),
            h('a.btn.btn-ghost.btn-sm', { href: st.account_url, target: '_blank', rel: 'noopener noreferrer' }, icon('external'), src.site),
            h('span.spacer'),
            h('button.btn.btn-ghost.btn-sm.source-forget', { type: 'button', disabled: !!s.busy, onclick: () => forget(s) }, icon('trash'), 'Disconnect')));
        return box(...parts);
    }

    // ------------------------------------------------------------ keys
    function keysForm(s) {
        const { src, st } = s;
        const saved = st.keys || {};
        const input = (name, label, opts) => {
            opts = opts || {};
            const el = h('input.input.mono', {
                type: opts.plain ? 'text' : 'password', autocomplete: opts.plain ? 'off' : 'new-password',
                spellcheck: 'false', autocapitalize: opts.plain ? 'characters' : 'off', maxlength: opts.plain ? '24' : '200',
                id: `${src.prefix}-${name.replace(/_/g, '-')}`, 'aria-label': label,
                placeholder: opts.placeholder || (saved[name] ? 'Saved; leave blank to keep it' : 'Paste it here'),
            });
            el.value = s.draft[name] || '';
            el.addEventListener('input', () => { s.draft[name] = el.value; });
            el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); connect(s); } });
            return h('label.field', h('span.field-label', { text: label }), el);
        };
        const link = (text) => h('a', { href: st.account_url, target: '_blank', rel: 'noopener noreferrer', text });
        const working = s.busy === 'connect';
        const needsStation = src.stationField && !(st.stations || []).length;
        if (needsStation && s.draft.station_id === undefined) s.draft.station_id = '';
        return h('div.source-keys',
            s.editing && st.configured ? null : h('ol.source-steps', ...src.steps(link)),
            h('div.source-key-fields',
                ...src.keyFields.map(([name, label]) => input(name, label)),
                needsStation ? input('station_id', 'Station ID', { plain: true, placeholder: 'e.g. KMTKALIS335' }) : null),
            s.formError ? callout('bad', 'alert-circle', s.formError) : null,
            h('div.field-inline.source-key-actions',
                h('button.btn.btn-primary.source-connect', { type: 'button', disabled: !!s.busy, onclick: () => connect(s) },
                    icon(working ? 'refresh' : 'check', working ? 'spin' : ''), working ? 'Checking…' : st.configured ? (src.keyFields.length > 1 ? 'Save keys' : 'Save key') : 'Connect'),
                h('button.btn.btn-ghost.source-cancel', { type: 'button', disabled: !!s.busy, onclick: () => closeKeys(s) }, 'Cancel')));
    }

    function openKeys(s) {
        s.editing = true;
        s.formError = null;
        draw(s, true);
        const first = s.el && s.el.querySelector('input');
        if (first) first.focus();
    }

    function closeKeys(s) {
        s.editing = false;
        s.formError = null;
        s.draft = {};
        draw(s, true);
    }

    async function connect(s) {
        if (s.busy) return;
        const { src, st } = s;
        const vals = {};
        src.keyFields.forEach(([name]) => { vals[name] = (s.draft[name] || '').trim(); });
        const any = Object.values(vals).some(Boolean);
        const needsStation = src.stationField && !(st.stations || []).length;
        const station = (s.draft.station_id || '').trim();
        if (st.configured && !any) { closeKeys(s); return; }
        if (!st.configured && (!Object.values(vals).every(Boolean) && !(src.stationField && st.keys && st.keys.api_key))) {
            s.formError = src.keyFields.length > 1 ? 'Paste both keys: the Application key and the API key.' : 'Paste your API key.';
            draw(s, true);
            return;
        }
        if (needsStation && !station) {
            s.formError = 'Enter your station ID too: the key is checked against it.';
            draw(s, true);
            return;
        }
        const body = Object.assign({}, vals);
        if (needsStation) body.stations = { [station]: {} };
        s.busy = 'connect';
        s.formError = null;
        draw(s, true);
        try {
            s.st = await send('PUT', src.api, body);
            s.draft = {};
            s.editing = false;
            C.toast(`${src.title} connected`, 'success', 3500);
        } catch (e) {
            s.formError = e.message;
        }
        s.busy = null;
        draw(s, true);
        if (host) schedule(s, 1500);    // the first poll runs as soon as the keys are saved
    }

    async function setEnabled(s, on) {
        if (s.busy) return;
        s.busy = 'toggle';
        s.st.enabled = on;
        draw(s, true);
        try {
            s.st = await send('PUT', s.src.api, { enabled: on });
        } catch (e) {
            s.st.enabled = !on;
            C.toast(e.message, 'error', 6000);
        }
        s.busy = null;
        draw(s, true);
        if (host && on) schedule(s, 1500);
    }

    async function forget(s) {
        if (s.busy) return;
        const ok = await C.confirm({
            title: `Disconnect ${s.src.title}?`,
            body: `The ${s.src.keyFields.length > 1 ? 'keys are' : 'key is'} deleted from this server and recording stops. The readings already recorded stay; delete the node under Nodes to remove them.`,
            confirmLabel: 'Disconnect', tone: 'bad', icon: 'trash',
        });
        if (!ok) return;
        s.busy = 'forget';
        draw(s, true);
        try {
            s.st = await send('PUT', s.src.api, { forget: true });
            s.draft = {};
            s.editing = false;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        s.busy = null;
        draw(s, true);
    }

    // ------------------------------------------------------------ a station
    function station(s, d) {
        const groups = {};
        d.fields.forEach(f => { (groups[f.group] = groups[f.group] || []).push(f); });
        const seen = h('span.station-seen.subtle');
        const count = h('span.subtle');
        const current = () => (s.st.devices || []).find(x => x.id === d.id) || d;
        const patch = () => {
            const cur = current();
            seen.textContent = cur.missing ? 'No report in the last hour'
                : cur.last_reading ? `Last reading ${ago(cur.last_reading)}` : 'No reading yet';
            seen.classList.toggle('is-warn', !!cur.missing);
            count.textContent = cur.fields.length ? `${cur.recording} of ${cur.fields.length} readings recorded` : 'no readings yet';
        };
        patch();
        s.patchers.push(patch);
        const custom = d.fields.some(f => f.recording !== f.default);
        const list = h('div.source-fields');
        GROUP_ORDER.concat(Object.keys(groups).filter(g => !GROUP_ORDER.includes(g))).forEach(g => {
            if (!groups[g]) return;
            list.appendChild(h('div.source-group', h('div.source-group-title', { text: g }),
                ...groups[g].map(f => fieldRow(s, d, f))));
        });
        const remove = s.src.stationField ? h('button.btn.btn-ghost.btn-sm.station-remove', {
            type: 'button', disabled: !!s.busy, title: 'Stop recording this station (what’s recorded stays)',
            onclick: () => removeStation(s, d.id),
        }, icon('x'), 'Remove') : null;
        return h('div.station', { dataset: { id: d.id } },
            h('div.station-head',
                h('div.station-id',
                    h('div.station-name', { text: d.name || d.id || 'Weather station' }),
                    h('div.hint.tnum', { text: [d.location, d.software, d.name ? d.id : null].filter(Boolean).join(' · ') })),
                seen),
            h('div.station-node',
                icon('radio'),
                h('span.station-node-text', 'On charts as ', h('b.station-node-name', { text: d.node }), ' · ', count),
                h('span.station-node-actions',
                    h('button.btn.btn-ghost.btn-sm', {
                        type: 'button', title: 'Rename this node (its series follow)',
                        onclick: () => window.DataManager && window.DataManager.tab('nodes'),
                    }, icon('pencil'), 'Rename'),
                    remove)),
            d.fields.length ? h('div.source-fields-head',
                h('span.field-label', { text: 'Readings to record' }),
                h('span.hint', { text: 'Unticking one stops recording it; what’s recorded stays.' }),
                h('span.spacer'),
                custom ? h('button.btn.btn-ghost.btn-sm.source-defaults', { type: 'button', disabled: !!s.busy, onclick: () => saveFields(s, d.id, null) }, icon('rotate-ccw'), 'Defaults') : null) : null,
            d.fields.length ? list : h('p.hint.station-waiting', { text: d.missing
                ? 'It hasn’t reported in the last hour. Its readings show here once it does.'
                : 'Waiting for its first reading…' }));
    }

    function fieldRow(s, d, f) {
        const cb = h('input', { type: 'checkbox', dataset: { field: f.key } });
        cb.checked = f.recording;
        cb.addEventListener('change', () => {
            f.recording = cb.checked;                      // optimistic: polls hold off until it's saved
            clearTimeout(s.saveTimer);
            s.saveTimer = setTimeout(() => saveFields(s, d.id, d.fields.filter(x => x.recording).map(x => x.key)), 450);
        });
        const val = h('span.source-val.tnum');
        const patch = () => {
            const cur = (((s.st.devices || []).find(x => x.id === d.id) || d).fields.find(x => x.key === f.key)) || f;
            const text = fmtValue(cur);
            if (val.textContent !== text) val.textContent = text;
        };
        patch();
        s.patchers.push(patch);
        return h('label.source-field', { title: [f.description, f.series_id].filter(Boolean).join('\n') },
            cb, h('span.source-field-name', { text: f.label }), val);
    }

    async function saveFields(s, id, fields) {
        clearTimeout(s.saveTimer);
        s.saveTimer = null;
        s.busy = 'fields';
        try {
            s.st = await send('PUT', s.src.api, { [s.src.picks]: { [id]: { fields } } });
        } catch (e) {
            C.toast(e.message, 'error', 6000);
            s.busy = null;
            s.sig = '';
            refreshOne(s);
            return;
        }
        s.busy = null;
        draw(s, fields === null);
    }

    // ------------------------------------------------------------ stations (Weather Underground)
    function addStation(s) {
        const st = s.st;
        if ((st.stations || []).length >= (st.max_stations || 4)) return null;
        if (!s.adding) {
            return h('div.source-add', h('button.btn.btn-ghost.btn-sm.source-add-open', {
                type: 'button', disabled: !!s.busy, onclick: () => { s.adding = true; s.addError = null; draw(s, true); const i = s.el.querySelector('#wu-add-station'); if (i) i.focus(); },
            }, icon('plus'), 'Add another station'));
        }
        const input = h('input.input.mono', {
            id: 'wu-add-station', type: 'text', placeholder: 'Station ID, e.g. KMTKALIS335', maxlength: '24',
            autocomplete: 'off', spellcheck: 'false', autocapitalize: 'characters', 'aria-label': 'Station ID',
        });
        input.value = s.addDraft;
        input.addEventListener('input', () => { s.addDraft = input.value; });
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); saveStation(s); }
            if (e.key === 'Escape') { e.stopPropagation(); s.adding = false; s.addDraft = ''; draw(s, true); }
        });
        const working = s.busy === 'add';
        return h('div.source-add',
            h('div.field-inline',
                input,
                h('button.btn.source-add-save', { type: 'button', disabled: !!s.busy, onclick: () => saveStation(s) },
                    icon(working ? 'refresh' : 'plus', working ? 'spin' : ''), working ? 'Checking…' : 'Add'),
                h('button.btn.btn-ghost', { type: 'button', disabled: !!s.busy, onclick: () => { s.adding = false; s.addDraft = ''; s.addError = null; draw(s, true); } }, 'Cancel')),
            s.addError ? callout('bad', 'alert-circle', s.addError) : null);
    }

    async function saveStation(s) {
        const id = s.addDraft.trim();
        if (!id || s.busy) return;
        s.busy = 'add';
        s.addError = null;
        draw(s, true);
        try {
            s.st = await send('PUT', s.src.api, { stations: { [id]: {} } });
            s.adding = false;
            s.addDraft = '';
        } catch (e) {
            s.addError = e.message;
        }
        s.busy = null;
        draw(s, true);
        if (host && !s.addError) schedule(s, 1500);
    }

    async function removeStation(s, id) {
        if (s.busy) return;
        s.busy = 'remove';
        draw(s, true);
        try {
            s.st = await send('PUT', s.src.api, { stations: { [id]: null } });
            C.toast(`Stopped recording ${id}`, 'info', 3500);
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        s.busy = null;
        draw(s, true);
    }

    // ------------------------------------------------------------ history
    function history(s) {
        const sel = h('select.select.source-days', { 'aria-label': 'How far back' },
            DAY_CHOICES.map(([n, label]) => h('option', { value: String(n), text: label })));
        sel.value = String(s.days);
        sel.addEventListener('change', () => { s.days = Number(sel.value); });
        const running = !!(s.st.backfill && s.st.backfill.running);
        const btn = h('button.btn.source-fetch', { type: 'button', disabled: running || !!s.busy, onclick: () => startHistory(s) }, icon('history'), 'Fetch');
        const status = h('div.source-history-status');
        const patch = () => {
            const b = s.st.backfill;
            if (!b) { C.clear(status); return; }
            if (b.running) {
                const pct = b.total ? Math.round((b.done / b.total) * 100) : 0;
                let bar = status.querySelector('.meter-fill');
                let text = status.querySelector('.source-history-text');
                if (!bar) {
                    C.clear(status).append(
                        h('div.meter', bar = h('div.meter-fill')),
                        text = h('span.source-history-text.subtle.tnum'));
                }
                bar.style.width = `${pct}%`;
                text.textContent = `Fetching history: ${b.done} of ${plural(b.total, 'day', 'days')} · ${plural(b.samples, 'sample', 'samples')}`;
                return;
            }
            C.clear(status).appendChild(b.error
                ? callout('bad', 'alert-circle', `History stopped: ${b.error}`)
                : callout('ok', 'check-circle', `Fetched ${plural(b.days, 'day', 'days')} of history: ${plural(b.samples, 'sample', 'samples')}, ${ago(b.finished_at)}.`));
        };
        patch();
        s.patchers.push(patch);
        return h('div.source-history',
            h('div.field-row',
                h('div.field-text',
                    h('span.field-label', { text: 'Fill in history' }),
                    h('span.hint', { text: s.src.historyHint })),
                h('div.field-inline', sel, btn)),
            status);
    }

    async function startHistory(s) {
        if (s.busy) return;
        s.busy = 'history';
        draw(s, true);
        try {
            const r = await send('POST', `${s.src.api}/backfill`, { days: s.days });
            s.st.backfill = r.backfill;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        s.busy = null;
        draw(s, true);
        if (host) schedule(s, POLL_FAST_MS);
    }

    window.DataSources = {
        render, stop, refresh,
        _state: () => Object.fromEntries(all().map(s => [s.src.key, { st: s.st, busy: s.busy, editing: s.editing }])),
    };
})();
