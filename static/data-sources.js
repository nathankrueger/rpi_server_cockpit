/**
 * Charts → Data → Sources (window.DataSources): weather-station sources whose
 * readings are recorded as series, any number of each type: Ambient Weather
 * (an account's two keys; every station on it) and Weather Underground (a
 * key and up to 4 station IDs). Backend: timeseries/sources.py, routes in
 * timeseries/source_routes.py (/api/sources).
 *
 * data-manager.js owns the dialog: it calls render(el) when the Sources tab
 * shows (again: a refetch) and stop() when it hides or the dialog closes.
 * One poll (GET /api/sources: 10 s, 1.5 s while a history job runs) feeds
 * every card; each card has its own state and is rebuilt only when its own
 * structure changes (a new reading, a job's progress are patched in place),
 * so a poll never wipes a half-typed key or name, in its card or another.
 *
 * A station records nothing until its readings are chosen: it shows its live
 * values with the suggested ones ticked and the name its series will have
 * (the station's own: editable until its series exist; after that Rename
 * goes to the Data dialog's rename, which moves them), and "Record N
 * readings" saves the pick. The keys never come back from the server: it
 * only says whether each is set.
 *
 * A card that's set up folds to one line, as thin as an "Add a source"
 * row, its name, state chip and switch, and a summary ("Weather station ·
 * 1 of 25 readings"); folded to start with. One that wants something
 * (keys, a station's readings to choose, a form open) opens by itself and
 * stays open until folded. Inside, a recording station's checklist folds too.
 *
 * Under the sources, a card for each place with a weather forecast
 * (timeseries/forecast.py, /api/places; their status comes with GET
 * /api/sources): where it is (the station's place, a town looked up, or
 * coordinates; always to 0.1°), which series is the outside there, if any,
 * and how far off the forecast has been. "Add a place" is with the sources'.
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const API = '/api/sources';
    const POLL_MS = 10000;
    const POLL_FAST_MS = 1500;
    const DAY_CHOICES = [[1, '1 day'], [7, '7 days'], [30, '30 days'], [90, '90 days'], [365, '1 year']];
    const GROUP_ORDER = ['Outdoor', 'Indoor', 'Wind', 'Rain', 'Pressure', 'Sun', 'Air quality', 'Lightning',
        'Extra sensors', 'Soil', 'Leak', 'Battery'];
    const TIGHT_UNITS = new Set(['°F', '°', '%']);
    const NODE_RE = /^[A-Za-z0-9 _-]{1,32}$/;

    const link = (href, text) => h('a', { href, target: '_blank', rel: 'noopener noreferrer', text });
    const TYPES = {
        ambient: {
            prefix: 'awn', icon: 'wind', label: 'Ambient Weather',
            sub: 'An Ambient Weather account’s stations, every minute.',
            site: 'ambientweather.net', accountUrl: 'https://ambientweather.net/account',
            keyFields: [['application_key', 'Application key'], ['api_key', 'API key']],
            stationsKey: 'devices', removeLabel: 'Stop recording', removeIcon: 'pause',
            steps: (url) => [
                h('li', 'Sign in to ', link(url, 'your ambientweather.net account page'), '.'),
                h('li', { text: 'Under API Keys, create an API key, and an Application key (any description will do).' }),
                h('li', { text: 'Paste both here. They stay on this server; only the readings reach your browser.' })],
            historyHint: 'Ambient Weather keeps your stations’ past readings (5-minute steps, 30-minute for older ones). Fetching again is harmless: nothing is doubled. A year takes a few minutes.',
        },
        wunderground: {
            prefix: 'wu', icon: 'thermometer', label: 'Weather Underground',
            sub: 'Your own stations on wunderground.com, every couple of minutes.',
            site: 'wunderground.com', accountUrl: 'https://www.wunderground.com/member/api-keys',
            keyFields: [['api_key', 'API key']], stationField: true,
            stationsKey: 'stations', removeLabel: 'Remove', removeIcon: 'x',
            steps: (url) => [
                h('li', 'Sign in to wunderground.com and open ', link(url, 'your API keys page'), '; generate a key if there isn’t one. Keys are for members whose station uploads to Weather Underground.'),
                h('li', { text: 'Your station ID is on your station’s page and under My Devices (e.g. KMTKALIS335).' }),
                h('li', { text: 'Enter both here. The key stays on this server; only the readings reach your browser.' })],
            historyHint: 'Weather Underground keeps your stations’ past readings at their own interval (usually 5 minutes), one request per day, out of what polling leaves of the day’s requests (it waits if they run out). Fetching again is harmless: nothing is doubled. A year takes about 15 minutes.',
        },
    };

    let host = null;            // the element drawn into (#data-body) while the tab shows
    let listEl = null;
    let addEl = null;
    let list = null;            // the last GET /api/sources: {types, sources}
    let timer = null;
    let seq = 0;
    let adding = null;          // a new source's form: {type, draft, busy, error}
    let addSig = '';
    const cards = new Map();    // source id -> its card's state
    let placesEl = null;
    const placeCards = new Map();   // place id -> its card's state (newPlaceCard)
    let newPlace = null;            // the same for a place being added

    const send = (method, url, body) => C.fetchJSON(url, {
        method, headers: { 'Content-Type': 'application/json' }, body: body === undefined ? undefined : JSON.stringify(body),
    }, 30000);
    const urlOf = (c) => `${API}/${encodeURIComponent(c.id)}`;

    // ------------------------------------------------------------ format
    function fmtValue(f) {
        if (f.value === null || f.value === undefined) return '—';
        const v = Number.isInteger(f.value) ? String(f.value) : String(Math.round(f.value * 100) / 100);
        if (!f.units) return v;
        return TIGHT_UNITS.has(f.units) ? `${v}${f.units}` : `${v} ${f.units}`;
    }
    const ago = (t) => (t ? C.formatAgo(t * 1000) : 'never');
    const plural = (n, one, many) => `${n.toLocaleString()} ${n === 1 ? one : many}`;
    const callout = (tone, iconName, ...children) => h(`div.callout.${tone}`, icon(iconName), h('span', ...children));

    function titleOf(st) {
        if (st.name) return st.name;
        // numbered only among the unnamed ones of its type: "Cabin" and "Ambient Weather", not "Ambient Weather 1"
        const same = (list ? list.sources : []).filter(s => s.type === st.type && (!s.name || s.id === st.id));
        const label = TYPES[st.type] ? TYPES[st.type].label : st.label;
        return same.length > 1 ? `${label} ${same.findIndex(s => s.id === st.id) + 1}` : label;
    }

    // ------------------------------------------------------------ lifecycle
    function render(el) {
        if (host === el && el.querySelector('.source-list')) {
            refresh();               // shown again / the dialog's refresh button
            return;
        }
        host = el;
        listEl = h('div.source-list');
        addEl = h('div.source-add-types');
        placesEl = h('div.source-list.place-list');
        addSig = '';
        C.clear(el).append(
            h('p.data-intro', { text: 'Readings from weather-station services, recorded as series like any sensor’s: chart them, use them in formulas and alerts. Connect as many as you like; nothing is recorded until you choose which readings.' }),
            listEl, placesEl, addEl);
        cards.forEach(c => { c.el = null; c.sig = ''; });
        placeCards.forEach(c => { c.el = null; c.sig = ''; });
        if (list) drawAll();
        else listEl.appendChild(h('div.skeleton', { style: { height: '72px' } }));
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
            const res = await C.fetchJSON(API, { cache: 'no-store' }, 15000);
            if (my !== seq || !host) return;
            list = res;
            drawAll();
        } catch (e) {
            if (my !== seq || !host) return;
            if (!list) C.clear(listEl).appendChild(callout('bad', 'alert-triangle', `Couldn’t load the sources: ${e.message}`));
        }
        if (host && my === seq) schedule();
    }

    function schedule(ms) {
        clearTimeout(timer);
        const running = list && list.sources.some(s => s.backfill && s.backfill.running);
        timer = setTimeout(refresh, ms || (running ? POLL_FAST_MS : POLL_MS));
    }

    function newCard(id) {
        return {
            id, st: null, el: null, sig: '', patchers: [], editing: false, draft: {}, busy: null, formError: null,
            renaming: false, nameDraft: '', adding: false, addDraft: '', addError: null, days: 30,
            saveTimer: null, wasRunning: false, setup: {}, fieldsOpen: {}, open: null,
        };
    }

    // a card's own status changed (a save's answer): keep the list in step
    function setStatus(c, st) {
        c.st = st;
        if (list) list.sources = list.sources.map(s => (s.id === st.id ? st : s));
    }

    function drawAll() {
        if (!host || !list) return;
        const ids = new Set(list.sources.map(s => s.id));
        cards.forEach((c, id) => {
            if (!ids.has(id)) {
                if (c.el) c.el.remove();
                cards.delete(id);
            }
        });
        const skeleton = listEl.querySelector(':scope > .skeleton');
        if (skeleton) skeleton.remove();
        list.sources.forEach((st, i) => {
            let c = cards.get(st.id);
            if (!c) {
                c = newCard(st.id);
                cards.set(st.id, c);
            }
            // a pick or a switch on its way would be undone by this, then redone
            if (!c.busy && !c.saveTimer) c.st = st;
            else list.sources[i] = c.st;
            if (!c.el) {
                c.el = h('div.source-slot', { dataset: { source: st.id } });
                c.sig = '';
            }
            if (listEl.children[i] !== c.el) listEl.insertBefore(c.el, listEl.children[i] || null);   // never moves one in place (focus)
            draw(c);
        });
        drawPlaces();
        drawAdd();
    }

    // ------------------------------------------------------------ folding a card
    // A card that wants something opens by itself, and stays open (until
    // folded) after it's done: recording a station shouldn't snap it shut.
    function wants(c) {
        const st = c.st;
        return !st.configured || !!st.config_error || c.editing || c.adding
            || (st.enabled && (st.devices || []).some(d => !d.setup));
    }

    function isOpen(state, wantsIt) {
        if (state.open == null && wantsIt) state.open = true;
        return state.open === true;
    }

    // the chevron at the end of a card's head, and a click on the head's bare parts
    function foldButton(label, open, onToggle) {
        return h('button.btn.btn-ghost.btn-icon.btn-sm.source-collapse', {
            type: 'button', class: open ? '' : 'collapsed', 'aria-expanded': String(open),
            'aria-label': `${open ? 'Fold' : 'Show'} ${label}`, title: open ? 'Fold' : 'Show',
            onclick: (e) => { e.stopPropagation(); onToggle(true); },
        }, icon('chevron-down', 'collapse-arrow'));
    }

    function foldOnHead(head, onToggle) {
        head.classList.add('is-foldable');
        head.addEventListener('click', (e) => {
            if (e.target.closest('button, a, input, select, textarea, label')) return;
            onToggle(false);
        });
    }

    function toggleCard(c, fromButton) {
        c.open = !isOpen(c, wants(c));
        draw(c, true);
        if (fromButton && c.el) { const b = c.el.querySelector('.source-collapse'); if (b) b.focus(); }
    }

    // a folded card's line under its name: what it records, or what's wrong
    function summary(c) {
        const st = c.st;
        const T = TYPES[st.type];
        const rec = (st.devices || []).filter(d => d.setup);
        let what;
        if (!st.enabled) what = 'Paused';
        else if (st.state === 'error' && st.error) what = st.error.message;
        else if (rec.length === 1) what = `${rec[0].node} · ${rec[0].recording} of ${plural(rec[0].fields.length, 'reading', 'readings')}`;
        else if (rec.length) what = `${plural(rec.length, 'station', 'stations')} · ${plural(rec.reduce((n, d) => n + d.recording, 0), 'reading', 'readings')}`;
        else what = st.state === 'connecting' ? 'Looking for your stations…' : T.sub;
        return [st.name ? T.label : null, what].filter(Boolean).join(' · ');
    }

    // ------------------------------------------------------------ a source's card
    function signature(c) {
        const st = c.st;
        return JSON.stringify([
            titleOf(st), st.configured, st.enabled, st.state === 'connecting', st.state === 'error' && st.error ? st.error.message : '',
            st.config_error, c.editing, c.busy, c.formError, c.renaming, c.adding, c.addError, (st.stations || []).length,
            (st.devices || []).map(d => [d.id, d.node, d.name, d.location, d.software, !!d.missing, d.setup, d.node_fixed,
                d.fields.map(f => f.key + (f.recording ? '+' : '-')), (c.setup[d.id] || {}).error || null]),
            st.backfill ? [st.backfill.running, st.backfill.error, st.backfill.finished_at] : null,
            st.poll ? [st.poll.minutes, st.poll.saved, st.poll.min, st.poll.default] : null, c.pollError || null, c.busy === 'poll',
            st.configured && isOpen(c, wants(c)),
        ]);
    }

    function draw(c, force) {
        if (!host || !c.st || !c.el) return;
        noticeHistoryEnd(c);
        const sig = signature(c);
        if (!force && sig === c.sig) {
            c.patchers.forEach(p => p());
            return;
        }
        c.sig = sig;
        c.patchers = [];
        C.clear(c.el).appendChild(card(c));
    }

    function noticeHistoryEnd(c) {
        const b = c.st.backfill;
        const running = !!(b && b.running);
        if (c.wasRunning && !running && b) {
            if (b.error) C.toast(`${titleOf(c.st)} history: ${b.error}`, 'error', 8000);
            else C.toast(`History fetched: ${plural(b.samples, 'sample', 'samples')}`, 'success', 5000);
        }
        c.wasRunning = running;
    }

    function statusChip(c) {
        const chip = h('span.chip.source-state');
        const set = () => {
            const st = c.st;
            const m = st.state;
            const label = m === 'ok' ? 'Live' : m === 'connecting' ? 'Connecting…' : m === 'error' ? 'Not working'
                : st.configured ? 'Paused' : 'Not connected';
            const tone = m === 'ok' ? 'ok' : m === 'error' ? 'bad' : m === 'connecting' ? 'info' : '';
            chip.className = `chip source-state ${tone}`;
            chip.title = st.last_ok ? `Last answered ${ago(st.last_ok)}` : '';
            C.clear(chip).append(h('span', { class: `dot ${tone} ${m === 'ok' || m === 'connecting' ? 'live' : ''}` }), label);
        };
        set();
        c.patchers.push(set);
        return chip;
    }

    function titleBlock(c, sub) {
        const st = c.st;
        const T = TYPES[st.type];
        if (c.renaming) {
            const input = h('input.input.source-name-input', {
                type: 'text', maxlength: '40', placeholder: T.label, 'aria-label': 'Name for this source', spellcheck: 'false',
            });
            input.value = c.nameDraft;
            input.addEventListener('input', () => { c.nameDraft = input.value; });
            input.addEventListener('keydown', (e) => {
                if (e.key === 'Enter') { e.preventDefault(); saveName(c); }
                if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); c.renaming = false; draw(c, true); }
            });
            setTimeout(() => { if (input.isConnected) { input.focus(); input.select(); } }, 0);
            return h('div.source-title.is-renaming',
                h('div.field-inline',
                    input,
                    h('button.btn.btn-sm.source-name-save', { type: 'button', disabled: !!c.busy, onclick: () => saveName(c) }, icon('check'), 'Save'),
                    h('button.btn.btn-ghost.btn-sm', { type: 'button', onclick: () => { c.renaming = false; draw(c, true); } }, 'Cancel')),
                h('div.hint', { text: `Blank = “${titleOf(Object.assign({}, st, { name: null }))}”` }));
        }
        return h('div.source-title',
            h('div.source-title-row',
                h('div.ret-title', { text: titleOf(st) }),
                h('button.btn.btn-ghost.btn-icon.btn-sm.source-rename', {
                    type: 'button', 'aria-label': 'Name this source', title: 'Name this source',
                    onclick: () => { c.renaming = true; c.nameDraft = st.name || ''; draw(c, true); },
                }, icon('pencil'))),
            h('div.hint', { text: sub || (st.name ? T.label : T.sub) }));
    }

    function card(c) {
        const st = c.st;
        const T = TYPES[st.type];
        const sw = st.configured ? h('button.switch.source-switch', {
            type: 'button', role: 'switch', 'aria-checked': st.enabled ? 'true' : 'false',
            'aria-label': `Record ${titleOf(st)} readings`, title: st.enabled ? 'Recording' : 'Paused',
            disabled: !!c.busy, onclick: () => setEnabled(c, !st.enabled),
        }) : null;
        const open = !st.configured || isOpen(c, wants(c));
        const head = h('div.ret-head.source-head',
            h('span.icon-chip.accent', icon(T.icon)), titleBlock(c, open ? null : summary(c)),
            h('span.spacer'), statusChip(c), sw,
            st.configured ? foldButton(titleOf(st), open, (b) => toggleCard(c, b)) : null);
        if (st.configured) foldOnHead(head, (b) => toggleCard(c, b));
        const parts = [head];
        const box = (...children) => h('section.ret-section.source-card', {
            class: open ? '' : 'is-compact is-collapsed', dataset: { source: st.id, type: st.type },
        }, ...children);
        if (!open) return box(head);
        if (st.config_error) parts.push(callout('bad', 'alert-circle', st.config_error));
        if (!st.configured || c.editing) {
            parts.push(keysForm({
                T, saved: st.keys || {}, draft: c.draft, busy: c.busy, error: c.formError, configured: st.configured,
                needsStation: T.stationField && !(st.stations || []).length, accountUrl: st.account_url || T.accountUrl,
                showSteps: !st.configured, onSubmit: () => saveKeys(c), onCancel: st.configured ? () => closeKeys(c) : null,
            }));
            if (!st.configured) parts.push(foot(c));
            return box(...parts);
        }
        if (st.state === 'error' && st.error) {
            const auth = /key/i.test(st.error.code || '') || st.error.code === 'forbidden';
            parts.push(callout('bad', 'alert-circle', h('b', { text: st.error.message }), ' ',
                h('span.subtle', { text: `Tried ${ago(st.error.at)}; trying again ${auth ? 'when the key changes' : 'shortly'}.` })));
        }
        if (!st.enabled) {
            parts.push(h('p.hint.source-paused', { text: 'Paused: nothing is being recorded. Turn it back on to carry on; the gap can be filled in from history.' }));
        } else if (!st.devices.length) {
            parts.push(st.state === 'connecting'
                ? h('div.source-waiting', icon('refresh', 'spin'), 'Looking for your stations…')
                : h('p.hint', { text: 'No stations on this account yet. Once one is uploading, it shows up here.' }));
        }
        (st.devices || []).forEach(d => parts.push(d.setup ? station(c, d) : setupStation(c, d)));
        if (T.stationField && st.enabled) parts.push(addStation(c));
        if (st.enabled && st.poll) parts.push(pollRow(c));
        if (st.enabled && (st.devices || []).some(d => d.setup)) parts.push(history(c));
        parts.push(foot(c));
        return box(...parts.filter(Boolean));
    }

    function foot(c) {
        const T = TYPES[c.st.type];
        return h('div.source-foot',
            c.st.configured ? h('button.btn.btn-ghost.btn-sm.source-change-keys', { type: 'button', onclick: () => openKeys(c) }, icon('pencil'), T.keyFields.length > 1 ? 'Change keys' : 'Change key') : null,
            h('a.btn.btn-ghost.btn-sm', { href: c.st.account_url || T.accountUrl, target: '_blank', rel: 'noopener noreferrer' }, icon('external'), T.site),
            h('span.spacer'),
            h('button.btn.btn-ghost.btn-sm.source-forget', { type: 'button', disabled: !!c.busy, onclick: () => removeSource(c) }, icon('trash'), 'Remove source'));
    }

    // ------------------------------------------------------------ keys (a new source, or changing them)
    function keysForm(o) {
        const { T, saved, draft } = o;
        const input = (name, label, opts) => {
            opts = opts || {};
            const el = h('input.input.mono', {
                type: opts.plain ? 'text' : 'password', autocomplete: opts.plain ? 'off' : 'new-password',
                spellcheck: 'false', autocapitalize: opts.plain ? 'characters' : 'off', maxlength: opts.plain ? '24' : '200',
                'aria-label': label, dataset: { key: name },
                placeholder: opts.placeholder || (saved[name] ? 'Saved; leave blank to keep it' : 'Paste it here'),
            });
            el.value = draft[name] || '';
            el.addEventListener('input', () => { draft[name] = el.value; });
            el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); o.onSubmit(); } });
            return h('label.field', h('span.field-label', { text: label }), el);
        };
        const working = o.busy === 'connect';
        return h('div.source-keys',
            o.showSteps ? h('ol.source-steps', ...T.steps(o.accountUrl)) : null,
            h('div.source-key-fields',
                ...T.keyFields.map(([name, label]) => input(name, label)),
                o.needsStation ? input('station_id', 'Station ID', { plain: true, placeholder: 'e.g. KMTKALIS335' }) : null),
            o.error ? callout('bad', 'alert-circle', o.error) : null,
            h('div.field-inline.source-key-actions',
                h('button.btn.btn-primary.source-connect', { type: 'button', disabled: !!o.busy, onclick: o.onSubmit },
                    icon(working ? 'refresh' : 'check', working ? 'spin' : ''), working ? 'Checking…' : o.configured ? (T.keyFields.length > 1 ? 'Save keys' : 'Save key') : 'Connect'),
                o.onCancel ? h('button.btn.btn-ghost.source-cancel', { type: 'button', disabled: !!o.busy, onclick: o.onCancel }, 'Cancel') : null));
    }

    // what a keys form asks the server for, or a message saying what's missing
    function keysBody(T, draft, saved, configured, needsStation) {
        const body = {};
        T.keyFields.forEach(([name]) => { body[name] = (draft[name] || '').trim(); });
        const typed = Object.values(body).some(Boolean);
        const station = (draft.station_id || '').trim();
        if (configured && !typed) return { none: true };
        const have = T.keyFields.every(([name]) => body[name] || saved[name]);
        if (!have) return { error: T.keyFields.length > 1 ? 'Paste both keys: the Application key and the API key.' : 'Paste your API key.' };
        if (needsStation && !station) return { error: 'Enter your station ID too: the key is checked against it.' };
        if (needsStation) body[T.stationsKey] = { [station]: {} };
        return { body };
    }

    function openKeys(c) {
        c.editing = true;
        c.formError = null;
        draw(c, true);
        const first = c.el && c.el.querySelector('.source-keys input');
        if (first) first.focus();
    }

    function closeKeys(c) {
        c.editing = false;
        c.formError = null;
        c.draft = {};
        draw(c, true);
    }

    async function saveKeys(c) {
        if (c.busy) return;
        const T = TYPES[c.st.type];
        const r = keysBody(T, c.draft, c.st.keys || {}, c.st.configured, T.stationField && !(c.st.stations || []).length);
        if (r.none) { closeKeys(c); return; }
        if (r.error) { c.formError = r.error; draw(c, true); return; }
        c.busy = 'connect';
        c.formError = null;
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), r.body));
            c.draft = {};
            c.editing = false;
            C.toast('Saved', 'success', 2500);
        } catch (e) {
            c.formError = e.message;
        }
        c.busy = null;
        draw(c, true);
        if (host) schedule(1500);
    }

    async function saveName(c) {
        if (c.busy) return;
        c.busy = 'name';
        try {
            setStatus(c, await send('PUT', urlOf(c), { name: c.nameDraft }));
            c.renaming = false;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        drawAll();
    }

    async function setEnabled(c, on) {
        if (c.busy) return;
        c.busy = 'toggle';
        c.st.enabled = on;
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { enabled: on }));
        } catch (e) {
            c.st.enabled = !on;
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        draw(c, true);
        if (host && on) schedule(1500);
    }

    async function removeSource(c) {
        if (c.busy) return;
        const title = titleOf(c.st);
        const ok = await C.confirm({
            title: `Remove ${title}?`,
            body: 'Recording stops and its keys are deleted from this server. The readings already recorded stay; delete their nodes under Nodes to remove them.',
            confirmLabel: 'Remove', tone: 'bad', icon: 'trash',
        });
        if (!ok) return;
        c.busy = 'remove';
        draw(c, true);
        try {
            await send('DELETE', urlOf(c));
            if (list) list.sources = list.sources.filter(s => s.id !== c.id);
            if (c.el) c.el.remove();
            cards.delete(c.id);
            C.toast(`Removed ${title}`, 'info', 3500);
            drawAll();
            return;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        draw(c, true);
    }

    // ------------------------------------------------------------ places with a weather forecast
    const FORECAST_MODELS = { ncep_nbm_conus: 'NOAA’s National Blend of Models', ecmwf_ifs025: 'ECMWF', gfs_seamless: 'GFS' };
    const PLACES = '/api/places';

    // id null: a place being added, its form in the "Add a place" row
    const newPlaceCard = (id) => ({ id, el: null, sig: '', editing: false, draft: null, busy: null, error: null, patchers: [], open: null });
    const forecasts = () => (list && list.forecasts) || { places: [], candidates: [], config_error: null, max: 0 };
    const placeOf = (pc) => forecasts().places.find(f => f.id === pc.id);

    function drawPlaces() {
        if (!placesEl || !list) return;
        const { places, config_error: broken } = forecasts();
        const err = placesEl.querySelector(':scope > .callout');
        if (err) err.remove();
        placeCards.forEach((pc, id) => {
            if (broken || places.some(f => f.id === id)) return;
            if (pc.el) pc.el.remove();
            placeCards.delete(id);
        });
        places.forEach((f, i) => {
            let pc = placeCards.get(f.id);
            if (!pc) placeCards.set(f.id, pc = newPlaceCard(f.id));
            if (!pc.el) {
                pc.el = h('div.source-slot', { dataset: { place: f.id } });
                pc.sig = '';
            }
            if (placesEl.children[i] !== pc.el) placesEl.insertBefore(pc.el, placesEl.children[i] || null);
            drawPlace(pc);
        });
        if (broken) placesEl.appendChild(callout('bad', 'alert-circle', `The weather forecast’s settings can’t be read: ${broken}`));
    }

    function drawPlace(pc, force) {
        if (!pc.id) {                       // its form is part of the Add rows
            addSig = force ? '' : addSig;
            drawAdd();
            return;
        }
        const f = placeOf(pc);
        if (!pc.el || !f) return;
        const sig = JSON.stringify([f.name, f.configured, f.enabled, f.state, f.error && f.error.message, f.place,
            f.latitude, f.longitude, f.series, f.series_name, pc.editing && forecasts().candidates.map(x => [x.id, x.name, x.station]),
            pc.editing, pc.busy, pc.error, f.verification && f.verification.computed_at, f.forecast && f.forecast.models,
            isOpen(pc, pc.editing || !f.configured)]);
        if (!force && sig === pc.sig) {
            pc.patchers.forEach(p => p());
            return;
        }
        pc.sig = sig;
        pc.patchers = [];
        C.clear(pc.el).appendChild(placeCard(pc, f));
    }

    function forecastStatus(pc) {
        const chip = h('span.chip.source-state');
        const set = () => {
            const g = placeOf(pc);
            if (!g) return;
            const m = g.state;
            const label = m === 'ok' ? 'Live' : m === 'connecting' ? 'Fetching…' : m === 'error' ? 'Not working' : 'Paused';
            const tone = m === 'ok' ? 'ok' : m === 'error' ? 'bad' : m === 'connecting' ? 'info' : '';
            chip.className = `chip source-state ${tone}`;
            C.clear(chip).append(h('span', { class: `dot ${tone} ${m === 'ok' || m === 'connecting' ? 'live' : ''}` }), label);
        };
        set();
        pc.patchers.push(set);
        return chip;
    }

    function placeCard(pc, f) {
        const open = isOpen(pc, pc.editing || !f.configured);
        const toggle = (fromButton) => {
            pc.open = !open;
            drawPlace(pc, true);
            if (fromButton) { const b = pc.el.querySelector('.source-collapse'); if (b) b.focus(); }
        };
        const head = (...extra) => {
            const el = h('div.ret-head.source-head',
                h('span.icon-chip.accent', icon('cloud-sun')),
                h('div.source-title', h('div.ret-title', { text: f.name }),
                    h('div.hint', { text: open ? 'Weather forecast from Open-Meteo, two weeks ahead. Charts use it to predict a temperature: Analyses → Predict from weather.'
                        : placeSummary(f) })),
                h('span.spacer'), ...extra,
                !pc.editing ? foldButton(`the forecast for ${f.name}`, open, toggle) : null);
            if (!pc.editing) foldOnHead(el, toggle);
            return el;
        };
        const box = (...children) => h('section.ret-section.source-card.forecast-card', {
            class: open ? '' : 'is-compact is-collapsed', dataset: { type: 'forecast', place: f.id },
        }, ...children.filter(Boolean));
        if (pc.editing) return box(head(), placeForm(pc));
        const sw = f.configured ? h('button.switch.forecast-switch', {
            type: 'button', role: 'switch', 'aria-checked': f.enabled ? 'true' : 'false', 'aria-label': `Fetch the forecast for ${f.name}`,
            disabled: !!pc.busy, onclick: () => savePlace(pc, { enabled: !f.enabled }),
        }) : null;
        if (!open) return box(head(forecastStatus(pc), sw));
        const rows = [];
        rows.push(kv('Where', f.configured ? `${fmtCoord(f.latitude, 'N', 'S')}, ${fmtCoord(f.longitude, 'E', 'W')}`
            + ` (${f.place === 'station' ? 'the station’s, ' : ''}to a tenth of a degree)` : 'No location: Change it'));
        rows.push(kv('Outside', f.series ? f.series_name || 'Its series is gone: pick another' : 'No thermometer there: the forecast’s own recent past'));
        const ahead = h('span.forecast-ahead');
        const patchAhead = () => {
            const g = placeOf(pc);
            if (!g) return;
            const parts = [];
            if (g.forecast) {
                const until = Object.values(g.forecast.until || {}).filter(Boolean);
                const end = until.length ? Math.max(...until) : null;
                parts.push(`${end ? `${Math.round((end - g.now) / 86400)} days ahead` : 'Fetched'}, updated ${ago(g.forecast.fetched_at)}`);
            }
            if (g.ensemble) parts.push(`range from ${g.ensemble.members} runs of ECMWF’s ensemble`);
            const t = parts.length ? parts.join(' · ') : 'Not fetched yet';
            if (ahead.textContent !== t) ahead.textContent = t;
        };
        patchAhead();
        pc.patchers.push(patchAhead);
        rows.push(kv('Forecast', ahead));
        if (f.forecast && f.forecast.models) {
            const lead = f.forecast.models[0];
            rows.push(kv('From', (FORECAST_MODELS[lead] || lead) + (f.forecast.models.length > 1 ? ', carried on by ECMWF’s ensemble' : '')));
        }
        return box(
            head(forecastStatus(pc), sw),
            f.state === 'error' && f.error ? callout('bad', 'alert-circle', h('b', { text: f.error.message }), ' ',
                h('span.subtle', { text: `Tried ${ago(f.error.at)}; trying again shortly.` })) : null,
            f.configured && !f.enabled ? h('p.hint', { text: 'Paused: the forecast isn’t fetched and predictions for here wait.' }) : null,
            h('dl.kv.forecast-kv', ...rows),
            f.verification && f.verification.leads.length ? forecastAccuracy(f) : (f.configured && f.enabled && !f.verification
                ? h('p.hint.forecast-accuracy-wait', { text: 'How far off it has been shows here once it’s checked (within a minute).' }) : null),
            h('div.source-foot',
                h('button.btn.btn-ghost.btn-sm.forecast-change', { type: 'button', onclick: () => openPlace(pc, f) }, icon('pencil'), 'Change'),
                h('a.btn.btn-ghost.btn-sm', { href: 'https://open-meteo.com/', target: '_blank', rel: 'noopener noreferrer' }, icon('external'), 'open-meteo.com'),
                h('span.spacer'),
                h('button.btn.btn-ghost.btn-sm.forecast-remove', { type: 'button', disabled: !!pc.busy, onclick: () => removePlace(pc, f) }, icon('trash'), 'Remove')));
    }

    function placeSummary(f) {
        if (!f.enabled) return 'Weather forecast · Paused';
        if (f.state === 'error' && f.error) return f.error.message;
        const day = ((f.verification || {}).leads || []).find(l => l.day === 1);
        return ['Weather forecast', f.series ? (f.series_name ? `checked against ${f.series_name}` : null) : 'no thermometer there',
            day ? `±${day.rmse.toFixed(1)} ${f.units || ''} a day ahead`.replace('  ', ' ') : null].filter(Boolean).join(' · ');
    }

    const kv = (k, v) => [h('dt', { text: k }), typeof v === 'string' ? h('dd', { text: v }) : h('dd', v)];

    function fmtCoord(v, pos, neg) {
        if (v == null) return '—';
        return `${Math.abs(v).toLocaleString([], { maximumFractionDigits: 1 })}° ${v >= 0 ? pos : neg}`;
    }

    function forecastAccuracy(f) {
        const v = f.verification;
        const u = f.units || '';
        const leads = (v.leads || []).filter(l => l.day >= 1);
        const cells = leads.map(l => h('div.forecast-lead', { title: `${l.n} hours checked; on average ${l.bias >= 0 ? 'warm' : 'cold'} by ${Math.abs(l.bias).toFixed(1)} ${u}` },
            h('span.forecast-lead-day', { text: l.day === 1 ? '1 day' : `${l.day} days` }),
            h('span.forecast-lead-err.tnum', { text: `±${l.rmse.toFixed(1)}` })));
        return h('div.forecast-accuracy',
            h('div.field-label', { text: `How far off it has been${v.series ? ` at ${f.series_name || 'your station'}` : ''} (${u}, the last ${v.days} days)` }),
            h('div.forecast-leads', ...cells),
            h('div.hint', { text: `Typical miss of the hourly temperature, by how far ahead it was forecast${v.series ? '' : ', against what it said on the day itself'}. Predictions widen their range to match.` }));
    }

    // --- its form: a new place's, or a change
    function openPlace(pc, f) {
        const { places, candidates } = forecasts();
        const free = candidates.find(x => x.outdoor && !places.some(p => p.series === x.id));
        const typed = f && f.place === 'typed' && f.latitude != null;
        pc.draft = f ? {
            name: f.name, series: f.series || '', from_station: f.place === 'station',
            latitude: typed ? String(f.latitude) : '', longitude: typed ? String(f.longitude) : '',
        } : {
            name: places.length ? '' : 'Home', series: free ? free.id : '', from_station: !!free, latitude: '', longitude: '',
        };
        Object.assign(pc.draft, { q: '', found: null, findError: null });
        pc.editing = true;
        pc.error = null;
        drawPlace(pc, true);
        const first = formEl(pc) && formEl(pc).querySelector('.place-name');
        if (first) first.focus();
    }

    const formEl = (pc) => (pc.id ? pc.el : addEl).querySelector('.forecast-form');

    function closePlace(pc) {
        pc.editing = false;
        pc.error = null;
        if (!pc.id) newPlace = null;
        drawPlace(pc, true);
    }

    function placeForm(pc) {
        const d = pc.draft;
        const { places, candidates } = forecasts();
        const cands = candidates.filter(x => x.id === d.series || !places.some(p => p.id !== pc.id && p.series === x.id));
        const submit = () => submitPlace(pc);
        const onEnter = (el, fn) => el.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); fn(); } });
        const input = (cls, key, attrs) => {
            const el = h(`input.input.${cls}`, Object.assign({ type: 'text', spellcheck: 'false', autocomplete: 'off' }, attrs));
            el.value = d[key];
            el.addEventListener('input', () => { d[key] = el.value; });
            return el;
        };
        const name = input('place-name', 'name', { maxlength: '40', placeholder: 'e.g. Home, Cabin', 'aria-label': 'Name of the place' });
        const sel = h('select.select.forecast-series', { 'aria-label': 'The outdoor temperature' },
            h('option', { value: '', text: 'None there' }),
            cands.map(x => h('option', { value: x.id, text: x.name })));
        sel.value = d.series;
        const isStation = () => { const x = cands.find(c => c.id === d.series); return !!(x && x.station); };
        const lat = input('forecast-lat', 'latitude', { inputmode: 'text', placeholder: 'Latitude', 'aria-label': 'Latitude' });
        const lon = input('forecast-lon', 'longitude', { inputmode: 'text', placeholder: 'Longitude', 'aria-label': 'Longitude' });
        const radio = (value, label, hint) => {
            const el = h('input', { type: 'radio', name: `forecast-place-${pc.id || 'new'}`, value });
            el.addEventListener('change', () => { d.from_station = value === 'station'; sync(); });
            return h('label.forecast-place-choice', el, h('span', h('span', { text: label }), hint ? h('span.hint', { text: hint }) : null));
        };
        const stationChoice = radio('station', 'Where the station is');
        const typedChoice = radio('typed', 'Somewhere else');

        // a town or a postal code looked up, or the coordinates themselves
        const q = input('place-q', 'q', { type: 'search', placeholder: 'Town or ZIP code', 'aria-label': 'Look up a town or ZIP code' });
        const found = h('div.place-found', { 'aria-live': 'polite' });
        const drawFound = () => {
            C.clear(found);
            if (d.findError) found.appendChild(h('span.hint.is-warn', { text: d.findError }));
            (d.found || []).forEach(x => {
                const where = [x.name, x.region, x.country].filter(Boolean).join(', ');
                found.appendChild(h('button.btn.btn-sm.place-hit', { type: 'button', onclick: () => {
                    lat.value = d.latitude = String(x.latitude);
                    lon.value = d.longitude = String(x.longitude);
                    if (!d.name.trim()) name.value = d.name = x.name;
                    q.value = d.q = where;
                    d.found = null;
                    drawFound();
                } }, where));
            });
        };
        const find = async () => {
            const text = d.q.trim();
            if (text.length < 2) { q.focus(); return; }
            findBtn.disabled = true;
            Object.assign(d, { found: null, findError: null });
            try {
                const { results } = await C.fetchJSON(`${PLACES}/search?q=${encodeURIComponent(text)}`, { cache: 'no-store' }, 30000);
                if (results.length) d.found = results;
                else d.findError = `No place called “${text}” found. Try the nearest town, or enter coordinates.`;
            } catch (e) {
                d.findError = e.message;
            }
            findBtn.disabled = false;
            drawFound();
        };
        const findBtn = h('button.btn.btn-sm.place-find', { type: 'button', onclick: find }, icon('search'), 'Find');
        onEnter(q, find);
        [name, lat, lon].forEach(el => onEnter(el, submit));
        const typedBox = h('div.place-typed',
            h('div.field-inline', q, findBtn), found,
            h('div.field-inline.forecast-coords', lat, lon));
        const sync = () => {
            const can = isStation();
            if (!can) d.from_station = false;
            stationChoice.hidden = typedChoice.hidden = !can;       // one choice is none
            stationChoice.querySelector('input').checked = !!d.from_station;
            typedChoice.querySelector('input').checked = !d.from_station;
            typedBox.hidden = !!d.from_station;
        };
        sel.addEventListener('change', () => { d.series = sel.value; if (isStation() && !d.latitude) d.from_station = true; sync(); });
        sync();
        drawFound();
        return h('form.source-keys.forecast-form', { onsubmit: (e) => { e.preventDefault(); submit(); } },
            h('div.field-row',
                h('div.field-text', h('span.field-label', { text: 'Name' })),
                name),
            h('div.field-row',
                h('div.field-text', h('span.field-label', { text: 'Outside temperature' }),
                    h('span.hint', { text: 'A thermometer outdoors there, like a weather station’s. Without one, predictions are a little rougher.' })),
                sel),
            h('div.field-row.forecast-place',
                h('div.field-text', h('span.field-label', { text: 'Location' }),
                    h('span.hint', { text: 'Rounded to about 10 km: all that’s sent to Open-Meteo, the free weather service.' })),
                h('div.forecast-place-choices', stationChoice, typedChoice, typedBox)),
            pc.error ? callout('bad', 'alert-circle', pc.error) : null,
            h('div.field-inline.source-key-actions',
                h('button.btn.btn-primary.forecast-save', { type: 'submit', disabled: !!pc.busy },
                    pc.busy === 'save' ? icon('refresh', 'spin') : icon('check'), pc.id ? 'Save' : 'Add'),
                h('button.btn.btn-ghost.forecast-cancel', { type: 'button', onclick: () => closePlace(pc) }, 'Cancel')));
    }

    async function submitPlace(pc) {
        const d = pc.draft;
        const refuse = (text) => { pc.error = text; drawPlace(pc, true); };
        const body = { name: d.name.trim(), series: d.series || null };
        if (!body.name) return refuse('Give the place a name.');
        if (d.from_station) body.from_station = true;
        else {
            const num = (v) => (String(v).trim() === '' ? NaN : Number(String(v).trim().replace(',', '.').replace('−', '-')));
            body.latitude = num(d.latitude);
            body.longitude = num(d.longitude);
            if (!Number.isFinite(body.latitude) || !Number.isFinite(body.longitude)) {
                return refuse('Look up the town, or enter the latitude and longitude as numbers (south and west are negative).');
            }
        }
        await savePlace(pc, body);
    }

    /** A change sent: a whole form's, or the switch's {enabled}. */
    async function savePlace(pc, body) {
        if (pc.busy) return;
        pc.busy = 'save';
        pc.error = null;
        drawPlace(pc, true);
        let st = null;
        try {
            st = await send(pc.id ? 'PUT' : 'POST', pc.id ? `${PLACES}/${encodeURIComponent(pc.id)}` : PLACES, body);
        } catch (e) {
            if (pc.editing) pc.error = e.message;
            else C.toast(e.message, 'error', 6000);
        }
        pc.busy = null;
        if (!st) { drawPlace(pc, true); return; }
        const all = forecasts().places;
        pc.editing = false;
        if (pc.id) {
            list.forecasts.places = all.map(f => (f.id === st.id ? st : f));
        } else {
            newPlace = null;
            list.forecasts.places = all.concat([st]);
            placeCards.set(st.id, Object.assign(newPlaceCard(st.id), { open: true }));
        }
        drawPlaces();
        drawAdd();
        placesChanged();
    }

    // the charts' predictions are another question now
    function placesChanged() {
        if (window.Analysis) Analysis.refresh({ force: true });
        if (host) schedule(1500);
    }

    async function removePlace(pc, f) {
        if (pc.busy) return;
        const n = window.Analysis ? Analysis.using('place', f.id) : 0;
        const ok = await C.confirm({
            title: `Remove the forecast for ${f.name}?`,
            body: (n ? `${plural(n, 'prediction on your charts is', 'predictions on your charts are')} for ${f.name}: ${n === 1 ? 'it stops' : 'they stop'} until you pick another place. `
                : 'No prediction on your charts uses it. ') + 'Nothing recorded is touched.',
            confirmLabel: 'Remove', tone: 'bad', icon: 'trash',
        });
        if (!ok) return;
        pc.busy = 'remove';
        drawPlace(pc, true);
        try {
            await send('DELETE', `${PLACES}/${encodeURIComponent(f.id)}`);
            list.forecasts.places = forecasts().places.filter(x => x.id !== f.id);
            C.toast(`${f.name} removed`, 'info', 3500);
            placesChanged();
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        pc.busy = null;
        drawPlaces();
        drawPlace(pc, true);
        drawAdd();
    }

    function placeRow() {
        const adding_ = newPlace && newPlace.editing;
        return h('section.ret-section.source-card', { class: adding_ ? 'is-new' : 'is-compact', dataset: { type: 'forecast', new: '' } },
            h('div.ret-head.source-head',
                h(adding_ ? 'span.icon-chip.accent' : 'span.icon-chip', icon('cloud-sun')),
                h('div.source-title', h('div.ret-title', { text: adding_ ? 'Add a place' : 'Weather forecast' }),
                    h('div.hint', { text: 'Two weeks ahead for a place, from Open-Meteo. Charts use it to predict a temperature there.' })),
                h('span.spacer'),
                adding_ ? null : h('button.btn.btn-sm.forecast-open', { type: 'button', onclick: () => {
                    newPlace = newPlaceCard(null);
                    openPlace(newPlace, null);
                } }, icon('plus'), 'Add a place')),
            adding_ ? placeForm(newPlace) : null);
    }

    // ------------------------------------------------------------ adding a source
    function drawAdd() {
        if (!addEl) return;
        const some = !!list && (list.sources.length > 0 || forecasts().places.length > 0);
        const f = forecasts();
        const room = !f.config_error && f.places.length < f.max;
        const sig = JSON.stringify([adding && [adding.type, adding.busy, adding.error], some, room,
            newPlace && [newPlace.busy, newPlace.error, f.candidates.map(x => [x.id, x.name]), f.places.map(p => p.series)]]);
        if (sig === addSig) return;
        addSig = sig;
        C.clear(addEl);
        if (some) addEl.appendChild(h('div.source-add-title', { text: 'Add a source or a place' }));
        Object.entries(TYPES).forEach(([type, T]) => {
            addEl.appendChild(adding && adding.type === type ? newSourceCard(type, T) : typeRow(type, T));
        });
        if (room) addEl.appendChild(placeRow());
    }

    function typeRow(type, T) {
        return h('section.ret-section.source-card.is-compact', { dataset: { type, new: '' } },
            h('div.ret-head.source-head',
                h('span.icon-chip', icon(T.icon)),
                h('div.source-title', h('div.ret-title', { text: T.label }), h('div.hint', { text: T.sub })),
                h('span.spacer'),
                h('button.btn.btn-sm.source-open', {
                    type: 'button', onclick: () => {
                        adding = { type, draft: {}, busy: null, error: null };
                        drawAdd();
                        const first = addEl.querySelector('.source-keys input');
                        if (first) first.focus();
                    },
                }, icon('plus'), 'Connect')));
    }

    function newSourceCard(type, T) {
        return h('section.ret-section.source-card.is-new', { dataset: { type, new: '' } },
            h('div.ret-head.source-head',
                h('span.icon-chip.accent', icon(T.icon)),
                h('div.source-title', h('div.ret-title', { text: `Connect ${T.label}` }), h('div.hint', { text: T.sub }))),
            keysForm({
                T, saved: {}, draft: adding.draft, busy: adding.busy, error: adding.error, configured: false,
                needsStation: !!T.stationField, accountUrl: T.accountUrl, showSteps: true,
                onSubmit: () => connect(type), onCancel: () => { adding = null; drawAdd(); },
            }));
    }

    async function connect(type) {
        if (!adding || adding.busy) return;
        const T = TYPES[type];
        const r = keysBody(T, adding.draft, {}, false, !!T.stationField);
        if (r.error) { adding.error = r.error; addSig = ''; drawAdd(); return; }
        adding.busy = 'connect';
        adding.error = null;
        drawAdd();
        try {
            const st = await send('POST', API, Object.assign({ type }, r.body));
            adding = null;
            if (list) list.sources = list.sources.concat([st]);
            C.toast(`${T.label} connected: choose what to record`, 'success', 4000);
            drawAll();
            if (host) schedule(1500);   // its first poll runs at once
            return;
        } catch (e) {
            if (adding) {
                adding.error = e.message;
                adding.busy = null;
            }
        }
        addSig = '';
        drawAdd();
    }

    // ------------------------------------------------------------ a station: choosing its readings
    function groupsOf(fields) {
        const groups = {};
        fields.forEach(f => { (groups[f.group] = groups[f.group] || []).push(f); });
        return GROUP_ORDER.concat(Object.keys(groups).filter(g => !GROUP_ORDER.includes(g)))
            .filter(g => groups[g]).map(g => [g, groups[g]]);
    }

    function stationHead(c, d) {
        const seen = h('span.station-seen.subtle');
        const patch = () => {
            const cur = (c.st.devices || []).find(x => x.id === d.id) || d;
            seen.textContent = cur.missing ? 'No report in the last hour'
                : cur.last_reading ? `Last reading ${ago(cur.last_reading)}` : 'No reading yet';
            seen.classList.toggle('is-warn', !!cur.missing);
        };
        patch();
        c.patchers.push(patch);
        return h('div.station-head',
            h('div.station-id',
                h('div.station-name', { text: d.name || d.id || 'Weather station' }),
                h('div.hint.tnum', { text: [d.location, d.software, d.name ? d.id : null].filter(Boolean).join(' · ') })),
            seen);
    }

    function valueOf(c, d, key) {
        const cur = (c.st.devices || []).find(x => x.id === d.id) || d;
        return cur.fields.find(x => x.key === key);
    }

    function setupState(c, d) {
        let s = c.setup[d.id];
        const suggested = () => new Set(d.fields.filter(f => f.default).map(f => f.key));
        if (!s) s = c.setup[d.id] = { picks: suggested(), name: d.node, seeded: d.fields.length > 0, error: null };
        if (!s.seeded && d.fields.length) { s.picks = suggested(); s.seeded = true; }     // its first reading arrived
        return s;
    }

    function setupStation(c, d) {
        const T = TYPES[c.st.type];
        const s = setupState(c, d);
        const working = c.busy === `setup:${d.id}`;
        const go = h('button.btn.btn-primary.station-record', { type: 'button', onclick: () => saveSetup(c, d) });
        const preview = h('span.hint.station-name-preview');
        const sample = (d.fields.find(f => f.key === 'temp' || f.key === 'tempf') || d.fields[0] || { label: 'Outdoor Temperature' }).label;
        const update = () => {
            const n = s.picks.size;
            const nameOk = d.node_fixed || NODE_RE.test(s.name.trim());
            C.clear(go).append(icon(working ? 'refresh' : 'check', working ? 'spin' : ''),
                working ? 'Saving…' : n ? `Record ${plural(n, 'reading', 'readings')}` : 'Pick a reading');
            go.disabled = !!c.busy || !n || !nameOk || !d.fields.length;
            preview.textContent = nameOk ? `Its series: “${(d.node_fixed ? d.node : s.name.trim())} ${sample}”, …`
                : 'Letters, digits, spaces, - and _, up to 32 characters.';
            preview.classList.toggle('is-bad', !nameOk);
        };
        let nameRow;
        if (d.node_fixed) {
            nameRow = h('div.station-node', icon('radio'),
                h('span.station-node-text', 'On charts as ', h('b.station-node-name', { text: d.node })),
                h('span.station-node-actions', renameButton(d)));
        } else {
            const input = h('input.input.station-name-input', {
                type: 'text', maxlength: '32', spellcheck: 'false', 'aria-label': `Name on charts for ${d.name || d.id}`,
                placeholder: d.node,
            });
            input.value = s.name;
            input.addEventListener('input', () => { s.name = input.value; s.error = null; update(); });
            input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); saveSetup(c, d); } });
            nameRow = h('label.field.station-name-field',
                h('span.field-label', { text: 'Name on charts' }), input, preview);
        }
        const list = h('div.source-fields');
        groupsOf(d.fields).forEach(([g, fields]) => {
            list.appendChild(h('div.source-group', h('div.source-group-title', { text: g }),
                ...fields.map(f => {
                    const cb = h('input', { type: 'checkbox', dataset: { field: f.key } });
                    cb.checked = s.picks.has(f.key);
                    cb.addEventListener('change', () => { if (cb.checked) s.picks.add(f.key); else s.picks.delete(f.key); update(); });
                    const val = h('span.source-val.tnum');
                    const patch = () => { const t = fmtValue(valueOf(c, d, f.key) || f); if (val.textContent !== t) val.textContent = t; };
                    patch();
                    c.patchers.push(patch);
                    return h('label.source-field', { title: f.description || '' }, cb, h('span.source-field-name', { text: f.label }), val);
                })));
        });
        const pickAll = (keys) => {
            s.picks = new Set(keys);
            list.querySelectorAll('input[data-field]').forEach(cb => { cb.checked = s.picks.has(cb.dataset.field); });
            update();
        };
        update();
        return h('div.station.is-new', { dataset: { id: d.id } },
            stationHead(c, d),
            h('p.station-intro', icon('info'), h('span', { text: 'Choose what to record from this station. Nothing is recorded until you do; the values are its latest reading.' })),
            nameRow,
            d.fields.length ? h('div.source-fields-head',
                h('span.field-label', { text: 'Readings to record' }),
                h('span.spacer'),
                h('span.station-quick',
                    h('button.btn.btn-ghost.btn-sm.pick-suggested', { type: 'button', onclick: () => pickAll(d.fields.filter(f => f.default).map(f => f.key)) }, 'Suggested'),
                    h('button.btn.btn-ghost.btn-sm.pick-all', { type: 'button', onclick: () => pickAll(d.fields.map(f => f.key)) }, 'All'),
                    h('button.btn.btn-ghost.btn-sm.pick-none', { type: 'button', onclick: () => pickAll([]) }, 'None'))) : null,
            d.fields.length ? list : h('p.hint.station-waiting', { text: d.missing
                ? 'It hasn’t reported in the last hour. Its readings show here once it does.'
                : 'Waiting for its first reading…' }),
            s.error ? callout('bad', 'alert-circle', s.error) : null,
            h('div.field-inline.station-setup-actions', go,
                T.stationField ? h('button.btn.btn-ghost.station-remove', { type: 'button', disabled: !!c.busy, onclick: () => removeStation(c, d.id) }, icon('x'), 'Remove') : null));
    }

    async function saveSetup(c, d) {
        const s = c.setup[d.id];
        if (!s || c.busy || !s.picks.size) return;
        const T = TYPES[c.st.type];
        const name = s.name.trim();
        const change = { fields: d.fields.map(f => f.key).filter(k => s.picks.has(k)) };
        if (!d.node_fixed && name !== d.node) change.node = name;
        c.busy = `setup:${d.id}`;
        s.error = null;
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { [T.stationsKey]: { [d.id]: change } }));
            delete c.setup[d.id];
            const now = (c.st.devices || []).find(x => x.id === d.id);
            C.toast(`Recording ${plural(change.fields.length, 'reading', 'readings')} as ${now ? now.node : name}`, 'success', 4000);
        } catch (e) {
            s.error = e.message;
        }
        c.busy = null;
        draw(c, true);
        if (host) schedule(1500);
    }

    // ------------------------------------------------------------ a station that's recording
    function renameButton(d) {
        return h('button.btn.btn-ghost.btn-sm.station-rename', {
            type: 'button', title: 'Rename this node (its series follow)',
            onclick: () => window.DataManager && window.DataManager.renameNode(d.node),
        }, icon('pencil'), 'Rename');
    }

    function station(c, d) {
        const T = TYPES[c.st.type];
        const count = h('span.subtle');
        const patch = () => {
            const cur = (c.st.devices || []).find(x => x.id === d.id) || d;
            count.textContent = cur.fields.length ? `${cur.recording} of ${cur.fields.length} readings recorded` : 'no readings yet';
        };
        patch();
        c.patchers.push(patch);
        const listId = `source-fields-${c.id}-${d.id}`.replace(/[^A-Za-z0-9_-]/g, '-');
        const list = h('div.source-fields', { id: listId });
        groupsOf(d.fields).forEach(([g, fields]) => {
            list.appendChild(h('div.source-group', h('div.source-group-title', { text: g }), ...fields.map(f => fieldRow(c, d, f))));
        });
        // the checklist folds away once a station records (collapsed to start with): it's long, and set up already
        const hint = h('span.hint', { text: 'Unticking one stops recording it; what’s recorded stays.' });
        const toggle = h('button.source-fields-toggle', {
            type: 'button', 'aria-controls': listId,
            onclick: () => { c.fieldsOpen[d.id] = !c.fieldsOpen[d.id]; fold(); },
        }, icon('chevron-down', 'collapse-arrow'), h('span.field-label', { text: 'Readings to record' }));
        const head = h('div.source-fields-head', toggle, hint);
        const fold = () => {
            const open = !!c.fieldsOpen[d.id];
            toggle.setAttribute('aria-expanded', String(open));
            head.classList.toggle('collapsed', !open);
            list.hidden = !open;
            hint.hidden = !open;
        };
        fold();
        return h('div.station', { dataset: { id: d.id } },
            stationHead(c, d),
            h('div.station-node',
                icon('radio'),
                h('span.station-node-text', 'On charts as ', h('b.station-node-name', { text: d.node }), ' · ', count),
                h('span.station-node-actions',
                    renameButton(d),
                    h('button.btn.btn-ghost.btn-sm.station-remove', {
                        type: 'button', disabled: !!c.busy,
                        title: T.stationField ? 'Stop recording this station and take it off the list (what’s recorded stays)' : 'Stop recording this station (what’s recorded stays)',
                        onclick: () => (T.stationField ? removeStation(c, d.id) : stopStation(c, d.id)),
                    }, icon(T.removeIcon), T.removeLabel))),
            d.fields.length ? head : null,
            d.fields.length ? list : h('p.hint.station-waiting', { text: d.missing
                ? 'It hasn’t reported in the last hour. Its readings show here once it does.'
                : 'Waiting for its first reading…' }));
    }

    function fieldRow(c, d, f) {
        const cb = h('input', { type: 'checkbox', dataset: { field: f.key } });
        cb.checked = f.recording;
        cb.addEventListener('change', () => {
            f.recording = cb.checked;                      // optimistic: polls hold off until it's saved
            clearTimeout(c.saveTimer);
            c.saveTimer = setTimeout(() => saveFields(c, d.id, d.fields.filter(x => x.recording).map(x => x.key)), 450);
        });
        const val = h('span.source-val.tnum');
        const patch = () => {
            const text = fmtValue(valueOf(c, d, f.key) || f);
            if (val.textContent !== text) val.textContent = text;
        };
        patch();
        c.patchers.push(patch);
        return h('label.source-field', { title: [f.description, f.series_id].filter(Boolean).join('\n') },
            cb, h('span.source-field-name', { text: f.label }), val);
    }

    async function saveFields(c, id, fields) {
        clearTimeout(c.saveTimer);
        c.saveTimer = null;
        c.busy = 'fields';
        try {
            setStatus(c, await send('PUT', urlOf(c), { [TYPES[c.st.type].stationsKey]: { [id]: { fields } } }));
        } catch (e) {
            C.toast(e.message, 'error', 6000);
            c.busy = null;
            c.sig = '';
            refresh();
            return;
        }
        c.busy = null;
        draw(c);
    }

    async function stopStation(c, id) {
        if (c.busy) return;
        c.busy = 'stop';
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { devices: { [id]: { fields: null } } }));
            C.toast('Stopped recording it', 'info', 3500);
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        draw(c, true);
    }

    // ------------------------------------------------------------ stations (Weather Underground)
    function addStation(c) {
        const st = c.st;
        if ((st.stations || []).length >= (st.max_stations || 4)) return null;
        if (!c.adding) {
            return h('div.source-add', h('button.btn.btn-ghost.btn-sm.source-add-open', {
                type: 'button', disabled: !!c.busy,
                onclick: () => {
                    c.adding = true;
                    c.addError = null;
                    draw(c, true);
                    const i = c.el.querySelector('.source-add input');
                    if (i) i.focus();
                },
            }, icon('plus'), 'Add another station'));
        }
        const input = h('input.input.mono.source-add-station', {
            type: 'text', placeholder: 'Station ID, e.g. KMTKALIS335', maxlength: '24',
            autocomplete: 'off', spellcheck: 'false', autocapitalize: 'characters', 'aria-label': 'Station ID',
        });
        input.value = c.addDraft;
        input.addEventListener('input', () => { c.addDraft = input.value; });
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); saveStation(c); }
            if (e.key === 'Escape') { e.stopPropagation(); c.adding = false; c.addDraft = ''; draw(c, true); }
        });
        const working = c.busy === 'add';
        return h('div.source-add',
            h('div.field-inline',
                input,
                h('button.btn.source-add-save', { type: 'button', disabled: !!c.busy, onclick: () => saveStation(c) },
                    icon(working ? 'refresh' : 'plus', working ? 'spin' : ''), working ? 'Checking…' : 'Add'),
                h('button.btn.btn-ghost', { type: 'button', disabled: !!c.busy, onclick: () => { c.adding = false; c.addDraft = ''; c.addError = null; draw(c, true); } }, 'Cancel')),
            c.addError ? callout('bad', 'alert-circle', c.addError) : null);
    }

    async function saveStation(c) {
        const id = c.addDraft.trim();
        if (!id || c.busy) return;
        c.busy = 'add';
        c.addError = null;
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { stations: { [id]: {} } }));
            c.adding = false;
            c.addDraft = '';
        } catch (e) {
            c.addError = e.message;
        }
        c.busy = null;
        draw(c, true);
        if (host && !c.addError) schedule(1500);
    }

    async function removeStation(c, id) {
        if (c.busy) return;
        c.busy = 'remove-station';
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { stations: { [id]: null } }));
            delete c.setup[id];
            C.toast(`Stopped recording ${id}`, 'info', 3500);
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        draw(c, true);
    }

    // ------------------------------------------------------------ polling period (Weather Underground)
    function pollRow(c) {
        const p = c.st.poll;
        const n = Math.max(1, (c.st.stations || []).length);
        const input = h('input.input.tnum.source-poll-minutes', {
            type: 'number', min: String(p.min), max: String(p.max), step: '1', inputmode: 'numeric',
            'aria-label': 'Minutes between checks', disabled: c.busy === 'poll',
        });
        input.value = c.pollDraft != null ? c.pollDraft : String(p.minutes);
        input.addEventListener('input', () => { c.pollDraft = input.value; });
        input.addEventListener('change', () => savePoll(c, input.value));
        input.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') { e.preventDefault(); savePoll(c, input.value); }
            if (e.key === 'Escape' && c.pollDraft != null) { e.preventDefault(); e.stopPropagation(); c.pollDraft = null; c.pollError = null; draw(c, true); }
        });
        const usage = h('span.hint.source-poll-usage');
        const patch = () => {
            const q = c.st.poll;
            if (!q) return;
            const text = `${plural(q.per_day, 'request', 'requests')} a day of the ${q.max_per_day.toLocaleString()} Weather Underground allows `
                + `(${q.used_24h.toLocaleString()} in the last 24 hours). Every ${plural(q.min, 'minute', 'minutes')} at the fastest `
                + `with ${plural(n, 'station', 'stations')}${q.saved == null ? '' : `; ${q.default} is the default`}.`;
            if (usage.textContent !== text) usage.textContent = text;
        };
        patch();
        c.patchers.push(patch);
        return h('div.source-poll',
            h('div.field-row',
                h('div.field-text', h('span.field-label', { text: 'Check for new readings' }), usage),
                h('div.field-inline',
                    h('span.subtle', { text: 'every' }), input, h('span.subtle', { text: 'min' }),
                    p.saved != null ? h('button.btn.btn-ghost.btn-sm.source-poll-default', {
                        type: 'button', disabled: !!c.busy, title: `Back to every ${p.default} minutes`, onclick: () => savePoll(c, null),
                    }, 'Default') : null)),
            c.pollError ? callout('bad', 'alert-circle', c.pollError) : null);
    }

    async function savePoll(c, value) {
        if (c.busy) return;
        const minutes = value === null ? null : Number(String(value).trim());
        if (minutes !== null && String(value).trim() === '') return;
        if (minutes !== null && minutes === c.st.poll.minutes && c.st.poll.saved != null) {
            c.pollDraft = null;
            c.pollError = null;
            draw(c, true);
            return;
        }
        c.busy = 'poll';
        c.pollError = null;
        draw(c, true);
        try {
            setStatus(c, await send('PUT', urlOf(c), { poll_minutes: minutes }));
            c.pollDraft = null;
            C.toast(`Checking every ${plural(c.st.poll.minutes, 'minute', 'minutes')}`, 'success', 2500);
        } catch (e) {
            c.pollError = e.message;
        }
        c.busy = null;
        draw(c, true);
    }

    // ------------------------------------------------------------ history
    function history(c) {
        const T = TYPES[c.st.type];
        const sel = h('select.select.source-days', { 'aria-label': 'How far back' },
            DAY_CHOICES.map(([n, label]) => h('option', { value: String(n), text: label })));
        sel.value = String(c.days);
        sel.addEventListener('change', () => { c.days = Number(sel.value); });
        const running = !!(c.st.backfill && c.st.backfill.running);
        const btn = h('button.btn.source-fetch', { type: 'button', disabled: running || !!c.busy, onclick: () => startHistory(c) }, icon('history'), 'Fetch');
        const status = h('div.source-history-status');
        const patch = () => {
            const b = c.st.backfill;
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
                const wait = b.waiting_until
                    ? ` · waiting for the day’s requests, carries on at ${new Date(b.waiting_until * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`
                    : '';
                text.textContent = `Fetching history: ${b.done} of ${plural(b.total, 'day', 'days')} · ${plural(b.samples, 'sample', 'samples')}${wait}`;
                return;
            }
            C.clear(status).appendChild(b.error
                ? callout('bad', 'alert-circle', `History stopped: ${b.error}`)
                : callout('ok', 'check-circle', `Fetched ${plural(b.days, 'day', 'days')} of history: ${plural(b.samples, 'sample', 'samples')}, ${ago(b.finished_at)}.`));
        };
        patch();
        c.patchers.push(patch);
        return h('div.source-history',
            h('div.field-row',
                h('div.field-text',
                    h('span.field-label', { text: 'Fill in history' }),
                    h('span.hint', { text: `${T.historyHint} Only the readings you record are fetched.` })),
                h('div.field-inline', sel, btn)),
            status);
    }

    async function startHistory(c) {
        if (c.busy) return;
        c.busy = 'history';
        draw(c, true);
        try {
            const r = await send('POST', `${urlOf(c)}/backfill`, { days: c.days });
            c.st.backfill = r.backfill;
        } catch (e) {
            C.toast(e.message, 'error', 6000);
        }
        c.busy = null;
        draw(c, true);
        if (host) schedule(POLL_FAST_MS);
    }

    window.DataSources = {
        render, stop, refresh,
        _state: () => ({ list, adding, newPlace, places: Object.fromEntries([...placeCards].map(([id, pc]) => [id, { busy: pc.busy, editing: pc.editing, error: pc.error }])), cards: Object.fromEntries([...cards].map(([id, c]) => [id, { st: c.st, busy: c.busy, editing: c.editing }])) }),
    };
})();
