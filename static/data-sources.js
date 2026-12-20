/**
 * Charts → Data → Sources (window.DataSources): outside services whose
 * readings are recorded as series. Today one source: Ambient Weather Network
 * (a personal weather station), timeseries/ambient.py behind
 * /api/sources/ambient (timeseries/source_routes.py).
 *
 * data-manager.js owns the dialog and its tabs: it calls render(el) when the
 * Sources tab shows (again: a refetch) and stop() when it hides or the dialog
 * closes. While showing, the status is polled every 10 s (1.5 s while a
 * history job runs). A poll that changes only values (a new reading, a
 * history job's progress) patches them in place; the card is rebuilt only
 * when its structure changes, so a poll never wipes a half-typed key.
 * The keys never come back from the server: it only says whether each is set.
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const API = '/api/sources/ambient';
    const POLL_MS = 10000;
    const POLL_FAST_MS = 1500;
    const DAY_CHOICES = [[1, '1 day'], [7, '7 days'], [30, '30 days'], [90, '90 days'], [365, '1 year']];
    const GROUP_ORDER = ['Outdoor', 'Indoor', 'Wind', 'Rain', 'Pressure', 'Sun', 'Air quality', 'Lightning',
        'Extra sensors', 'Soil', 'Leak', 'Battery'];
    const TIGHT_UNITS = new Set(['°F', '°', '%']);

    let host = null;       // the element drawn into (#data-body) while the tab shows
    let st = null;         // last status from the server
    let editing = false;   // the keys form, while connected
    let draft = { application_key: '', api_key: '' };
    let busy = null;       // 'connect' | 'toggle' | 'forget' | 'history' | 'fields'
    let formError = null;
    let days = 30;
    let timer = null;
    let seq = 0;
    let sig = '';
    let patchers = [];
    let saveTimer = null;
    let wasRunning = false;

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
        if (host === el && st && el.querySelector('.source-card')) {
            refresh();               // shown again / the dialog's refresh button
            return;
        }
        host = el;
        sig = '';
        if (st) draw(true);
        else C.clear(el).appendChild(h('div.skeleton', { style: { height: '220px' } }));
        refresh();
    }

    function stop() {
        host = null;
        seq++;
        clearTimeout(timer);
    }

    async function refresh() {
        const my = ++seq;
        clearTimeout(timer);
        try {
            const s = await C.fetchJSON(API, { cache: 'no-store' }, 15000);
            if (my !== seq || !host) return;
            // a pick or a switch on its way would be undone by this, then redone
            if (!busy && !saveTimer) {
                st = s;
                draw();
            }
        } catch (e) {
            if (my !== seq || !host) return;
            if (!st) {
                C.clear(host).appendChild(h('div.empty', icon('alert-triangle'),
                    h('div.empty-title', { text: 'Couldn’t load sources' }), h('div', { text: e.message })));
            }
        }
        if (host && my === seq) schedule();
    }

    function schedule(ms) {
        clearTimeout(timer);
        const running = st && st.backfill && st.backfill.running;
        timer = setTimeout(refresh, ms || (running ? POLL_FAST_MS : POLL_MS));
    }

    // ------------------------------------------------------------ draw
    function signature() {
        return JSON.stringify([
            st.configured, st.enabled, st.state === 'connecting', st.state === 'error' && st.error ? st.error.message : '',
            st.config_error, editing, busy, formError,
            (st.devices || []).map(d => [d.mac, d.node, d.name, d.location, d.fields.map(f => f.key + (f.recording ? '+' : '-'))]),
            st.backfill ? [st.backfill.running, st.backfill.error, st.backfill.finished_at] : null,
        ]);
    }

    function draw(force) {
        if (!host || !st) return;
        noticeHistoryEnd();
        const s = signature();
        if (!force && s === sig) {
            patchers.forEach(p => p());
            return;
        }
        sig = s;
        patchers = [];
        C.clear(host).append(
            h('p.data-intro', { text: 'Readings from outside services, recorded as series like any sensor’s: chart them, use them in formulas and alerts, and rename or merge the node under Nodes.' }),
            ambientCard());
    }

    function noticeHistoryEnd() {
        const b = st.backfill;
        const running = !!(b && b.running);
        if (wasRunning && !running && b) {
            if (b.error) C.toast(`History: ${b.error}`, 'error', 8000);
            else C.toast(`History fetched: ${plural(b.samples, 'sample', 'samples')}`, 'success', 5000);
        }
        wasRunning = running;
    }

    function callout(tone, iconName, ...children) {
        return h(`div.callout.${tone}`, icon(iconName), h('span', ...children));
    }

    function statusChip() {
        const chip = h('span.chip.source-state');
        const set = () => {
            const s = st.state;
            const label = s === 'ok' ? 'Live' : s === 'connecting' ? 'Connecting…' : s === 'error' ? 'Not working'
                : st.configured ? 'Paused' : 'Not connected';
            const tone = s === 'ok' ? 'ok' : s === 'error' ? 'bad' : s === 'connecting' ? 'info' : '';
            chip.className = `chip source-state ${tone}`;
            chip.title = st.last_ok ? `Last answered ${ago(st.last_ok)}` : '';
            C.clear(chip).append(h('span', { class: `dot ${tone} ${s === 'ok' || s === 'connecting' ? 'live' : ''}` }), label);
        };
        set();
        patchers.push(set);
        return chip;
    }

    function ambientCard() {
        const sw = st.configured ? h('button.switch.source-switch', {
            type: 'button', role: 'switch', 'aria-checked': st.enabled ? 'true' : 'false',
            'aria-label': 'Record Ambient Weather readings', title: st.enabled ? 'Recording' : 'Paused',
            disabled: !!busy, onclick: () => setEnabled(!st.enabled),
        }) : null;
        const parts = [h('div.ret-head.source-head',
            h('span.icon-chip.accent', icon('cloud-sun')),
            h('div.source-title',
                h('div.ret-title', { text: 'Ambient Weather Network' }),
                h('div.hint', { text: 'A weather station’s readings, every minute, from ambientweather.net.' })),
            h('span.spacer'), statusChip(), sw)];
        if (st.config_error) parts.push(callout('bad', 'alert-circle', st.config_error));
        if (!st.configured || editing) {
            parts.push(keysForm());
            return h('section.ret-section.source-card', { dataset: { source: 'ambient' } }, ...parts);
        }
        if (st.state === 'error' && st.error) {
            parts.push(callout('bad', 'alert-circle', h('b', { text: st.error.message }), ' ',
                h('span.subtle', { text: `Tried ${ago(st.error.at)}; trying again ${st.error.code && /Key/.test(st.error.code) ? 'when the keys change' : 'shortly'}.` })));
        }
        if (!st.enabled) {
            parts.push(h('p.hint.source-paused', { text: 'Paused: nothing is being recorded. Turn it back on to carry on; the gap can be filled in from history.' }));
        } else if (!st.devices.length) {
            parts.push(st.state === 'connecting'
                ? h('div.source-waiting', icon('refresh', 'spin'), 'Looking for your station…')
                : h('p.hint', { text: 'No stations on this account yet. Once yours is uploading to ambientweather.net, it shows up here.' }));
        }
        (st.devices || []).forEach(d => parts.push(station(d)));
        if (st.enabled && st.devices.length) parts.push(history());
        parts.push(h('div.source-foot',
            h('button.btn.btn-ghost.btn-sm.source-change-keys', { type: 'button', onclick: () => openKeys() }, icon('pencil'), 'Change keys'),
            h('a.btn.btn-ghost.btn-sm', { href: st.account_url, target: '_blank', rel: 'noopener noreferrer' }, icon('external'), 'ambientweather.net'),
            h('span.spacer'),
            h('button.btn.btn-ghost.btn-sm.source-forget', { type: 'button', disabled: !!busy, onclick: forget }, icon('trash'), 'Disconnect')));
        return h('section.ret-section.source-card', { dataset: { source: 'ambient' } }, ...parts);
    }

    // ------------------------------------------------------------ keys
    function keysForm() {
        const saved = st.keys || {};
        const input = (name, label) => {
            const el = h('input.input.mono', {
                type: 'password', autocomplete: 'new-password', spellcheck: 'false', autocapitalize: 'off',
                maxlength: '200', id: `awn-${name.replace('_', '-')}`, 'aria-label': label,
                placeholder: saved[name] ? 'Saved; leave blank to keep it' : 'Paste it here',
            });
            el.value = draft[name];
            el.addEventListener('input', () => { draft[name] = el.value; });
            el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); connect(); } });
            return h('label.field', h('span.field-label', { text: label }), el);
        };
        const link = h('a', { href: st.account_url, target: '_blank', rel: 'noopener noreferrer', text: 'your ambientweather.net account page' });
        const working = busy === 'connect';
        return h('div.source-keys',
            editing ? null : h('ol.source-steps',
                h('li', 'Sign in to ', link, '.'),
                h('li', { text: 'Under API Keys, create an API key, and an Application key (any description will do).' }),
                h('li', { text: 'Paste both here. They stay on this server; only the readings reach your browser.' })),
            h('div.source-key-fields', input('application_key', 'Application key'), input('api_key', 'API key')),
            formError ? callout('bad', 'alert-circle', formError) : null,
            h('div.field-inline.source-key-actions',
                h('button.btn.btn-primary.source-connect', { type: 'button', disabled: !!busy, onclick: connect },
                    icon(working ? 'refresh' : 'check', working ? 'spin' : ''), working ? 'Checking…' : st.configured ? 'Save keys' : 'Connect'),
                editing ? h('button.btn.btn-ghost', { type: 'button', disabled: !!busy, onclick: () => { editing = false; formError = null; draft = { application_key: '', api_key: '' }; draw(true); } }, 'Cancel') : null));
    }

    function openKeys() {
        editing = true;
        formError = null;
        draw(true);
        const first = host && host.querySelector('#awn-application-key');
        if (first) first.focus();
    }

    async function connect() {
        if (busy) return;
        const app = draft.application_key.trim();
        const key = draft.api_key.trim();
        if (st.configured && !app && !key) {
            editing = false;
            formError = null;
            draw(true);
            return;
        }
        if (!st.configured && (!app || !key)) {
            formError = 'Paste both keys: the Application key and the API key.';
            draw(true);
            return;
        }
        busy = 'connect';
        formError = null;
        draw(true);
        try {
            st = await send('PUT', API, { application_key: app, api_key: key });
            draft = { application_key: '', api_key: '' };
            editing = false;
            C.toast('Ambient Weather connected', 'success', 3500);
        } catch (e) {
            formError = e.message;
        }
        busy = null;
        draw(true);
        if (host) schedule(1500);    // the first poll runs as soon as the keys are saved
    }

    async function setEnabled(on) {
        if (busy) return;
        busy = 'toggle';
        st.enabled = on;
        draw(true);
        try {
            st = await send('PUT', API, { enabled: on });
        } catch (e) {
            st.enabled = !on;
            C.toast(e.message, 'error', 6000);
        }
        busy = null;
        draw(true);
        if (host && on) schedule(1500);
    }

    async function forget() {
        if (busy) return;
        const ok = await C.confirm({
            title: 'Disconnect Ambient Weather?',
            body: 'The keys are deleted from this server and recording stops. The readings already recorded stay; delete the node under Nodes to remove them.',
            confirmLabel: 'Disconnect', tone: 'bad', icon: 'trash',
        });
        if (!ok) return;
        busy = 'forget';
        draw(true);
        try {
            st = await send('PUT', API, { forget: true });
            draft = { application_key: '', api_key: '' };
            editing = false;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        busy = null;
        draw(true);
    }

    // ------------------------------------------------------------ a station
    function station(d) {
        const groups = {};
        d.fields.forEach(f => { (groups[f.group] = groups[f.group] || []).push(f); });
        const seen = h('span.station-seen.subtle');
        const count = h('span.subtle');
        const patch = () => {
            const cur = (st.devices || []).find(x => x.mac === d.mac) || d;
            seen.textContent = cur.last_reading ? `Last reading ${ago(cur.last_reading)}` : 'No reading yet';
            count.textContent = `${cur.recording} of ${cur.fields.length} readings recorded`;
        };
        patch();
        patchers.push(patch);
        const custom = d.fields.some(f => f.recording !== f.default);
        const list = h('div.source-fields');
        GROUP_ORDER.concat(Object.keys(groups).filter(g => !GROUP_ORDER.includes(g))).forEach(g => {
            if (!groups[g]) return;
            list.appendChild(h('div.source-group', h('div.source-group-title', { text: g }),
                ...groups[g].map(f => fieldRow(d, f))));
        });
        return h('div.station', { dataset: { mac: d.mac } },
            h('div.station-head',
                h('div.station-id',
                    h('div.station-name', { text: d.name || 'Weather station' }),
                    h('div.hint.tnum', { text: [d.location, d.mac].filter(Boolean).join(' · ') })),
                seen),
            h('div.station-node',
                icon('radio'),
                h('span.station-node-text', 'On charts as ', h('b.station-node-name', { text: d.node }), ' · ', count),
                h('button.btn.btn-ghost.btn-sm', {
                    type: 'button', title: 'Rename this node (its series follow)',
                    onclick: () => window.DataManager && window.DataManager.tab('nodes'),
                }, icon('pencil'), 'Rename')),
            h('div.source-fields-head',
                h('span.field-label', { text: 'Readings to record' }),
                h('span.hint', { text: 'Unticking one stops recording it; what’s recorded stays.' }),
                h('span.spacer'),
                custom ? h('button.btn.btn-ghost.btn-sm.source-defaults', { type: 'button', disabled: !!busy, onclick: () => saveFields(d.mac, null) }, icon('rotate-ccw'), 'Defaults') : null),
            list);
    }

    function fieldRow(d, f) {
        const cb = h('input', { type: 'checkbox', dataset: { field: f.key } });
        cb.checked = f.recording;
        cb.addEventListener('change', () => {
            f.recording = cb.checked;                      // optimistic: polls hold off until it's saved
            clearTimeout(saveTimer);
            saveTimer = setTimeout(() => saveFields(d.mac, d.fields.filter(x => x.recording).map(x => x.key)), 450);
        });
        const val = h('span.source-val.tnum');
        const patch = () => {
            const cur = ((st.devices || []).find(x => x.mac === d.mac) || d).fields.find(x => x.key === f.key) || f;
            const text = fmtValue(cur);
            if (val.textContent !== text) val.textContent = text;
        };
        patch();
        patchers.push(patch);
        return h('label.source-field', { title: [f.description, f.series_id].filter(Boolean).join('\n') },
            cb, h('span.source-field-name', { text: f.label }), val);
    }

    async function saveFields(mac, fields) {
        clearTimeout(saveTimer);
        saveTimer = null;
        busy = 'fields';
        try {
            st = await send('PUT', API, { devices: { [mac]: { fields } } });
        } catch (e) {
            C.toast(e.message, 'error', 6000);
            busy = null;
            sig = '';
            refresh();
            return;
        }
        busy = null;
        draw(fields === null);
    }

    // ------------------------------------------------------------ history
    function history() {
        const sel = h('select.select.source-days', { 'aria-label': 'How far back' },
            DAY_CHOICES.map(([n, label]) => h('option', { value: String(n), text: label })));
        sel.value = String(days);
        sel.addEventListener('change', () => { days = Number(sel.value); });
        const running = !!(st.backfill && st.backfill.running);
        const btn = h('button.btn.source-fetch', { type: 'button', disabled: running || !!busy, onclick: startHistory }, icon('history'), 'Fetch');
        const status = h('div.source-history-status');
        const patch = () => {
            const b = st.backfill;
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
            const text = b.error
                ? callout('bad', 'alert-circle', `History stopped: ${b.error}`)
                : callout('ok', 'check-circle', `Fetched ${plural(b.days, 'day', 'days')} of history: ${plural(b.samples, 'sample', 'samples')}, ${ago(b.finished_at)}.`);
            C.clear(status).appendChild(text);
        };
        patch();
        patchers.push(patch);
        return h('div.source-history',
            h('div.field-row',
                h('div.field-text',
                    h('span.field-label', { text: 'Fill in history' }),
                    h('span.hint', { text: 'Ambient Weather keeps your station’s past readings (5-minute steps, 30-minute for older ones). Fetching again is harmless: nothing is doubled. A year takes a few minutes.' })),
                h('div.field-inline', sel, btn)),
            status);
    }

    async function startHistory() {
        if (busy) return;
        busy = 'history';
        draw(true);
        try {
            const r = await send('POST', `${API}/backfill`, { days });
            st.backfill = r.backfill;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        busy = null;
        draw(true);
        if (host) schedule(POLL_FAST_MS);
    }

    window.DataSources = { render, stop, refresh, _state: () => ({ st, busy, editing }) };
})();
