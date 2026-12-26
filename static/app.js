/**
 * Cockpit app shell — shared by every page (loaded before the page script).
 *
 * Provides window.Cockpit:
 *   prefs/theme     theme, accent, background effect (incl. matrix rain), density
 *   dom helpers     h(), icon(), clear(), morph()
 *   format          bytes, duration, relative time, humanizeName, severity
 *   ui              toast(), openModal()/closeModal(), confirm(), setConnection()
 *   settings        the Settings dialog shell: tabs + the global Appearance panel
 *   layout mode     "Customize" (edit) mode toggle + reset
 *   sparkline()     tiny inline-SVG trend lines
 *
 * Also keeps a few legacy globals the page scripts (and tests) call:
 * showToast(), openSettingsModal()/closeSettingsModal() (pages override the
 * open function to populate their own fields first).
 *
 * The inline boot script in templates/base.html applies the saved theme
 * before first paint; this module owns changing it afterwards. Keep the two
 * in sync (storage keys + defaults).
 */
(function () {
    'use strict';

    const root = document.documentElement;

    // ------------------------------------------------------------ storage
    const store = {
        get(key, fallback = null) {
            try {
                const v = localStorage.getItem(key);
                return v === null ? fallback : v;
            } catch (e) {
                return fallback;
            }
        },
        set(key, value) {
            try { localStorage.setItem(key, String(value)); } catch (e) { /* private mode */ }
        },
        remove(key) {
            try { localStorage.removeItem(key); } catch (e) { /* ignore */ }
        },
        getJSON(key, fallback = null) {
            const raw = store.get(key);
            if (raw === null) return fallback;
            try { return JSON.parse(raw); } catch (e) { return fallback; }
        },
        setJSON(key, value) {
            store.set(key, JSON.stringify(value));
        },
        keys() {
            try { return Object.keys(localStorage); } catch (e) { return []; }
        },
    };

    // ------------------------------------------------------ boot responses
    /**
     * The page's first GETs, answered by the server inside the HTML
     * (<script id="cockpit-boot">, routes/boot.py): {url: JSON body}. Each body
     * is handed to the FIRST request for its URL (fetchJSON, the sync pull,
     * the renames check), so the first render needs no round trip; it's then
     * forgotten, and later requests (refreshes, polls) go to the network.
     * Answers expire BOOT_TTL_MS after the HTML arrived: they're a snapshot,
     * and a first request made later (say, sync switched on an hour in) must
     * not get hour-old state. Without the element (tests' static pages, an old
     * server) every request just goes to the network as before.
     */
    const BOOT_TTL_MS = 30000;
    const bootResponses = (function () {
        try {
            const el = document.getElementById('cockpit-boot');
            return el ? JSON.parse(el.textContent) || {} : {};
        } catch (e) {
            return {};
        }
    })();

    function bootAge() {
        try {
            const nav = performance.getEntriesByType('navigation')[0];
            return performance.now() - ((nav && nav.responseEnd) || 0);
        } catch (e) {
            return 0;
        }
    }

    function takeBoot(url) {
        if (!Object.prototype.hasOwnProperty.call(bootResponses, url)) return undefined;
        if (bootAge() > BOOT_TTL_MS) {
            Object.keys(bootResponses).forEach(k => delete bootResponses[k]);
            return undefined;
        }
        const body = bootResponses[url];
        delete bootResponses[url];
        return body;
    }

    // ----------------------------------------------------- device class
    /**
     * 'compact' (phones) or 'full' (everything else) — picks which layout a
     * page uses (static/layout.js). Decided by the screen, not the user agent
     * (iPads report desktop Safari): the same 760px breakpoint where the phone
     * tab bar appears, plus phones held in landscape. Fixed for the life of
     * the page so resizing a desktop window never swaps layouts mid-session.
     */
    const DEVICE_CLASS = (function () {
        try {
            return window.matchMedia('(max-width: 760px), (pointer: coarse) and (max-height: 500px)').matches ? 'compact' : 'full';
        } catch (e) {
            return 'full';
        }
    })();

    function deviceClass() {
        return DEVICE_CLASS;
    }

    /**
     * Layouts used to be one per page for every device
     * (cockpit.layout.<page>.<key>). They become the desktop ('full') layout;
     * phones start from it until customized. Runs after the first sync pull,
     * and the renames sync, so every device converges.
     */
    function migrateLayoutKeys() {
        let ls;
        try { ls = window.localStorage; } catch (e) { return; }
        if (!ls) return;
        const old = [];
        for (let i = 0; i < ls.length; i++) {
            const k = ls.key(i);
            if (!k || !k.startsWith('cockpit.layout.')) continue;
            const seg = k.slice('cockpit.layout.'.length).split('.')[0];
            if (seg !== 'full' && seg !== 'compact') old.push(k);
        }
        old.forEach(k => {
            const next = 'cockpit.layout.full.' + k.slice('cockpit.layout.'.length);
            if (ls.getItem(next) === null) ls.setItem(next, ls.getItem(k));
            ls.removeItem(k);
        });
    }

    // ------------------------------------------------- series renames
    /**
     * Data management can rename series ids (a node rename / merge). Saved
     * references — chart configs (series + per-series colors) and the Monitor's
     * sensor picks — are remapped here from the server's rename log, once per
     * device (cockpit.renames.seq, not synced), before any page starts. Writes
     * go through localStorage, so synced keys propagate like any other edit.
     */
    function remapIdList(ids, map) {
        const out = [];
        (ids || []).forEach(id => {
            const next = map[id] || id;
            if (!out.includes(next)) out.push(next);
        });
        return out;
    }

    /** An object keyed by series id, renamed (a value already under the new name wins). */
    function remapKeys(obj, map) {
        const out = {};
        Object.keys(obj).forEach(id => {
            const next = map[id] || id;
            if (!(next in out) || id === next) out[next] = obj[id];
        });
        return out;
    }

    /** A chart's analyses (static/analysis.js): the series each is of, and any its
     *  settings name (a battery's curve recorded from another node). A merge can
     *  leave two that ask the same of one series; the first stays. */
    function remapAnalyses(list, map) {
        const seen = new Set();
        const id = (v) => (typeof v === 'string' && Object.prototype.hasOwnProperty.call(map, v) ? map[v] : v);
        return list.map(a => {
            if (!a || typeof a !== 'object') return a;
            const params = {};
            Object.keys(a.params || {}).forEach(k => { params[k] = id(a.params[k]); });
            return Object.assign({}, a, { seriesId: id(a.seriesId), params });
        }).filter(a => {
            const p = a && a.params;
            const k = a && JSON.stringify([a.type, a.seriesId, Object.keys(p).sort().map(n => [n, p[n]])]);
            return k && !seen.has(k) && seen.add(k);
        });
    }

    function applySeriesRenameMap(map) {
        let ls;
        try { ls = window.localStorage; } catch (e) { return false; }
        if (!ls || !Object.keys(map).length) return false;
        let changed = false;
        try {
            const charts = JSON.parse(ls.getItem('chartConfigs') || 'null');
            if (Array.isArray(charts)) {
                let touched = false;
                charts.forEach(c => {
                    if (!c || !Array.isArray(c.seriesIds)) return;
                    const ids = remapIdList(c.seriesIds, map);
                    if (JSON.stringify(ids) !== JSON.stringify(c.seriesIds)) { c.seriesIds = ids; touched = true; }
                    ['colors', 'gradients'].forEach((key) => {
                        if (!c[key]) return;
                        const next = remapKeys(c[key], map);
                        if (JSON.stringify(next) !== JSON.stringify(c[key])) { c[key] = next; touched = true; }
                    });
                    if (Array.isArray(c.analyses)) {
                        const next = remapAnalyses(c.analyses, map);
                        if (JSON.stringify(next) !== JSON.stringify(c.analyses)) { c.analyses = next; touched = true; }
                    }
                });
                if (touched) { ls.setItem('chartConfigs', JSON.stringify(charts)); changed = true; }
            }
        } catch (e) { /* unreadable: leave it */ }
        ['monitor.sensorColors', 'monitor.sensorGradients'].forEach((key) => {
            try {
                const all = JSON.parse(ls.getItem(key) || 'null');
                if (!all || typeof all !== 'object' || Array.isArray(all)) return;
                const next = remapKeys(all, map);
                if (JSON.stringify(next) !== JSON.stringify(all)) { ls.setItem(key, JSON.stringify(next)); changed = true; }
            } catch (e) { /* unreadable: leave it */ }
        });
        try {
            const sensors = JSON.parse(ls.getItem('selectedSensors') || 'null');
            if (Array.isArray(sensors)) {
                const ids = remapIdList(sensors, map);
                if (JSON.stringify(ids) !== JSON.stringify(sensors)) { ls.setItem('selectedSensors', JSON.stringify(ids)); changed = true; }
            }
        } catch (e) { /* ignore */ }
        return changed;
    }

    async function applySeriesRenames() {
        const since = parseInt(store.get('cockpit.renames.seq'), 10) || 0;
        let renames;
        const booted = takeBoot('/api/timeseries/renames'); // the whole log (it's small): keep what's newer
        try {
            renames = booted
                ? (booted.renames || []).filter(r => r.seq > since)
                : (await fetchJSON(`/api/timeseries/renames?since=${since}`, { cache: 'no-store' }, 3000)).renames || [];
        } catch (e) {
            return false; // offline: try again next load
        }
        if (!renames.length) return false;
        const map = {};
        renames.forEach(r => {
            Object.keys(map).forEach(k => { if (map[k] === r.old_id) map[k] = r.new_id; }); // chains a->b->c
            map[r.old_id] = r.new_id;
        });
        const changed = applySeriesRenameMap(map);
        store.set('cockpit.renames.seq', String(renames[renames.length - 1].seq));
        return changed;
    }

    // ------------------------------------------------- cross-device sync
    /**
     * Layouts, chart configs, sensor picks and page settings follow you
     * between devices: localStorage stays the working copy (all reads remain
     * synchronous), and the keys below are mirrored to /api/ui_state
     * (utils/ui_state.py). Appearance (theme, accent, background, density)
     * deliberately stays per device — a phone may want Light while the wall
     * display runs Matrix.
     *
     *  - Writes: Storage.prototype.setItem/removeItem are wrapped, so every
     *    existing write path (Cockpit.store, layout.js, ...) is captured
     *    without changes; synced keys are batched and POSTed after 600ms.
     *  - Reads: Cockpit.ready resolves after the first pull (or 2.5s, so a
     *    slow server never blocks the page); page scripts init after it.
     *    Server values win, except keys with an unsent local edit. A synced
     *    key the server no longer has is deleted locally only if this device
     *    has seen it on the server before (so a "Reset layout" elsewhere
     *    propagates), otherwise it's uploaded (first sync of this device).
     *  - Later changes from other devices arrive on tab focus (and live on the
     *    dashboard via the `ui_state_changed` socket event) and offer a reload.
     */
    const SYNC_EXACT = new Set([
        'chartConfigs', 'autoRefreshEnabled', 'autoRefreshRate', 'maxDatapoints', 'smoothingEnabled',
        'downsampleAlgorithm', 'selectedSensors', 'sensorUpdateInterval', 'sensorMinmaxHours',
        'stockSymbols', 'stockNames', 'stockDateRange', 'stockMaxDataPoints', 'weatherLocation',
        'automationOutputFontSize', 'cockpit.confirmStops', 'cockpit.clock24h', 'cockpit.clockSeconds',
        'cockpit.charts.range', 'cockpit.charts.ahead', 'monitor.sensorColors', 'monitor.sensorGradients',
    ]);
    const SYNC_PREFIXES = ['cockpit.layout.', 'cockpit.history.'];

    function isSyncedKey(k) {
        return SYNC_EXACT.has(k) || SYNC_PREFIXES.some(p => k.startsWith(p));
    }

    const sync = (function () {
        const ORIGIN = Math.random().toString(36).slice(2, 10);
        const pending = { set: {}, remove: new Set() };
        let applying = false;
        let timer = null;
        let flushing = null;
        let retryDelay = 2000;
        let ls = null;
        try { ls = window.localStorage; } catch (e) { ls = null; }
        const ProtoSet = window.Storage && Storage.prototype.setItem;
        const ProtoRemove = window.Storage && Storage.prototype.removeItem;

        function enabled() {
            try { return !!ls && ls.getItem('cockpit.sync.enabled') !== 'false'; } catch (e) { return false; }
        }

        function schedule(ms) {
            clearTimeout(timer);
            timer = setTimeout(flush, ms === undefined ? 600 : ms);
        }

        if (ls && ProtoSet) {
            Storage.prototype.setItem = function (k, v) {
                ProtoSet.call(this, k, v);
                if (this === ls && !applying && isSyncedKey(String(k)) && enabled()) {
                    pending.set[k] = String(v);
                    pending.remove.delete(k);
                    schedule();
                }
            };
            Storage.prototype.removeItem = function (k) {
                ProtoRemove.call(this, k);
                if (this === ls && !applying && isSyncedKey(String(k)) && enabled()) {
                    delete pending.set[k];
                    pending.remove.add(k);
                    schedule();
                }
            };
        }

        function known() {
            try { return new Set(JSON.parse(ls.getItem('cockpit.sync.known') || '[]')); } catch (e) { return new Set(); }
        }

        function saveKnown(set) {
            try { ProtoSet.call(ls, 'cockpit.sync.known', JSON.stringify([...set])); } catch (e) { /* ignore */ }
        }

        function hasPending() {
            return Object.keys(pending.set).length > 0 || pending.remove.size > 0;
        }

        function payload() {
            return { set: Object.assign({}, pending.set), remove: [...pending.remove], origin: ORIGIN };
        }

        async function flush() {
            clearTimeout(timer);
            if (!enabled() || !hasPending()) return;
            if (flushing) return flushing;
            const body = payload();
            pending.set = {};
            pending.remove = new Set();
            flushing = (async () => {
                try {
                    const resp = await fetch('/api/ui_state', {
                        method: 'POST',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(body),
                    });
                    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                    const res = await resp.json();
                    const k = known();
                    Object.keys(body.set).forEach(key => k.add(key));
                    body.remove.forEach(key => k.delete(key));
                    saveKnown(k);
                    if (res && typeof res.revision === 'number') ProtoSet.call(ls, 'cockpit.sync.revision', String(res.revision));
                    retryDelay = 2000;
                } catch (e) {
                    // Put the batch back (newer edits win) and retry with backoff
                    Object.keys(body.set).forEach(key => {
                        if (!(key in pending.set) && !pending.remove.has(key)) pending.set[key] = body.set[key];
                    });
                    body.remove.forEach(key => { if (!(key in pending.set)) pending.remove.add(key); });
                    retryDelay = Math.min(retryDelay * 2, 60000);
                    schedule(retryDelay);
                } finally {
                    flushing = null;
                }
            })();
            return flushing;
        }

        /** Pull server state into localStorage; resolves to the list of keys that changed locally. */
        async function pull() {
            if (!enabled()) return [];
            let server = takeBoot('/api/ui_state'); // the first pull: answered in the page
            if (server === undefined) {
                const resp = await fetch('/api/ui_state', { cache: 'no-store' });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                server = await resp.json();
            }
            const values = (server && server.values) || {};
            const seen = known();
            const changed = [];
            applying = true;
            try {
                Object.keys(values).forEach(k => {
                    if (!isSyncedKey(k) || k in pending.set || pending.remove.has(k)) return;
                    if (ls.getItem(k) !== values[k]) {
                        ProtoSet.call(ls, k, values[k]);
                        changed.push(k);
                    }
                });
                for (let i = 0; i < ls.length; i++) {
                    const k = ls.key(i);
                    if (!k || !isSyncedKey(k) || k in values || k in pending.set) continue;
                    if (seen.has(k)) {
                        changed.push(k); // removed on another device
                    } else {
                        pending.set[k] = ls.getItem(k); // never synced from this device: upload
                    }
                }
                changed.filter(k => !(k in values)).forEach(k => ProtoRemove.call(ls, k));
            } finally {
                applying = false;
            }
            const now = new Set(Object.keys(values));
            Object.keys(pending.set).forEach(k => now.add(k));
            saveKnown(now);
            if (typeof server.revision === 'number') ProtoSet.call(ls, 'cockpit.sync.revision', String(server.revision));
            if (hasPending()) schedule(50);
            return changed;
        }

        const ready = new Promise(resolve => {
            const done = () => { migrateLayoutKeys(); resolve(); };
            if (!ls || !enabled()) { done(); return; }
            let settled = false;
            const finish = () => { if (!settled) { settled = true; done(); } };
            const t = setTimeout(finish, 2500);
            pull().catch(() => []).then(() => { clearTimeout(t); finish(); });
        });

        let readySettled = false;
        ready.then(() => { readySettled = true; });

        /** Another device changed something: pull and offer a reload if it matters here. */
        async function refreshFromServer() {
            if (!readySettled || !enabled()) return;
            let changed = [];
            try { changed = await pull(); } catch (e) { return; }
            if (!changed.length) return;
            const page = (document.body && document.body.dataset.page) || '';
            const mine = (cls) => `cockpit.layout.${cls}.${page}.`;
            const relevant = changed.some(k => !k.startsWith('cockpit.layout.') || k.startsWith(mine(DEVICE_CLASS))
                || (DEVICE_CLASS === 'compact' && k.startsWith(mine('full'))));
            if (relevant) {
                toast('Layout or settings changed on another device', 'info', 10000, { label: 'Reload', run: () => location.reload() });
            }
        }

        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'visible') refreshFromServer();
            else if (hasPending()) flush();
        });
        window.addEventListener('pagehide', () => {
            if (!hasPending() || !enabled() || !navigator.sendBeacon) return;
            try {
                navigator.sendBeacon('/api/ui_state', new Blob([JSON.stringify(payload())], { type: 'application/json' }));
            } catch (e) { /* best effort */ }
        });

        return {
            ready, flush, pull, refreshFromServer, enabled, origin: ORIGIN,
            setEnabled(on) {
                try { ProtoSet.call(ls, 'cockpit.sync.enabled', on ? 'true' : 'false'); } catch (e) { /* ignore */ }
                if (on) refreshFromServer();
            },
            /** socket `ui_state_changed` handler (dashboard) */
            onRemoteChange(evt) {
                if (!evt || evt.origin === ORIGIN) return;
                refreshFromServer();
            },
            isSyncedKey,
        };
    })();

    // ---------------------------------------------------------------- DOM
    const SVG_NS = 'http://www.w3.org/2000/svg';

    /** <svg class="icon"><use href="#i-NAME"/></svg> */
    function icon(name, cls) {
        const svg = document.createElementNS(SVG_NS, 'svg');
        svg.setAttribute('class', 'icon' + (cls ? ' ' + cls : ''));
        svg.setAttribute('aria-hidden', 'true');
        const use = document.createElementNS(SVG_NS, 'use');
        use.setAttribute('href', '#i-' + name);
        svg.appendChild(use);
        return svg;
    }

    /**
     * Hyperscript: h('div.card.widget#id', {attrs}, children...).
     * Text children are always set as text (never parsed as HTML), so config
     * strings can't inject markup. Attribute keys starting with "on" become
     * listeners; `dataset`/`style` take objects; `class` appends.
     */
    function h(spec, attrs, ...children) {
        const m = /^([a-z0-9-]+)?((?:[.#][\w-]+)*)$/i.exec(spec) || [];
        const el = document.createElement(m[1] || 'div');
        (m[2] || '').replace(/([.#])([\w-]+)/g, (_, kind, name) => {
            if (kind === '.') el.classList.add(name); else el.id = name;
            return '';
        });
        if (attrs && (typeof attrs !== 'object' || attrs instanceof Node || Array.isArray(attrs))) {
            children.unshift(attrs);
            attrs = null;
        }
        if (attrs) {
            Object.keys(attrs).forEach(k => {
                const v = attrs[k];
                if (v === null || v === undefined || v === false) return;
                if (k === 'class') {
                    String(v).split(/\s+/).filter(Boolean).forEach(c => el.classList.add(c));
                } else if (k === 'dataset') {
                    Object.assign(el.dataset, v);
                } else if (k === 'style' && typeof v === 'object') {
                    Object.keys(v).forEach(p => {
                        if (p.startsWith('--')) el.style.setProperty(p, v[p]);
                        else el.style[p] = v[p];
                    });
                } else if (k.startsWith('on') && typeof v === 'function') {
                    el.addEventListener(k.slice(2).toLowerCase(), v);
                } else if (k === 'text') {
                    el.textContent = v;
                } else if (v === true) {
                    el.setAttribute(k, '');
                } else {
                    el.setAttribute(k, v);
                }
            });
        }
        appendChildren(el, children);
        return el;
    }

    function appendChildren(el, children) {
        children.forEach(c => {
            if (c === null || c === undefined || c === false) return;
            if (Array.isArray(c)) appendChildren(el, c);
            else if (c instanceof Node) el.appendChild(c);
            else el.appendChild(document.createTextNode(String(c)));
        });
    }

    function clear(el) {
        while (el && el.firstChild) el.removeChild(el.firstChild);
        return el;
    }

    /**
     * Put `next` (freshly built nodes, e.g. from h()) into `parent` by editing
     * what's there: a text node's value is set in place, an element of the same
     * tag (and data-key) keeps its node and gets the new attributes and
     * children, anything else is inserted before the old node, and only the
     * leftovers are removed, last. So a refresh never empties a container
     * while it rebuilds it: iOS clamped the scroll position to the page's
     * momentarily shorter height whenever a periodic update did
     * clear-then-refill (Monitor's Claude card, 2026-12-20: the reader at the
     * bottom of the page moved up ~225px every minute), and an update whose
     * text didn't change touches nothing. Event handlers aren't copied: use
     * it for displays, or give interactive elements a data-key per instance.
     */
    function morph(parent, next) {
        next = (Array.isArray(next) ? next : [next]).filter(n => n !== null && n !== undefined && n !== false)
            .map(n => (n instanceof Node ? n : document.createTextNode(String(n))));
        next.forEach((want, i) => {
            const have = parent.childNodes[i];
            if (!have) parent.appendChild(want);
            else if (sameNode(have, want)) patchNode(have, want);
            else parent.insertBefore(want, have);
        });
        while (parent.childNodes.length > next.length) parent.removeChild(parent.lastChild);
        return parent;
    }

    function sameNode(a, b) {
        if (a.nodeType !== b.nodeType || a.nodeName !== b.nodeName) return false;
        return a.nodeType !== 1 || a.getAttribute('data-key') === b.getAttribute('data-key');
    }

    function patchNode(have, want) {
        if (have.nodeType !== 1) {
            if (have.nodeValue !== want.nodeValue) have.nodeValue = want.nodeValue;
            return;
        }
        for (const { name, value } of Array.from(want.attributes)) {
            if (have.getAttribute(name) !== value) have.setAttribute(name, value);
        }
        for (const { name } of Array.from(have.attributes)) {
            if (!want.hasAttribute(name)) have.removeAttribute(name);
        }
        morph(have, Array.from(want.childNodes));
    }

    // ------------------------------------------------------------- format
    function formatBytes(bytes) {
        if (bytes === null || bytes === undefined || isNaN(bytes)) return '';
        const units = ['B', 'KB', 'MB', 'GB', 'TB'];
        let v = Number(bytes);
        let i = 0;
        while (v >= 1024 && i < units.length - 1) {
            v /= 1024;
            i++;
        }
        return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
    }

    function formatDuration(totalSeconds) {
        let s = Math.max(0, Math.floor(totalSeconds || 0));
        const d = Math.floor(s / 86400); s -= d * 86400;
        const hr = Math.floor(s / 3600); s -= hr * 3600;
        const m = Math.floor(s / 60); s -= m * 60;
        if (d) return `${d}d ${hr}h`;
        if (hr) return `${hr}h ${m}m`;
        if (m) return `${m}m ${s}s`;
        return `${s}s`;
    }

    /** "12s ago", "4m ago", "3h ago", "Mon 14:02" */
    function formatAgo(date) {
        const t = date instanceof Date ? date.getTime() : Number(date);
        if (!t) return '';
        const sec = Math.round((Date.now() - t) / 1000);
        if (sec < 5) return 'just now';
        if (sec < 60) return `${sec}s ago`;
        if (sec < 3600) return `${Math.floor(sec / 60)}m ago`;
        if (sec < 86400) return `${Math.floor(sec / 3600)}h ago`;
        return new Date(t).toLocaleString([], { weekday: 'short', hour: 'numeric', minute: '2-digit' });
    }

    function formatClock(date) {
        return (date instanceof Date ? date : new Date(date))
            .toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    }

    const ACRONYMS = new Set(['DLNA', 'SMB', 'NAS', 'PC', 'AI', 'AP', 'TS', 'API', 'CPU', 'GPU', 'USB',
        'VPN', 'DNS', 'LED', 'IP', 'SSH', 'TV', 'UI', 'HTTP', 'NFS', 'ID', 'RAM', 'OS', 'LAN', 'WAN', 'UPS']);

    /**
     * Config display names are often ALL CAPS ("SYNC MUSIC"); show them in
     * title case ("Sync Music") but keep acronyms. Mixed-case names are the
     * author's choice and are left alone.
     */
    function humanizeName(name) {
        const s = String(name || '');
        if (!/[A-Z]/.test(s) || s !== s.toUpperCase()) return s;
        return s.toLowerCase().replace(/[a-z0-9]+/g, (word) => {
            const up = word.toUpperCase();
            if (ACRONYMS.has(up)) return up;
            return word.charAt(0).toUpperCase() + word.slice(1);
        });
    }

    /** ok / warn / bad for a 0-100 utilization value */
    function severity(percent, warnAt = 70, badAt = 90) {
        if (percent >= badAt) return 'bad';
        if (percent >= warnAt) return 'warn';
        return 'ok';
    }

    // -------------------------------------------------------------- toast
    const TOAST_ICONS = { error: 'alert-circle', warning: 'alert-triangle', success: 'check-circle', info: 'info' };

    function toast(message, type = 'error', durationMs = 4000, action = null) {
        let container = document.getElementById('toast-container');
        if (!container) {
            container = h('div#toast-container', { role: 'status', 'aria-live': 'polite' });
            document.body.appendChild(container);
        }
        const el = h('div', { class: `toast toast-${type}` },
            icon(TOAST_ICONS[type] || 'info'), h('span.toast-text', { text: message }),
            action ? h('button.btn.btn-sm.btn-primary.toast-action', {
                type: 'button',
                onclick: (e) => { e.stopPropagation(); action.run(); },
            }, action.label) : null);
        container.appendChild(el);
        requestAnimationFrame(() => el.classList.add('toast-visible'));
        const remove = () => {
            el.classList.remove('toast-visible');
            setTimeout(() => el.remove(), 260);
        };
        el.addEventListener('click', remove);
        setTimeout(remove, durationMs);
        return el;
    }

    // -------------------------------------------------------------- modal
    const openStack = [];

    function modalEl(idOrEl) {
        return typeof idOrEl === 'string' ? document.getElementById(idOrEl) : idOrEl;
    }

    function openModal(idOrEl) {
        const modal = modalEl(idOrEl);
        if (!modal) return;
        if (!modal.classList.contains('open')) {
            modal.__returnFocus = document.activeElement;
            modal.classList.add('open');
            modal.style.display = '';
            openStack.push(modal);
            document.body.style.overflow = 'hidden';
        }
        modal.querySelectorAll(SCROLL_FADE_SELECTOR).forEach(el => scrollFades.refresh(el));
        // Focus the dialog so Esc/Tab work; not an input (keeps the keyboard down on phones)
        const content = modal.querySelector('.modal-content');
        if (content) {
            content.setAttribute('tabindex', '-1');
            content.focus({ preventScroll: true });
        }
    }

    function closeModal(idOrEl) {
        const modal = modalEl(idOrEl);
        if (!modal || !modal.classList.contains('open')) return;
        modal.classList.remove('open');
        modal.style.display = '';
        const i = openStack.indexOf(modal);
        if (i !== -1) openStack.splice(i, 1);
        if (!openStack.length) document.body.style.overflow = '';
        if (modal.__returnFocus && modal.__returnFocus.focus) {
            try { modal.__returnFocus.focus({ preventScroll: true }); } catch (e) { /* ignore */ }
        }
        modal.dispatchEvent(new CustomEvent('modal:close'));
    }

    function isModalOpen(idOrEl) {
        const modal = modalEl(idOrEl);
        return !!modal && modal.classList.contains('open');
    }

    document.addEventListener('keydown', (e) => {
        if (e.key === 'Escape' && openStack.length) {
            e.preventDefault();
            const top = openStack[openStack.length - 1];
            if (top.id === 'settingsModal') window.closeSettingsModal();
            else closeModal(top);
        }
    });

    // click on the backdrop (not the dialog) closes it, except a dialog marked
    // data-dismiss="x" (an editor, where a stray click would throw work away:
    // only its X, its own buttons and Escape close it)
    document.addEventListener('click', (e) => {
        const modal = e.target;
        if (modal && modal.classList && modal.classList.contains('modal') && modal.classList.contains('open')) {
            if (modal.id === 'confirmModal') return; // must answer
            if (modal.dataset.dismiss === 'x') return;
            if (modal.id === 'settingsModal') window.closeSettingsModal();
            else closeModal(modal);
        }
    });

    /**
     * Promise-based confirm dialog (replaces window.confirm, which iOS PWAs
     * suppress). Resolves true only on the confirm button.
     */
    /**
     * Promise<boolean> confirm dialog. `body` is plain text; `content` (a DOM
     * node) replaces it for a richer summary. `icon` names a sprite symbol,
     * `tone` the icon chip (default warn/accent by `danger`), `wide` gives
     * rich content room.
     */
    function confirmDialog({ title = 'Are you sure?', body = '', content = null, confirmLabel = 'Confirm', danger = true,
        icon: iconName = 'alert-triangle', tone = null, wide = false } = {}) {
        const modal = document.getElementById('confirmModal');
        if (!modal) return Promise.resolve(window.confirm(body ? `${title}\n\n${body}` : title));
        document.getElementById('confirm-title').textContent = title;
        const bodyEl = document.getElementById('confirm-body');
        if (content) clear(bodyEl).append(content);
        else bodyEl.textContent = body;
        bodyEl.classList.toggle('is-rich', !!content);
        modal.classList.toggle('confirm-wide', !!wide);
        const ok = document.getElementById('confirm-ok');
        const cancel = document.getElementById('confirm-cancel');
        const chip = document.getElementById('confirm-icon');
        ok.textContent = confirmLabel;
        ok.className = danger ? 'btn btn-danger-solid' : 'btn btn-primary';
        chip.className = 'icon-chip ' + (tone || (danger ? 'warn' : 'accent'));
        const use = chip.querySelector('use');
        if (use) use.setAttribute('href', `#i-${iconName}`);
        openModal(modal);
        // Irreversible ('bad') confirms start on Cancel, so a stray Enter can't delete
        setTimeout(() => (tone === 'bad' ? cancel : ok).focus(), 30);
        return new Promise(resolve => {
            const done = (answer) => {
                ok.removeEventListener('click', onOk);
                cancel.removeEventListener('click', onCancel);
                modal.removeEventListener('modal:close', onClose);
                closeModal(modal);
                resolve(answer);
            };
            const onOk = () => done(true);
            const onCancel = () => done(false);
            const onClose = () => done(false);
            ok.addEventListener('click', onOk);
            cancel.addEventListener('click', onCancel);
            modal.addEventListener('modal:close', onClose);
        });
    }

    // --------------------------------------------------------- connection
    let connState = null;

    /**
     * Header connection pill. state: 'live' | 'connecting' | 'offline' | 'ok'
     * ('ok' = data is flowing over plain HTTP polling, used by pages without
     * a socket).
     */
    function setConnection(state, label) {
        if (state === connState && !label) return;
        connState = state;
        const dot = document.getElementById('conn-dot');
        const text = document.getElementById('conn-label');
        const pill = document.getElementById('conn-pill');
        if (!dot || !text) return;
        const map = {
            live: ['dot ok live', 'Live'],
            ok: ['dot ok', 'Connected'],
            connecting: ['dot warn pulse', 'Connecting…'],
            offline: ['dot bad', 'Offline'],
        };
        const [cls, defLabel] = map[state] || map.connecting;
        dot.className = cls;
        text.textContent = label || defLabel;
        if (pill) pill.title = label || defLabel;
    }

    // ------------------------------------------------------- fetch helper
    /** fetch() + JSON with a timeout covering the body read. Throws on !ok. */
    async function fetchJSON(url, options = {}, timeoutMs = 15000) {
        if (!options.method || options.method.toUpperCase() === 'GET') {
            const booted = takeBoot(url);
            if (booted !== undefined) return booted;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), timeoutMs);
        try {
            const response = await fetch(url, Object.assign({}, options, { signal: controller.signal }));
            const text = await response.text();
            let body = null;
            try { body = text ? JSON.parse(text) : null; } catch (e) { /* not JSON */ }
            if (!response.ok) {
                const err = new Error((body && body.error) || `HTTP ${response.status}`);
                err.status = response.status;
                err.body = body;
                throw err;
            }
            return body;
        } finally {
            clearTimeout(timer);
        }
    }

    /**
     * Plotly, loaded on first use: resolves to window.Plotly. Pages don't load
     * it with a <script> tag, so a page never waits for 1 MB of charting
     * library before its own script runs (Monitor only needs it for the stocks
     * tile). Charts preloads the file in its <head>, so the download starts
     * with the HTML; this then just runs it. A failed load rejects, and the
     * next call tries again.
     */
    let plotlyLoading = null;
    function plotly() {
        if (window.Plotly) return Promise.resolve(window.Plotly);
        if (!plotlyLoading) {
            plotlyLoading = new Promise((resolve, reject) => {
                const meta = document.querySelector('meta[name="cockpit-plotly"]');
                const s = document.createElement('script');
                s.src = (meta && meta.content) || '/static/vendor/plotly-basic.min.js';
                s.onload = () => (window.Plotly ? resolve(window.Plotly) : reject(new Error('Plotly did not load')));
                s.onerror = () => reject(new Error('Plotly did not load'));
                document.head.appendChild(s);
            }).catch(err => {
                plotlyLoading = null;
                throw err;
            });
        }
        return plotlyLoading;
    }

    function postJSON(url, payload, timeoutMs) {
        return fetchJSON(url, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload || {}),
        }, timeoutMs);
    }

    // ----------------------------------------------------------- sparkline
    /**
     * Draw values into an <svg class="sparkline"> (viewBox 0 0 100 H). Keeps
     * a fixed y-range when min/max are given so bars don't "breathe".
     */
    function sparkline(svg, values, opts = {}) {
        if (!svg) return;
        // Write only what changed: redrawing identical data must not churn the DOM.
        const set = (el, name, v) => { if (el.getAttribute(name) !== v) el.setAttribute(name, v); };
        const W = 100;
        const H = opts.height || 36;
        set(svg, 'viewBox', `0 0 ${W} ${H}`);
        set(svg, 'preserveAspectRatio', 'none');
        let line = svg.querySelector('path.line');
        let area = svg.querySelector('path.area');
        if (!line) {
            area = document.createElementNS(SVG_NS, 'path');
            area.setAttribute('class', 'area');
            line = document.createElementNS(SVG_NS, 'path');
            line.setAttribute('class', 'line');
            svg.append(area, line);
        }
        const pts = (values || []).filter(v => typeof v === 'number' && isFinite(v));
        if (pts.length < 2) {
            set(line, 'd', '');
            set(area, 'd', '');
            return;
        }
        let min = opts.min !== undefined ? opts.min : Math.min(...pts);
        let max = opts.max !== undefined ? opts.max : Math.max(...pts);
        if (opts.max === undefined && opts.floorMax !== undefined) max = Math.max(max, opts.floorMax);
        if (max - min < 1e-9) { max = min + 1; }
        const pad = 2;
        const n = opts.capacity || pts.length;
        const step = W / Math.max(1, n - 1);
        const x0 = W - step * (pts.length - 1);
        const y = v => pad + (H - 2 * pad) * (1 - (v - min) / (max - min));
        let d = '';
        pts.forEach((v, i) => {
            d += (i ? 'L' : 'M') + (x0 + i * step).toFixed(2) + ' ' + y(v).toFixed(2);
        });
        set(line, 'd', d);
        set(area, 'd', `${d}L${W} ${H}L${x0.toFixed(2)} ${H}Z`);
    }

    // --------------------------------------------------------- value gradients
    /**
     * A line colored by its value: neutral at a split value, one color growing
     * stronger the further above it, another the further below (a rate of
     * change: greener the faster it rises, redder the faster it falls). A
     * gradient is {mid, span, up, down}: `mid` the split; `span` how far from
     * it the colors are full (null: at the data's own highest and lowest);
     * `up` / `down` a status color name (ok, bad, warn, info: they follow the
     * theme and the colorblind-safe status colors) or '#rrggbb'.
     *
     * It's drawn as one vertical SVG gradient in the chart's own y units, so a
     * point's color is its value wherever the line runs, at any zoom, with no
     * line per segment. Charts (charts.js paintGradients) and Monitor's
     * sensor tiles (monitor.js) draw it; the color picker edits it.
     */
    const gradients = (function () {
        const NAMED = Object.assign(Object.create(null), { ok: '--ok', bad: '--bad', warn: '--warn', info: '--info' });
        const PRESETS = [
            { key: 'good', label: 'More is good', up: 'ok', down: 'bad', title: 'Green above, red below' },
            { key: 'heat', label: 'Hot / cold', up: 'bad', down: 'info', title: 'Red above, blue below' },
            { key: 'limit', label: 'Less is good', up: 'bad', down: 'ok', title: 'Red above, green below' },
        ];

        const isColor = c => typeof c === 'string' && (c in NAMED || /^#[0-9a-f]{6}$/i.test(c));

        /** A stored gradient, checked and cleaned, or null. */
        function normalize(g) {
            if (!g || typeof g !== 'object') return null;
            const mid = Number(g.mid);
            if (!isFinite(mid)) return null;
            const span = g.span === null || g.span === undefined || g.span === '' ? NaN : Number(g.span);
            return {
                mid,
                span: isFinite(span) && span > 0 ? span : null,
                up: isColor(g.up) ? g.up.toLowerCase() : 'ok',
                down: isColor(g.down) ? g.down.toLowerCase() : 'bad',
            };
        }

        const color = c => (c in NAMED ? cssVar(NAMED[c]) : c);
        const neutral = () => cssVar('--gradient-mid') || '#8a93a3';
        const toHex = (c) => {
            const m = /^rgba?\(([^)]+)\)/.exec(c);
            if (!m) return c;
            return '#' + m[1].split(',').slice(0, 3).map(x => Math.round(parseFloat(x)).toString(16).padStart(2, '0')).join('');
        };

        /** The values the colors are full at: {up, down}, for data from lo to hi. */
        function extent(g, lo, hi) {
            const ok = isFinite(lo) && isFinite(hi);
            return {
                up: g.span !== null ? g.mid + g.span : Math.max(g.mid, ok ? hi : g.mid),
                down: g.span !== null ? g.mid - g.span : Math.min(g.mid, ok ? lo : g.mid),
            };
        }

        /** [[value, '#rrggbb'], …] from the top value down (one entry if there's nothing to grade). */
        function stops(g, lo, hi) {
            const e = extent(g, lo, hi);
            const mid = toHex(neutral());
            const out = [];
            if (e.up > g.mid) out.push([e.up, toHex(color(g.up))]);
            out.push([g.mid, mid]);
            if (e.down < g.mid) out.push([e.down, toHex(color(g.down))]);
            return out;
        }

        /** The color of one value: '#rrggbb'. */
        function colorAt(g, v, lo, hi) {
            const st = stops(g, lo, hi);
            if (v >= st[0][0]) return st[0][1];
            for (let i = 1; i < st.length; i++) {
                if (v < st[i][0]) continue;
                const [va, ca] = st[i - 1];
                const [vb, cb] = st[i];
                const f = (va - v) / (va - vb);
                const a = hexToRgb(ca);
                const b = hexToRgb(cb);
                return '#' + ['r', 'g', 'b'].map(k => Math.round(a[k] + (b[k] - a[k]) * f).toString(16).padStart(2, '0')).join('');
            }
            return st[st.length - 1][1];
        }

        /** A CSS gradient of it, from the below color to the above one (`dir`, e.g. 'to top'). */
        function css(g, dir) {
            return g && isColor(g.up) && isColor(g.down)
                ? `linear-gradient(${dir || 'to top'}, ${color(g.down)}, ${neutral()} 50%, ${color(g.up)})` : '';
        }

        /**
         * Put (or update) the gradient `id` in `svg`'s <defs>, for a line whose
         * y is yOf(value) in its own coordinates. userSpaceOnUse: a flat line has an empty
         * bounding box, and a bounding-box gradient draws nothing on one.
         */
        function paint(svg, id, g, lo, hi, yOf) {
            let defs = svg.querySelector('defs.value-gradients');
            if (!defs) {
                defs = document.createElementNS(SVG_NS, 'defs');
                defs.setAttribute('class', 'value-gradients');
                svg.insertBefore(defs, svg.firstChild);
            }
            let el = Array.from(defs.children).find(c => c.id === id);
            if (!el) {
                el = document.createElementNS(SVG_NS, 'linearGradient');
                el.id = id;
                el.setAttribute('gradientUnits', 'userSpaceOnUse');
                defs.appendChild(el);
            }
            const st = stops(g, lo, hi);
            const p0 = yOf(st[0][0]);
            const p1 = yOf(st[st.length - 1][0]);
            const set = (node, name, value) => { if (node.getAttribute(name) !== String(value)) node.setAttribute(name, value); };
            set(el, 'x1', 0);
            set(el, 'y1', p0);
            set(el, 'x2', 0);
            set(el, 'y2', p1 === p0 ? p0 + 1 : p1);
            const want = st.map(([v, c]) => ({ offset: st.length > 1 ? (st[0][0] - v) / (st[0][0] - st[st.length - 1][0]) : 0, color: c }));
            while (el.children.length > want.length) el.lastChild.remove();
            want.forEach((w, i) => {
                let stop = el.children[i];
                if (!stop) { stop = document.createElementNS(SVG_NS, 'stop'); el.appendChild(stop); }
                set(stop, 'offset', w.offset.toFixed(5));
                set(stop, 'stop-color', w.color);
            });
            return `url("#${id}")`;     // as the browser spells it back, so an unchanged value isn't rewritten
        }

        /** A first gradient for data from lo to hi: split at 0 when the data crosses it, else at a round number near its middle. */
        function initial(range) {
            const { lo, hi } = range || {};
            let mid = 0;
            if (isFinite(lo) && isFinite(hi) && !(lo <= 0 && hi >= 0)) {
                const spread = Math.max(hi - lo, Math.abs(hi) * 0.01, 1e-9);
                const step = Math.pow(10, Math.floor(Math.log10(spread)));
                mid = Math.round((lo + hi) / 2 / step) * step;
                mid = +mid.toFixed(6);
            }
            return { mid, span: null, up: PRESETS[0].up, down: PRESETS[0].down };
        }

        return { PRESETS, normalize, extent, colorAt, css, paint, initial, color: c => toHex(color(c)), neutral: () => toHex(neutral()) };
    })();

    // ------------------------------------------------------------- color picker
    /**
     * A popover by `anchor` for picking a color: the chart palette (in the
     * user's palette), a custom color, or Default (null). Used by a chart
     * series' swatch (Edit chart) and a Monitor sensor tile's swatch.
     * opts: {value, onChange(color | null), label, host (appended to; default
     * <body>), gradient}. With `gradient` = {value, units, range: {lo, hi},
     * onChange(gradient | null)} it also offers "By value" (see gradients
     * above): colors by preset or custom, the split value, how far from it the
     * colors are full. Opening it again on the same anchor closes it; so do a
     * click elsewhere, Escape (focus back on the anchor) and a page scroll.
     */
    const colorPicker = (function () {
        let cur = null;     // {el, anchor}

        function close() {
            if (!cur) return;
            cur.el.remove();
            cur = null;
        }

        function open(anchor, opts) {
            opts = opts || {};
            const again = cur && cur.anchor === anchor;
            close();
            if (again) return;
            const current = String(opts.value || '').toLowerCase();
            let el = null;
            const mark = (color) => el.querySelectorAll('.color-option').forEach(b =>
                b.setAttribute('aria-pressed', b.dataset.color === String(color || '').toLowerCase() ? 'true' : 'false'));
            const apply = (color) => {
                if (opts.onChange) opts.onChange(color);
                mark(color);
            };
            const done = () => { close(); if (anchor.focus) anchor.focus({ preventScroll: true }); };
            const custom = h('input.color-custom', { type: 'color', title: 'Custom color', 'aria-label': 'Custom color' });
            custom.value = /^#[0-9a-f]{6}$/.test(current) ? current : '#888888';
            custom.addEventListener('input', () => apply(custom.value));
            const solid = h('div.color-solid',
                h('div.color-options',
                    seriesColors().map((c, i) => h('button.color-option', {
                        type: 'button', title: `Palette color ${i + 1}`, 'aria-label': `Palette color ${i + 1}`,
                        dataset: { color: c.toLowerCase() }, style: { background: c },
                        'aria-pressed': c.toLowerCase() === current ? 'true' : 'false',
                        onclick: () => { apply(c); done(); },
                    }))),
                h('div.color-picker-foot',
                    h('label.color-custom-label', custom, h('span', { text: 'Custom' })),
                    h('button.btn.btn-ghost.btn-xs', { type: 'button', onclick: () => { apply(null); done(); } }, icon('rotate-ccw'), 'Default')));
            const byValue = opts.gradient ? gradientPanel(opts.gradient) : null;
            el = h('div.color-picker', { role: 'dialog', 'aria-label': opts.label || 'Color' });
            if (byValue) {
                const on = !!gradients.normalize(opts.gradient.value);
                const tabs = [['Solid', false], ['By value', true]].map(([text, value]) =>
                    h('button', { type: 'button', text, 'aria-pressed': value === on ? 'true' : 'false', dataset: { mode: value ? 'value' : 'solid' } }));
                const show = (value) => {
                    tabs.forEach(t => t.setAttribute('aria-pressed', (t.dataset.mode === 'value') === value ? 'true' : 'false'));
                    solid.hidden = value;
                    byValue.el.hidden = !value;
                    byValue.enable(value);
                };
                tabs.forEach(t => t.addEventListener('click', () => { show(t.dataset.mode === 'value'); place(); }));
                el.classList.add('has-modes');
                el.append(h('div.segmented.color-modes', { role: 'group', 'aria-label': 'Color the line' }, tabs), solid, byValue.el);
                solid.hidden = on;
                byValue.el.hidden = !on;
            } else {
                el.append(solid);
            }
            el.addEventListener('click', e => e.stopPropagation());
            el.addEventListener('keydown', e => {
                if (e.key === 'Escape') { e.stopPropagation(); done(); }
            });
            (opts.host || document.body).appendChild(el);
            // under the anchor, kept on screen (above it when there's no room below)
            const place = () => {
                const r = anchor.getBoundingClientRect();
                const w = el.offsetWidth;
                const hgt = el.offsetHeight;
                const left = Math.max(8, Math.min(r.left - 8, window.innerWidth - w - 8));
                const below = r.bottom + 8;
                el.style.left = `${left}px`;
                el.style.top = `${below + hgt > window.innerHeight - 8 ? Math.max(8, r.top - hgt - 8) : below}px`;
            };
            place();
            cur = { el, anchor };
            const first = el.querySelector('.color-option[aria-pressed="true"]') || el.querySelector('.color-option');
            if (first) first.focus({ preventScroll: true });
        }

        /** The By value controls: {el, enable(on)}; every change is applied at once. */
        function gradientPanel(opts) {
            const units = opts.units || '';
            const range = opts.range || {};
            let g = gradients.normalize(opts.value) || gradients.initial(range);
            const isPreset = () => gradients.PRESETS.find(p => p.up === g.up && p.down === g.down);
            let custom = !isPreset();
            const chips = gradients.PRESETS.map(p => h('button.grad-chip', {
                type: 'button', title: p.title,
                onclick: () => { custom = false; set({ up: p.up, down: p.down }); },
            }, h('span.grad-chip-bar', { style: { background: gradients.css(p, 'to right') } }), h('span', { text: p.label })));
            const customChip = h('button.grad-chip', { type: 'button', title: 'Pick both colors', onclick: () => { custom = true; draw(); } },
                h('span.grad-chip-bar'), h('span', { text: 'Custom' }));
            const pick = (key, label) => {
                const input = h('input.color-custom', { type: 'color', 'aria-label': `Color ${label}` });
                input.addEventListener('input', () => set({ [key]: input.value }));
                return { key, input, el: h('label.color-custom-label', input, h('span', { text: label })) };
            };
            const picks = [pick('up', 'Above'), pick('down', 'Below')];
            const picksEl = h('div.grad-custom', picks.map(p => p.el));
            const num = (cls, label, attrs) => h(`input.input.grad-num.${cls}`, Object.assign({ type: 'number', step: 'any', 'aria-label': label }, attrs));
            const midInput = num('grad-mid', 'Split at');
            const spanInput = num('grad-span', 'Full color this far from the split', { min: '0', placeholder: 'auto' });
            midInput.value = String(g.mid);
            spanInput.value = g.span === null ? '' : String(g.span);
            midInput.addEventListener('input', () => {
                if (midInput.value.trim() !== '' && isFinite(Number(midInput.value))) set({ mid: Number(midInput.value) });
            });
            spanInput.addEventListener('input', () => {
                const v = Number(spanInput.value);
                set({ span: spanInput.value.trim() !== '' && isFinite(v) && v > 0 ? v : null });
            });
            const bar = h('div.grad-bar');
            const ends = ['below', 'mid', 'above'].map(k => h(`span.grad-end-${k}`));
            const el = h('div.grad-panel',
                h('div.grad-chips', chips, customChip),
                picksEl,
                h('label.grad-row', h('span', { text: 'Split at' }), midInput, h('span.grad-units', { text: units })),
                h('label.grad-row', { title: 'How far above and below the split the colors reach full strength. Auto: the highest and lowest values shown.' },
                    h('span', { text: 'Full color ±' }), spanInput, h('span.grad-units', { text: units })),
                h('div.grad-preview', bar, h('div.grad-ends', ends)));

            function set(change) {
                g = Object.assign({}, g, change);
                draw();
                if (opts.onChange) opts.onChange(Object.assign({}, g));
            }

            function draw() {
                const preset = isPreset();
                chips.forEach((c, i) => c.setAttribute('aria-pressed', !custom && gradients.PRESETS[i] === preset ? 'true' : 'false'));
                customChip.setAttribute('aria-pressed', custom ? 'true' : 'false');
                customChip.firstChild.style.background = gradients.css(g, 'to right');
                picksEl.hidden = !custom;
                picks.forEach(p => { p.input.value = gradients.color(g[p.key]); });
                // the bar runs from the lowest to the highest full-color value, the split where it falls
                const e = gradients.extent(g, range.lo, range.hi);
                const fmt = v => String(+Number(v).toPrecision(3));
                const width = e.up - e.down;
                const at = width > 0 ? ((g.mid - e.down) / width) * 100 : 50;
                bar.style.background = width > 0
                    ? `linear-gradient(to right, ${gradients.color(g.down)}, ${gradients.neutral()} ${at.toFixed(1)}%, ${gradients.color(g.up)})`
                    : gradients.neutral();
                ends[0].textContent = width > 0 && at > 18 ? fmt(e.down) : '';
                ends[1].textContent = `${fmt(g.mid)}${units ? ` ${units}` : ''}`;
                ends[1].style.left = `${Math.max(12, Math.min(88, at))}%`;
                ends[2].textContent = width > 0 && at < 82 ? fmt(e.up) : '';
            }

            draw();
            return {
                el,
                enable(on) {
                    if (opts.onChange) opts.onChange(on ? Object.assign({}, g) : null);
                },
            };
        }

        document.addEventListener('click', (e) => {
            if (cur && !cur.el.contains(e.target) && !cur.anchor.contains(e.target)) close();
        });
        // a scroll takes it away from its anchor, but a phone's own scroll to a field being typed in doesn't close it
        window.addEventListener('scroll', () => {
            const f = document.activeElement;
            if (cur && f && cur.el.contains(f) && f.matches('.grad-num')) return;
            close();
        }, { passive: true });
        return { open, close, isOpen: () => !!cur };
    })();

    /** Fixed-capacity numeric history (for sparklines). */
    class Series {
        constructor(capacity = 60) {
            this.capacity = capacity;
            this.values = [];
        }
        push(v) {
            if (typeof v !== 'number' || !isFinite(v)) return;
            this.values.push(v);
            if (this.values.length > this.capacity) this.values.shift();
        }
    }

    // ------------------------------------------------------------ theming
    const ACCENTS = [
        { name: 'Emerald', value: '#3ddc97' },
        { name: 'Sky', value: '#38bdf8' },
        { name: 'Indigo', value: '#818cf8' },
        { name: 'Violet', value: '#a78bfa' },
        { name: 'Rose', value: '#fb7185' },
        { name: 'Amber', value: '#fbbf24' },
        { name: 'Matrix', value: '#00ff41' },
    ];
    const DEFAULT_ACCENT = '#3ddc97';
    const MATRIX_ACCENT = '#00ff41';
    const lightQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
    const moreContrastQuery = window.matchMedia ? window.matchMedia('(prefers-contrast: more)') : null;

    function hexToRgb(hex) {
        const m = /^#?([a-f\d]{2})([a-f\d]{2})([a-f\d]{2})$/i.exec(hex || '');
        return m ? { r: parseInt(m[1], 16), g: parseInt(m[2], 16), b: parseInt(m[3], 16) } : null;
    }

    const prefs = {
        theme() { return store.get('cockpit.theme', 'graphite'); },
        resolvedTheme() {
            const t = prefs.theme();
            if (t === 'auto') return lightQuery && lightQuery.matches ? 'light' : 'graphite';
            return t;
        },
        accent() {
            const saved = store.get('cockpit.accent');
            if (saved) return saved;
            if (prefs.theme() === 'matrix') return MATRIX_ACCENT;
            const old = store.get('foregroundColor');
            if (old && /^#[0-9a-f]{6}$/i.test(old) && old.toLowerCase() !== '#00ff41') return old;
            return DEFAULT_ACCENT;
        },
        bg() { return store.get('cockpit.bg') || (prefs.theme() === 'matrix' ? 'matrix' : 'aurora'); },
        density() {
            return store.get('cockpit.density') || (store.get('compactModeEnabled') === 'false' ? 'comfortable' : 'compact');
        },
        matrixRate() {
            const v = parseInt(store.get('matrixAnimationRate'), 10);
            return isFinite(v) && v >= 10 && v <= 1000 ? v : 80;
        },
        /** Surface tint: a preset id (colors.TINTS) or a custom '#rrggbb'. */
        tint() {
            const v = (store.get('cockpit.tint') || '').toLowerCase();
            if (/^#[0-9a-f]{6}$/.test(v) || colors.TINTS.some(t => t.id === v)) return v;
            return 'slate';
        },
        palette() {
            const v = store.get('cockpit.palette');
            return colors.PALETTES.some(p => p.id === v) ? v : 'default';
        },
        status() { return store.get('cockpit.status') === 'colorblind' ? 'colorblind' : 'standard'; },
        /** 'high' or 'standard'; unset follows the system's "increase contrast". */
        contrast() {
            const v = store.get('cockpit.contrast');
            if (v === 'high' || v === 'standard') return v;
            return moreContrastQuery && moreContrastQuery.matches ? 'high' : 'standard';
        },
    };

    // ------------------------------------------------------ color settings
    /*
     * Appearance → Colors. Besides the accent: a surface tint, the chart
     * palette, the status palette and a contrast level, all per device (like
     * the rest of Appearance, never synced).
     *
     * app.css stays the source of truth. A choice that differs from the stock
     * look becomes an override stylesheet, <style id="cockpit-theme-vars">,
     * with one block per theme, `html[data-theme="…"] {…}`: that selector
     * outranks app.css's `[data-theme="…"]` and `:root` blocks, wherever it
     * sits. All three themes are written, so Auto switching light/dark needs
     * no regeneration. The sheet is cached as `cockpit.themeCss` and the boot
     * script in base.html puts it in place before first paint, without any
     * color math of its own. Every value is a plain hex or rgba(): Plotly
     * (tinycolor), the matrix rain (hexToRgb(cssVar('--bg'))) and the
     * theme-color meta read them back.
     */
    const colors = (function () {
        const MARK = '/*cockpit-theme 1*/';

        /* Tints re-hue the neutral tokens at their own OKLCH lightness:
           chroma = the token's chroma × k at the tint's hue. Slate is the
           stock look; text chroma is capped (TEXT_K_MAX) so text stays text.
           `accent` takes the accent's hue; a custom '#rrggbb' its hue, and
           its chroma sets k. */
        const TINTS = [
            { id: 'slate', name: 'Slate', hue: null, k: 1 },
            { id: 'neutral', name: 'Neutral', hue: 264, k: 0 },
            { id: 'warm', name: 'Warm', hue: 62, k: 1.4 },
            { id: 'ocean', name: 'Ocean', hue: 236, k: 2.3 },
            { id: 'forest', name: 'Forest', hue: 165, k: 1.9 },
            { id: 'plum', name: 'Plum', hue: 322, k: 1.9 },
            { id: 'accent', name: 'Accent', hue: null, k: 1.9 },
        ];
        const TEXT_K_MAX = 1.5;
        const CUSTOM_K_MAX = 2.6;
        /* Light surfaces carry almost no chroma (#f4f6f9 is C 0.0045), so a
           tint there starts from at least this much. */
        const LIGHT_C_FLOOR = 0.006;

        /* Neutral tokens as [L, C, H, alpha, text] in OKLCH, measured from
           app.css. An alpha makes an rgba(). Keep in step with app.css. */
        const NEUTRALS = {
            graphite: {
                '--bg': [0.1498, 0.0113, 268],
                '--surface': [0.2087, 0.0171, 264, 0.78],
                '--surface-solid': [0.1999, 0.0173, 264],
                '--surface-glass': [0.1910, 0.0175, 264, 0.84],
                '--surface-2': [0.2304, 0.0209, 264],
                '--surface-3': [0.2692, 0.0276, 267],
                '--header-bg': [0.1498, 0.0113, 268, 0.72],
                '--scrim': [0.1138, 0.0131, 258, 0.62],
                '--console-bg': [0.1392, 0.0097, 262],
                '--text': [0.9425, 0.0087, 265, null, true],
                '--text-2': [0.7453, 0.0239, 261, null, true],
                '--text-3': [0.5647, 0.0299, 264, null, true],
                '--idle': [0.5647, 0.0299, 264, null, true],
                '--chart-text': [0.6805, 0.0276, 261, null, true],
                '--console-text': [0.8661, 0.0240, 256, null, true],
            },
            light: {
                '--bg': [0.9725, 0.0045, 258],
                '--surface': [1, 0, 0, 0.86],
                '--surface-solid': [1, 0, 0],
                '--surface-glass': [1, 0, 0, 0.88],
                '--surface-2': [0.9785, 0.0045, 258],
                '--surface-3': [0.9513, 0.0074, 261],
                '--header-bg': [0.9725, 0.0045, 258, 0.78],
                '--console-bg': [0.1763, 0.0140, 258],
                '--text': [0.2077, 0.0398, 266, null, true],
                '--text-2': [0.4455, 0.0374, 257, null, true],
                '--text-3': [0.6530, 0.0367, 259, null, true],
                '--idle': [0.7107, 0.0351, 257, null, true],
                '--chart-text': [0.5544, 0.0407, 257, null, true],
                '--console-text': [0.8886, 0.0174, 256, null, true],
            },
        };
        /* Light theme lines and washes are the text color at low alpha. */
        const LIGHT_INK = {
            '--surface-hover': 0.035, '--surface-sunken': 0.04, '--border': 0.09, '--border-strong': 0.16,
            '--divider': 0.07, '--track': 0.09, '--chart-grid': 0.07, '--scrim': 0.38,
        };

        /* High contrast: brighter/darker secondary text, stronger lines,
           near-opaque cards (less aurora through them). */
        const HIGH = {
            graphite: {
                L: { '--text': 0.975, '--text-2': 0.83, '--text-3': 0.69, '--idle': 0.64, '--chart-text': 0.78 },
                alpha: { '--surface': 0.95, '--surface-glass': 0.96, '--header-bg': 0.93 },
                lines: { '--border': 0.15, '--border-strong': 0.26, '--divider': 0.12, '--track': 0.15, '--chart-grid': 0.11, '--surface-hover': 0.06 },
            },
            light: {
                L: { '--text': 0.16, '--text-2': 0.36, '--text-3': 0.49, '--idle': 0.58, '--chart-text': 0.44 },
                alpha: { '--surface': 0.98, '--surface-glass': 0.98, '--header-bg': 0.95 },
                lines: { '--border': 0.2, '--border-strong': 0.32, '--divider': 0.14, '--track': 0.16, '--chart-grid': 0.13, '--surface-hover': 0.06 },
            },
            matrix: {
                '--text-2': 'rgba(var(--accent-rgb), 0.96)',
                '--text-3': 'rgba(var(--accent-rgb), 0.78)',
                '--idle': 'rgba(var(--accent-rgb), 0.66)',
                '--border': 'rgba(var(--accent-rgb), 0.4)',
                '--border-strong': 'rgba(var(--accent-rgb), 0.68)',
                '--divider': 'rgba(var(--accent-rgb), 0.26)',
                '--track': 'rgba(var(--accent-rgb), 0.24)',
                '--chart-grid': 'rgba(var(--accent-rgb), 0.17)',
                '--chart-text': 'rgba(var(--accent-rgb), 0.93)',
                '--surface': 'rgba(2, 14, 6, 0.95)',
                '--surface-glass': 'rgba(1, 10, 4, 0.96)',
                '--header-bg': 'rgba(0, 0, 0, 0.93)',
            },
        };

        /* Chart palettes (--series-1..8), fixed order, one set per mode.
           Each passed the dataviz validator (lightness band, chroma floor,
           adjacent-pair CVD ΔE ≥ 8, normal-vision ΔE ≥ 15) against #12161e
           (dark) and #ffffff (light); the order was chosen by enumerating
           every permutation. Default = the stock tokens in app.css. */
        const PALETTES = [
            {
                id: 'default', name: 'Default',
                dark: ['#338ced', '#e76624', '#00a888', '#d28e05', '#e24d8b', '#0aac23', '#9887ef', '#eb6263'],
                light: ['#257de0', '#f47230', '#00b894', '#f2a600', '#ee7fac', '#008a17', '#6a4ce2', '#ec4647'],
            },
            {
                id: 'vivid', name: 'Vivid',
                dark: ['#3692fe', '#f22a36', '#db2fb2', '#b79909', '#0fafbd', '#f36f08', '#8a4af5', '#08b834'],
                light: ['#0172dc', '#da0324', '#d006a7', '#cdac00', '#03919d', '#e56806', '#761ae3', '#019427'],
            },
            {
                id: 'soft', name: 'Soft',
                dark: ['#41b197', '#c46761', '#917dca', '#b59845', '#cd7aa2', '#638e4a', '#61a0e0', '#d48557'],
                light: ['#2da188', '#b34c48', '#7a64b3', '#c7a74d', '#d176a3', '#58823e', '#488acb', '#da8757'],
            },
            {
                id: 'earth', name: 'Earth',
                dark: ['#4994c5', '#3f8651', '#c8942d', '#ab6595', '#849644', '#b24743', '#06999a', '#c66846'],
                light: ['#1c70a0', '#266e3b', '#bb881a', '#8c4877', '#6c7e2a', '#972e2d', '#029393', '#b6522d'],
            },
        ];

        /* Status (ok = running, warn, bad = stopped/failed, info). The
           colorblind-safe set keeps every pair apart under protan, deutan and
           tritan simulation (ΔE ≥ 8; running vs stopped ≥ 23), where the stock
           green/red pair is 6.5 for deutan on graphite. Searched in OKLCH, ≥ 3:1
           against the theme's card. Standard = app.css (listed for previews). */
        const STATUS = {
            standard: {
                graphite: { ok: '#34d399', warn: '#fbbf24', bad: '#f87171', info: '#60a5fa' },
                light: { ok: '#059669', warn: '#d97706', bad: '#dc2626', info: '#2563eb' },
                matrix: { ok: '#00ff66', warn: '#ffd60a', bad: '#ff4d4d', info: '#39c5ff' },
            },
            colorblind: {
                graphite: { ok: '#3792fd', warn: '#f4c26a', bad: '#e86518', info: '#d3bdfe' },
                light: { ok: '#0080ca', warn: '#b78006', bad: '#b93f31', info: '#543d9e' },
                matrix: { ok: '#3792fd', warn: '#f4c26a', bad: '#e86518', info: '#d3bdfe' },
            },
        };

        // -- OKLab / OKLCH <-> sRGB (Björn Ottosson's matrices)
        const toLin = c => (c <= 0.04045 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4));
        const toSrgb = c => (c <= 0.0031308 ? 12.92 * c : 1.055 * Math.pow(c, 1 / 2.4) - 0.055);
        function labToLin(L, a, b) {
            const l = Math.pow(L + 0.3963377774 * a + 0.2158037573 * b, 3);
            const m = Math.pow(L - 0.1055613458 * a - 0.0638541728 * b, 3);
            const s = Math.pow(L - 0.0894841775 * a - 1.2914855480 * b, 3);
            return [
                4.0767416621 * l - 3.3077115913 * m + 0.2309699292 * s,
                -1.2684380046 * l + 2.6097574011 * m - 0.3413193965 * s,
                -0.0041960863 * l - 0.7034186147 * m + 1.7076147010 * s,
            ];
        }
        /** '#rrggbb' -> [L, C, H] */
        function hexToOklch(hex) {
            const rgb = hexToRgb(hex);
            if (!rgb) return null;
            const [r, g, b] = [rgb.r, rgb.g, rgb.b].map(v => toLin(v / 255));
            const l = Math.cbrt(0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b);
            const m = Math.cbrt(0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b);
            const s = Math.cbrt(0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b);
            const L = 0.2104542553 * l + 0.7936177850 * m - 0.0040720468 * s;
            const A = 1.9779984951 * l - 2.4285922050 * m + 0.4505937099 * s;
            const B = 0.0259040371 * l + 0.7827717662 * m - 0.8086757660 * s;
            return [L, Math.hypot(A, B), (Math.atan2(B, A) * 180 / Math.PI + 360) % 360];
        }
        /** OKLCH -> {r, g, b} (0-255); chroma is reduced until it fits sRGB. */
        function oklchToRgb(L, C, H) {
            const rad = H * Math.PI / 180;
            const at = c => labToLin(L, c * Math.cos(rad), c * Math.sin(rad));
            const fits = lin => lin.every(v => v >= -1e-4 && v <= 1 + 1e-4);
            let lin = at(C);
            if (!fits(lin)) {
                let lo = 0, hi = C;
                for (let i = 0; i < 14; i++) {
                    const mid = (lo + hi) / 2;
                    if (fits(at(mid))) lo = mid; else hi = mid;
                }
                lin = at(lo);
            }
            const [r, g, b] = lin.map(v => Math.round(toSrgb(Math.min(1, Math.max(0, v))) * 255));
            return { r, g, b };
        }
        const hex2 = v => v.toString(16).padStart(2, '0');
        const rgbHex = c => `#${hex2(c.r)}${hex2(c.g)}${hex2(c.b)}`;
        const rgbList = c => `${c.r}, ${c.g}, ${c.b}`;
        const rgba = (c, a) => `rgba(${c.r}, ${c.g}, ${c.b}, ${+a.toFixed(3)})`;

        /** The tint as {hue, k}, or null for the stock (slate) tones. */
        function resolveTint(tint, accent) {
            if (/^#[0-9a-f]{6}$/i.test(tint || '')) {
                const lch = hexToOklch(tint);
                return { hue: lch[2], k: Math.min(CUSTOM_K_MAX, lch[1] / 0.04) };
            }
            const t = TINTS.find(x => x.id === tint);
            if (!t || t.id === 'slate') return null;
            if (t.id === 'accent') {
                const lch = hexToOklch(accent) || [0, 0, 264];
                // a gray accent has no hue to lend: fall back to neutral
                return { hue: lch[2], k: lch[1] < 0.02 ? 0 : t.k };
            }
            return { hue: t.hue, k: t.k };
        }

        /** Tinted neutrals for graphite/light: token -> {rgb, alpha}. */
        function neutrals(theme, tint, high) {
            const out = {};
            const hc = high ? HIGH[theme] : null;
            Object.entries(NEUTRALS[theme]).forEach(([name, [L0, C0, H0, alpha, text]]) => {
                let C = C0, H = H0;
                if (tint) {
                    const k = text ? Math.min(tint.k, TEXT_K_MAX) : tint.k;
                    const base = theme === 'light' && !text && L0 > 0.9 && L0 < 1 ? Math.max(C0, LIGHT_C_FLOOR) : C0;
                    C = base * k;
                    H = tint.hue;
                }
                const L = hc && hc.L[name] != null ? hc.L[name] : L0;
                const a = hc && hc.alpha[name] != null ? hc.alpha[name] : alpha;
                out[name] = { rgb: oklchToRgb(L, C, H), alpha: a };
            });
            return out;
        }

        /** Token -> value overrides for one theme ({} = stock). */
        function tokens(theme, opts) {
            const out = {};
            const high = opts.contrast === 'high';
            if (theme !== 'matrix') {
                const tint = resolveTint(opts.tint, opts.accent);
                if (tint || high) {
                    const n = neutrals(theme, tint, high);
                    Object.entries(n).forEach(([name, v]) => {
                        out[name] = v.alpha != null ? rgba(v.rgb, v.alpha) : rgbHex(v.rgb);
                    });
                    out['--idle-rgb'] = rgbList(n['--idle'].rgb);
                    if (theme === 'light') {
                        const ink = n['--text'].rgb;
                        Object.entries(LIGHT_INK).forEach(([name, a]) => {
                            const hiA = high && HIGH.light.lines[name];
                            out[name] = rgba(ink, hiA || a);
                        });
                    } else if (high) {
                        Object.entries(HIGH.graphite.lines).forEach(([name, a]) => {
                            out[name] = `rgba(255, 255, 255, ${a})`;
                        });
                    }
                    if (tint) {
                        // the aurora's second glow (stock: a soft blue)
                        const glow = oklchToRgb(0.714, 0.143 * Math.min(1, tint.k), tint.hue);
                        out['--bg-grad-2'] = rgba(glow, theme === 'light' ? 0.08 : 0.05);
                    }
                }
            } else if (high) {
                Object.assign(out, HIGH.matrix);
            }
            if (opts.status === 'colorblind') {
                Object.entries(STATUS.colorblind[theme]).forEach(([role, hex]) => {
                    const c = hexToRgb(hex);
                    out[`--${role}`] = hex;
                    out[`--${role}-rgb`] = rgbList(c);
                });
            }
            const pal = PALETTES.find(p => p.id === opts.palette);
            if (pal && pal.id !== 'default') {
                pal[theme === 'light' ? 'light' : 'dark'].forEach((hex, i) => { out[`--series-${i + 1}`] = hex; });
            }
            return out;
        }

        function current() {
            return {
                tint: prefs.tint(), palette: prefs.palette(), status: prefs.status(),
                contrast: prefs.contrast(), accent: prefs.accent(),
            };
        }

        /** The override sheet for these settings ('' when it's the stock look). */
        function css(opts) {
            opts = opts || current();
            const blocks = ['graphite', 'light', 'matrix'].map(theme => {
                const t = tokens(theme, opts);
                const body = Object.entries(t).map(([k, v]) => `${k}:${v}`).join(';');
                return body ? `html[data-theme="${theme}"]{${body}}` : '';
            }).filter(Boolean);
            return blocks.length ? `${MARK}\n${blocks.join('\n')}` : '';
        }

        /** Write the sheet (and its boot cache), or drop both for the stock look. */
        function apply() {
            const text = css();
            let el = document.getElementById('cockpit-theme-vars');
            if (!text) {
                if (el) el.remove();
                if (store.get('cockpit.themeCss') !== null) store.remove('cockpit.themeCss');
                return;
            }
            if (!el) {
                el = document.createElement('style');
                el.id = 'cockpit-theme-vars';
                document.head.appendChild(el);
            }
            if (el.textContent !== text) el.textContent = text;
            if (store.get('cockpit.themeCss') !== text) store.set('cockpit.themeCss', text);
        }

        /** Preview colors of a tint on a theme, for the picker cards. */
        function tintPreview(theme, tint) {
            const t = theme === 'light' ? 'light' : 'graphite';
            const n = neutrals(t, resolveTint(tint, prefs.accent()), false);
            const hex = name => rgbHex(n[name].rgb);
            return { bg: hex('--bg'), card: hex(t === 'light' ? '--surface-solid' : '--surface-2'), fg: hex('--text'), fg2: hex('--text-3') };
        }

        function paletteColors(id, theme) {
            const p = PALETTES.find(x => x.id === id) || PALETTES[0];
            return p[theme === 'light' ? 'light' : 'dark'].slice();
        }

        function statusColors(id, theme) {
            return Object.assign({}, (STATUS[id] || STATUS.standard)[theme] || STATUS.standard.graphite);
        }

        const KEYS = ['cockpit.tint', 'cockpit.palette', 'cockpit.status', 'cockpit.contrast'];

        /** True when every color choice (accent included) is the stock one. */
        function isDefault() {
            const stockAccent = prefs.theme() === 'matrix' ? MATRIX_ACCENT : DEFAULT_ACCENT;
            const systemContrast = moreContrastQuery && moreContrastQuery.matches ? 'high' : 'standard';
            return prefs.accent().toLowerCase() === stockAccent && prefs.tint() === 'slate' &&
                prefs.palette() === 'default' && prefs.status() === 'standard' &&
                prefs.contrast() === systemContrast;
        }

        /** Back to the stock colors: accent, tint, palettes, contrast (follows the system again). */
        function reset() {
            store.set('cockpit.accent', prefs.theme() === 'matrix' ? MATRIX_ACCENT : DEFAULT_ACCENT);
            KEYS.forEach(k => store.remove(k));
        }

        return {
            TINTS, PALETTES, STATUS, NEUTRALS, MARK,
            css, tokens, apply, tintPreview, paletteColors, statusColors, isDefault, reset,
            hexToOklch, oklchToRgb, resolveTint,
        };
    })();

    function applyAccent(hex) {
        const rgb = hexToRgb(hex);
        if (!rgb) return;
        const lum = (0.2126 * rgb.r + 0.7152 * rgb.g + 0.0722 * rgb.b) / 255;
        root.style.setProperty('--accent', hex);
        root.style.setProperty('--accent-rgb', `${rgb.r}, ${rgb.g}, ${rgb.b}`);
        root.style.setProperty('--accent-contrast', lum > 0.55 ? '#06110b' : '#ffffff');
    }

    function applyTheme() {
        const theme = prefs.resolvedTheme();
        root.setAttribute('data-theme', theme);
        root.setAttribute('data-bg', prefs.bg());
        root.setAttribute('data-density', prefs.density());
        applyAccent(prefs.accent());
        colors.apply();
        const meta = document.querySelector('meta[name="theme-color"]');
        if (meta) meta.setAttribute('content', getComputedStyle(root).getPropertyValue('--bg').trim() || '#090b10');
        matrix.sync();
        document.dispatchEvent(new CustomEvent('cockpit:theme'));
    }

    if (lightQuery && lightQuery.addEventListener) {
        lightQuery.addEventListener('change', () => { if (prefs.theme() === 'auto') applyTheme(); });
    }
    if (moreContrastQuery && moreContrastQuery.addEventListener) {
        moreContrastQuery.addEventListener('change', () => {
            if (store.get('cockpit.contrast') === null) { applyTheme(); syncAppearancePanel(); }
        });
    }

    /** Read a resolved CSS token, e.g. cssVar('--text-2') -> '#a4adbc' */
    function cssVar(name) {
        return getComputedStyle(root).getPropertyValue(name).trim();
    }

    /** The validated categorical palette for the current theme (fixed order). */
    function seriesColors() {
        const out = [];
        for (let i = 1; i <= 8; i++) out.push(cssVar(`--series-${i}`) || '#338ced');
        return out;
    }

    /**
     * Plotly layout fragment matching the current theme: transparent paper,
     * recessive grid/axes in text tokens, the app font, a themed hover label.
     */
    function plotlyTheme() {
        const text = cssVar('--chart-text') || '#8f99aa';
        const grid = cssVar('--chart-grid') || 'rgba(255,255,255,0.06)';
        const font = getComputedStyle(document.body).fontFamily;
        const axis = {
            color: text,
            gridcolor: grid,
            linecolor: grid,
            zerolinecolor: cssVar('--border-strong') || grid,
            tickfont: { size: 11, color: text },
            title: { font: { size: 11, color: text } },
            automargin: true,
        };
        return {
            paper_bgcolor: 'rgba(0,0,0,0)',
            plot_bgcolor: 'rgba(0,0,0,0)',
            font: { family: font, color: text, size: 12 },
            colorway: seriesColors(),
            xaxis: Object.assign({}, axis),
            yaxis: Object.assign({}, axis),
            hoverlabel: {
                bgcolor: cssVar('--surface-solid') || '#12161e',
                bordercolor: cssVar('--border-strong') || '#333',
                font: { family: font, color: cssVar('--text') || '#e9ecf2', size: 12 },
            },
            legend: { font: { color: cssVar('--text-2') || text, size: 11 }, bgcolor: 'rgba(0,0,0,0)' },
        };
    }

    // ------------------------------------------------- header scroll edge
    // The header is clear at the top of the page and frosted once content
    // scrolls under it (.is-stuck, styled in app.css). Rubber-banding past
    // the top (negative scrollY on iOS) still reads as "at the top". The
    // class only changes when crossing the top, so a scroll costs one read.
    // The screen's edges: is anything scrolled under the top (the header, the
    // status bar band) or the bottom (the phone tab bar, the home indicator
    // band)? Clear at the page's ends, frosted where content is beneath
    // (issue #16; .screen-edge in app.css). Classes only change when an end
    // is crossed. Rubber-banding past an end counts as that end.
    const screenEdges = {
        start() {
            const header = document.querySelector('.app-header');
            const tabbar = document.querySelector('.tabbar');
            const bandTop = document.querySelector('.screen-edge-top');
            const bandBottom = document.querySelector('.screen-edge-bottom');
            const set = (el, cls, on) => { if (el && el.classList.contains(cls) !== on) el.classList.toggle(cls, on); };
            const update = () => {
                const y = window.scrollY;
                const atTop = y <= 0;
                const atEnd = y + window.innerHeight >= document.documentElement.scrollHeight - 2;
                set(header, 'is-stuck', !atTop);
                set(bandTop, 'is-stuck', !atTop);
                set(tabbar, 'is-at-end', atEnd);
                set(bandBottom, 'is-at-end', atEnd);
            };
            update();   // a restored scroll position
            window.addEventListener('scroll', update, { passive: true });
            window.addEventListener('pageshow', update);
            window.addEventListener('resize', update);
            // the page growing or shrinking moves its end without a scroll
            if (window.ResizeObserver) new ResizeObserver(update).observe(document.body);
        },
    };

    // --------------------------------------------------------- matrix rain
    const matrix = (function () {
        const GLYPHS = 'アァカサタナハマヤャラワガザダバパイィキシチニヒミリヰギジヂビピウゥクスツヌフムユュルグズブヅプエェケセテネヘメレヱゲゼデベペオォコソトノホモヨョロヲゴゾドボポヴッン' +
            'ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789';
        const FONT = 16;
        let canvas = null;
        let ctx = null;
        let drops = [];
        let timer = null;
        let fade = 'rgba(0,0,0,0.06)';
        let color = MATRIX_ACCENT;

        function size() {
            if (!canvas) return;
            const dpr = Math.min(window.devicePixelRatio || 1, 2);
            canvas.width = Math.floor(window.innerWidth * dpr);
            canvas.height = Math.floor(window.innerHeight * dpr);
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
            const cols = Math.ceil(window.innerWidth / FONT);
            drops = Array.from({ length: cols }, () => Math.floor(Math.random() * window.innerHeight / FONT));
        }

        function frame() {
            ctx.fillStyle = fade;
            ctx.fillRect(0, 0, window.innerWidth, window.innerHeight);
            ctx.fillStyle = color;
            ctx.font = `${FONT}px monospace`;
            for (let i = 0; i < drops.length; i++) {
                ctx.fillText(GLYPHS.charAt(Math.floor(Math.random() * GLYPHS.length)), i * FONT, drops[i] * FONT);
                if (drops[i] * FONT > window.innerHeight && Math.random() > 0.975) drops[i] = 0;
                drops[i]++;
            }
        }

        function start() {
            if (!canvas) {
                canvas = document.getElementById('matrix-canvas');
                if (!canvas) return;
                ctx = canvas.getContext('2d');
                size();
                window.addEventListener('resize', size);
            }
            const bg = hexToRgb(cssVar('--bg')) || { r: 0, g: 0, b: 0 };
            fade = `rgba(${bg.r},${bg.g},${bg.b},0.07)`;
            color = prefs.accent();
            stop();
            if (!document.hidden) timer = setInterval(frame, prefs.matrixRate());
        }

        function stop() {
            if (timer) clearInterval(timer);
            timer = null;
        }

        function sync() {
            if (prefs.bg() === 'matrix') start();
            else {
                stop();
                if (ctx) ctx.clearRect(0, 0, canvas.width, canvas.height);
            }
        }

        document.addEventListener('visibilitychange', () => {
            if (prefs.bg() !== 'matrix') return;
            if (document.hidden) stop(); else start();
        });

        return { sync, start, stop };
    })();

    // ------------------------------------------------- customize (edit) mode
    function pageKey() {
        return document.body.dataset.page || 'page';
    }

    function setEditing(on) {
        document.body.classList.toggle('is-editing', !!on);
        const label = document.getElementById('edit-bar-which');
        if (label) label.textContent = DEVICE_CLASS === 'compact' ? 'Phone layout' : 'Desktop layout';
        const btn = document.getElementById('customize-btn');
        if (btn) {
            btn.setAttribute('aria-pressed', on ? 'true' : 'false');
            btn.classList.toggle('is-active', !!on);
        }
        document.dispatchEvent(new CustomEvent('cockpit:editing', { detail: { editing: !!on } }));
    }

    function isEditing() {
        return document.body.classList.contains('is-editing');
    }

    async function resetLayout() {
        const phone = DEVICE_CLASS === 'compact';
        const ok = await confirmDialog({
            title: phone ? 'Reset this page’s phone layout?' : 'Reset this page’s layout?',
            body: phone
                ? 'Your phone arrangement of this page is discarded, and it goes back to matching the desktop layout. The desktop layout is not changed.'
                : 'Card order, sizes and collapsed sections on this page go back to the defaults on desktop. A phone layout you customized separately is kept.',
            confirmLabel: 'Reset layout',
        });
        if (!ok) return;
        const prefix = `cockpit.layout.${DEVICE_CLASS}.${pageKey()}.`;
        store.keys().filter(k => k.startsWith(prefix)).forEach(k => store.remove(k));
        document.dispatchEvent(new CustomEvent('cockpit:layout-reset'));
        // let the reset reach the server first, or the reload would pull the old layout back
        try { await Promise.race([sync.flush(), new Promise(r => setTimeout(r, 2000))]); } catch (e) { /* ignore */ }
        location.reload();
    }

    // ------------------------------------------------------- settings shell
    function selectSettingsTab(name) {
        const modal = document.getElementById('settingsModal');
        if (!modal) return;
        const tabs = modal.querySelectorAll('.settings-tabs [role="tab"]');
        let found = false;
        tabs.forEach(t => {
            const on = t.dataset.tab === name;
            if (on) found = true;
            t.setAttribute('aria-selected', on ? 'true' : 'false');
        });
        if (!found && tabs.length) {
            return selectSettingsTab(tabs[0].dataset.tab);
        }
        modal.querySelectorAll('.settings-panel').forEach(p => {
            p.hidden = p.dataset.panel !== name;
        });
        const hint = document.getElementById('settings-footer-hint');
        if (hint) hint.hidden = name !== 'appearance';
        modal.querySelectorAll('[data-page-settings-only]').forEach(el => { el.hidden = name === 'appearance'; });
    }

    function openSettings(tab) {
        syncAppearancePanel();
        const modal = document.getElementById('settingsModal');
        if (!modal) return;
        const first = modal.querySelector('.settings-tabs [role="tab"]');
        selectSettingsTab(tab || (first && first.dataset.tab));
        openModal(modal);
    }

    function syncAppearancePanel() {
        const theme = prefs.theme();
        document.querySelectorAll('#theme-options [data-theme-value]').forEach(b =>
            b.setAttribute('aria-pressed', b.dataset.themeValue === theme ? 'true' : 'false'));
        const accent = prefs.accent().toLowerCase();
        document.querySelectorAll('#accent-options .accent-swatch').forEach(b =>
            b.setAttribute('aria-pressed', b.dataset.accent === accent ? 'true' : 'false'));
        const custom = document.getElementById('accent-custom');
        if (custom) custom.value = accent;
        const bg = prefs.bg();
        document.querySelectorAll('#bg-options [data-bg-value]').forEach(b =>
            b.setAttribute('aria-pressed', b.dataset.bgValue === bg ? 'true' : 'false'));
        const density = prefs.density();
        document.querySelectorAll('#density-options [data-density-value]').forEach(b =>
            b.setAttribute('aria-pressed', b.dataset.densityValue === density ? 'true' : 'false'));
        const rate = document.getElementById('matrix-animation-rate');
        if (rate) {
            // the slider reads "faster to the right": invert the interval
            rate.value = String(330 - Math.min(300, Math.max(30, prefs.matrixRate())));
            rate.style.setProperty('--fill', `${((rate.value - rate.min) / (rate.max - rate.min)) * 100}%`);
        }
        const syncToggle = document.getElementById('sync-toggle');
        if (syncToggle) {
            const on = sync.enabled();
            syncToggle.classList.toggle('active', on);
            syncToggle.setAttribute('aria-checked', on ? 'true' : 'false');
        }
        const speedField = document.getElementById('matrix-speed-field');
        if (speedField) speedField.hidden = bg !== 'matrix';
        syncColorOptions();
    }

    /** The Colors part of Appearance: tint / chart / status cards, contrast, reset. */
    function syncColorOptions() {
        const theme = prefs.resolvedTheme();
        const press = (el, on) => {
            el.classList.toggle('is-on', on);
            if (el.tagName === 'BUTTON') el.setAttribute('aria-pressed', on ? 'true' : 'false');
        };
        const tintBox = document.getElementById('tint-options');
        if (tintBox) {
            const tint = prefs.tint();
            const custom = tint.startsWith('#') ? tint : null;
            // Matrix takes its whole palette from the accent: no tint there
            const off = theme === 'matrix';
            tintBox.classList.toggle('is-disabled', off);
            tintBox.querySelectorAll('[data-tint]').forEach(el => {
                const id = el.dataset.tint;
                press(el, id === 'custom' ? !!custom : id === tint);
                if (el.tagName === 'BUTTON') el.disabled = off;
                const value = id === 'custom' ? custom : id;
                const sw = el.querySelector('.tint-swatch');
                if (!sw) return;
                sw.classList.toggle('is-blank', !value);
                if (!value) return;
                const p = colors.tintPreview(theme, value);
                sw.style.setProperty('--sw-bg', p.bg);
                sw.style.setProperty('--sw-card', p.card);
                sw.style.setProperty('--sw-fg', p.fg);
                sw.style.setProperty('--sw-fg2', p.fg2);
            });
            const input = document.getElementById('tint-custom');
            if (input) {
                input.disabled = off;
                if (custom && input.value !== custom) input.value = custom;
            }
            const hint = document.getElementById('tint-hint');
            if (hint) {
                hint.textContent = off
                    ? 'Matrix takes its colors from the accent, so there’s no tint here.'
                    : 'The tone of backgrounds, cards and text. Custom takes the hue and strength of the color you pick.';
            }
        }
        const palBox = document.getElementById('palette-options');
        if (palBox) {
            const pal = prefs.palette();
            palBox.querySelectorAll('[data-palette]').forEach(b => {
                press(b, b.dataset.palette === pal);
                const cols = colors.paletteColors(b.dataset.palette, theme);
                b.querySelectorAll('.palette-strip i').forEach((i, n) => { i.style.background = cols[n]; });
            });
        }
        const statusBox = document.getElementById('status-options');
        if (statusBox) {
            const st = prefs.status();
            statusBox.querySelectorAll('[data-status]').forEach(b => {
                press(b, b.dataset.status === st);
                const cols = colors.statusColors(b.dataset.status, theme);
                b.querySelectorAll('.status-dots i').forEach(i => { i.style.background = cols[i.dataset.role]; });
            });
        }
        const contrast = prefs.contrast();
        document.querySelectorAll('#contrast-options [data-contrast-value]').forEach(b =>
            b.setAttribute('aria-pressed', b.dataset.contrastValue === contrast ? 'true' : 'false'));
        const reset = document.getElementById('reset-colors-btn');
        if (reset) reset.disabled = colors.isDefault();
    }

    /* A color picker fires `input` continuously while dragging, and a theme
       change redraws every chart: apply at most every 120ms, and once more
       after the last change. The setting itself is stored at once. */
    let colorInputTimer = null;
    let colorInputPending = false;
    function applyColorsThrottled() {
        if (colorInputTimer) { colorInputPending = true; return; }
        applyTheme();
        syncAppearancePanel();
        colorInputTimer = setTimeout(() => {
            colorInputTimer = null;
            if (colorInputPending) { colorInputPending = false; applyColorsThrottled(); }
        }, 120);
    }

    function setColorPref(key, value) {
        if (value === null) store.remove(key); else store.set(key, value);
        applyTheme();
        syncAppearancePanel();
    }

    function wireColorOptions() {
        const tintBox = document.getElementById('tint-options');
        if (tintBox) {
            const customCard = tintBox.querySelector('[data-tint="custom"]');
            colors.TINTS.forEach(t => {
                tintBox.insertBefore(h('button.tint-option', { type: 'button', dataset: { tint: t.id }, 'aria-pressed': 'false' },
                    h('span.tint-swatch'), h('span.tint-name', { text: t.name })), customCard);
            });
            tintBox.addEventListener('click', (e) => {
                const b = e.target.closest('button[data-tint]');
                if (b) setColorPref('cockpit.tint', b.dataset.tint === 'slate' ? null : b.dataset.tint);
            });
            const input = document.getElementById('tint-custom');
            if (input) {
                // a first pick starts from a muted blue, not the input's black
                if (!prefs.tint().startsWith('#')) input.value = '#4a6fa5';
                input.addEventListener('input', () => {
                    store.set('cockpit.tint', input.value.toLowerCase());
                    applyColorsThrottled();
                });
            }
        }
        const palBox = document.getElementById('palette-options');
        if (palBox) {
            colors.PALETTES.forEach(p => {
                palBox.append(h('button.palette-option', { type: 'button', dataset: { palette: p.id }, 'aria-pressed': 'false' },
                    h('span.palette-strip', { 'aria-hidden': 'true' }, ...p.dark.map(() => h('i'))),
                    h('span.palette-name', { text: p.name })));
            });
            palBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-palette]');
                if (b) setColorPref('cockpit.palette', b.dataset.palette === 'default' ? null : b.dataset.palette);
            });
        }
        const statusBox = document.getElementById('status-options');
        if (statusBox) {
            [['standard', 'Standard'], ['colorblind', 'Colorblind-safe']].forEach(([id, name]) => {
                statusBox.append(h('button.palette-option', { type: 'button', dataset: { status: id }, 'aria-pressed': 'false' },
                    h('span.status-dots', { 'aria-hidden': 'true' },
                        ...['ok', 'warn', 'bad', 'info'].map(role => h('i', { dataset: { role } }))),
                    h('span.palette-name', { text: name })));
            });
            statusBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-status]');
                if (b) setColorPref('cockpit.status', b.dataset.status === 'standard' ? null : b.dataset.status);
            });
        }
        const contrastBox = document.getElementById('contrast-options');
        if (contrastBox) {
            contrastBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-contrast-value]');
                if (b) setColorPref('cockpit.contrast', b.dataset.contrastValue);
            });
        }
        const reset = document.getElementById('reset-colors-btn');
        if (reset) {
            reset.addEventListener('click', () => {
                colors.reset();
                applyTheme();
                syncAppearancePanel();
            });
        }
    }

    function wireAppearancePanel() {
        const accentBox = document.getElementById('accent-options');
        if (accentBox) {
            const custom = document.getElementById('accent-custom');
            ACCENTS.forEach(a => {
                const b = h('button.accent-swatch', {
                    type: 'button', title: a.name, 'aria-label': `${a.name} accent`,
                    dataset: { accent: a.value }, style: { background: a.value },
                });
                accentBox.insertBefore(b, custom);
            });
            accentBox.addEventListener('click', (e) => {
                const b = e.target.closest('.accent-swatch');
                if (!b) return;
                store.set('cockpit.accent', b.dataset.accent);
                applyTheme();
                syncAppearancePanel();
            });
            if (custom) {
                custom.addEventListener('input', () => {
                    store.set('cockpit.accent', custom.value);
                    applyColorsThrottled();
                });
            }
        }
        wireColorOptions();
        const themeBox = document.getElementById('theme-options');
        if (themeBox) {
            themeBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-theme-value]');
                if (!b) return;
                const prev = prefs.theme();
                const next = b.dataset.themeValue;
                store.set('cockpit.theme', next);
                // Matrix theme implies the rain + green, unless the user picks otherwise later
                if (next === 'matrix' && prev !== 'matrix') {
                    store.set('cockpit.bg', 'matrix');
                    store.set('cockpit.accent', MATRIX_ACCENT);
                } else if (prev === 'matrix' && next !== 'matrix') {
                    if (store.get('cockpit.bg') === 'matrix') store.set('cockpit.bg', 'aurora');
                    if ((store.get('cockpit.accent') || '').toLowerCase() === MATRIX_ACCENT) store.set('cockpit.accent', DEFAULT_ACCENT);
                }
                applyTheme();
                syncAppearancePanel();
            });
        }
        const bgBox = document.getElementById('bg-options');
        if (bgBox) {
            bgBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-bg-value]');
                if (!b) return;
                store.set('cockpit.bg', b.dataset.bgValue);
                store.set('matrixEffectEnabled', b.dataset.bgValue === 'matrix');
                applyTheme();
                syncAppearancePanel();
            });
        }
        const densityBox = document.getElementById('density-options');
        if (densityBox) {
            densityBox.addEventListener('click', (e) => {
                const b = e.target.closest('[data-density-value]');
                if (!b) return;
                store.set('cockpit.density', b.dataset.densityValue);
                store.set('compactModeEnabled', b.dataset.densityValue === 'compact');
                applyTheme();
                syncAppearancePanel();
                document.dispatchEvent(new CustomEvent('cockpit:density'));
            });
        }
        const rate = document.getElementById('matrix-animation-rate');
        if (rate) {
            rate.addEventListener('input', () => {
                store.set('matrixAnimationRate', 330 - parseInt(rate.value, 10));
                rate.style.setProperty('--fill', `${((rate.value - rate.min) / (rate.max - rate.min)) * 100}%`);
                matrix.sync();
            });
        }
        const tabs = document.querySelector('#settingsModal .settings-tabs');
        if (tabs) {
            tabs.addEventListener('click', (e) => {
                const t = e.target.closest('[role="tab"]');
                if (t) selectSettingsTab(t.dataset.tab);
            });
        }
        const custBtn = document.getElementById('settings-customize-btn');
        if (custBtn) custBtn.addEventListener('click', () => { window.closeSettingsModal(); setEditing(true); });
        const syncToggle = document.getElementById('sync-toggle');
        if (syncToggle) {
            syncToggle.addEventListener('click', () => {
                sync.setEnabled(!sync.enabled());
                syncAppearancePanel();
            });
        }
        const resetBtn = document.getElementById('settings-reset-layout-btn');
        if (resetBtn) resetBtn.addEventListener('click', resetLayout);
    }

    function wireShell() {
        const custBtn = document.getElementById('customize-btn');
        if (custBtn) custBtn.addEventListener('click', () => setEditing(!isEditing()));
        server.wire();
        const palBtn = document.getElementById('palette-btn');
        if (palBtn) palBtn.addEventListener('click', openPalette);
        const done = document.getElementById('edit-done-btn');
        if (done) done.addEventListener('click', () => setEditing(false));
        const reset = document.getElementById('edit-reset-btn');
        if (reset) reset.addEventListener('click', resetLayout);
        document.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && isEditing() && !openStack.length) setEditing(false);
        });
        wireAppearancePanel();
    }

    // ------------------------------------------------------ scroll fades
    /**
     * Every scroll region fades at the edges that have content hidden past
     * them. Elements matching SCROLL_FADE_SELECTOR are picked up automatically
     * (now and as they're created); a fade only shows on an axis whose
     * computed overflow actually scrolls, so a clipping card body never fades.
     * Fade size per element: CSS `--fade-size` (default 24px).
     */
    const SCROLL_FADE_SELECTOR = [
        '.console', '.modal-body', '.update-list', '.sensor-selection-list', '.chart-search-results',
        '.palette-list', '.widget > .card-body', '.card-body.scroll', '.health-strip', '.settings-tabs',
        '.search-results', '.charts-list', '.rename-suggest', '.series-rows', '.delete-list',
        '.lib-sources', '.lib-sheet-list', '.lib-suggest', '.iperf-history',
    ].join(',');
    const scrollFades = (function () {
        const attached = new WeakSet();
        const pending = new Set();
        let frame = null;

        // Read every pending element first, then write: measuring one element
        // after writing another's fade forces a fresh layout per element (on a
        // page's first render, dozens of them). Writes that change nothing are
        // skipped, so a steady page never invalidates its own layout.
        function measure(el) {
            if (!el.isConnected) return null;
            const cs = getComputedStyle(el);
            const scrollsY = /(auto|scroll)/.test(cs.overflowY);
            const scrollsX = /(auto|scroll)/.test(cs.overflowX);
            const size = (cs.getPropertyValue('--fade-size') || '').trim() || '24px';
            const maxY = el.scrollHeight - el.clientHeight;
            const maxX = el.scrollWidth - el.clientWidth;
            const t = scrollsY && maxY > 1 && el.scrollTop > 1;
            const b = scrollsY && maxY > 1 && el.scrollTop < maxY - 1;
            const l = scrollsX && maxX > 1 && el.scrollLeft > 1;
            const r = scrollsX && maxX > 1 && el.scrollLeft < maxX - 1;
            return { el, on: t || b || l || r, fades: { t: t ? size : '0px', b: b ? size : '0px', l: l ? size : '0px', r: r ? size : '0px' } };
        }

        function apply(m) {
            if (!m) return;
            const { el, on, fades } = m;
            if (el.classList.contains('has-scroll-fade') !== on) el.classList.toggle('has-scroll-fade', on);
            Object.keys(fades).forEach(side => {
                const prop = `--fade-${side}`;
                if (el.style.getPropertyValue(prop) !== fades[side]) el.style.setProperty(prop, fades[side]);
            });
        }

        let rescan = false;
        function flush() {
            frame = null;
            if (rescan) {
                rescan = false;
                document.querySelectorAll('.has-scroll-fade, ' + SCROLL_FADE_SELECTOR).forEach(el => pending.add(el));
            }
            const els = [...pending];
            pending.clear();
            els.map(measure).forEach(apply);
        }

        function schedule(el) {
            pending.add(el);
            if (!frame) frame = setTimeout(flush, 16);
        }

        // Re-check every fade region, once per batch: layout.js announces each
        // widget it sizes, and querying the whole document per announcement
        // added up on a page's first render.
        function scheduleAll() {
            rescan = true;
            if (!frame) frame = setTimeout(flush, 16);
        }

        const resizeObs = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => entries.forEach(e => schedule(e.target))) : null;

        function attach(el) {
            if (attached.has(el)) return;
            attached.add(el);
            el.addEventListener('scroll', () => schedule(el), { passive: true });
            if (resizeObs) resizeObs.observe(el);
            // content changes (console output, re-rendered lists) change the scroll extent
            new MutationObserver(() => schedule(el)).observe(el, { childList: true, subtree: true, characterData: true });
            schedule(el);
        }

        function scan(rootEl) {
            const r = rootEl || document;
            if (r.matches && r.matches(SCROLL_FADE_SELECTOR)) attach(r);
            if (r.querySelectorAll) r.querySelectorAll(SCROLL_FADE_SELECTOR).forEach(attach);
        }

        function start() {
            scan(document);
            new MutationObserver(records => {
                records.forEach(rec => rec.addedNodes.forEach(n => { if (n.nodeType === 1) scan(n); }));
            }).observe(document.body, { childList: true, subtree: true });
            // a card switching to a fixed height (Customize) or a modal opening changes overflow
            document.addEventListener('cockpit:layout-change', scheduleAll);
            window.addEventListener('resize', scheduleAll);
        }

        return { start, refresh: (el) => (el ? schedule(el) : scheduleAll()) };
    })();

    // ------------------------------------------------------ server controls
    /**
     * Header power button → Server dialog: restart the webserver, update it
     * (git pull --ff-only) and restart, or reboot the host (always confirmed).
     * While it restarts, a full-screen overlay polls /api/server/info until a
     * *new* webserver process (or a new boot) answers, then reloads the page.
     */
    const server = (function () {
        let info = null;
        let updateState = null;
        let busy = false;
        const $ = (id) => document.getElementById(id);

        function hostName() {
            const t = $('hostname-title');
            return (t && t.textContent.trim()) || 'the server';
        }

        async function loadInfo() {
            try { info = await fetchJSON('/api/server/info', { cache: 'no-store' }, 8000); } catch (e) { info = null; }
            renderInfo();
            return info;
        }

        function renderInfo() {
            const set = (id, text) => { const el = $(id); if (el) el.textContent = text; };
            if (!info) {
                ['srv-web-up', 'srv-host-up', 'srv-version'].forEach(id => set(id, '—'));
                return;
            }
            set('srv-web-up', formatDuration(info.now - info.webserver_started));
            set('srv-host-up', formatDuration(info.now - info.host_booted));
            const g = info.git || {};
            const line = $('srv-version-line');
            if (line) clear(line);
            if (g.error || !g.commit) {
                set('srv-version', '—');
                if (line) line.appendChild(h('span', { text: g.error ? `git: ${g.error}` : '' }));
                return;
            }
            set('srv-version', g.commit.hash);
            set('server-subtitle', `${g.branch} · ${info.service_unit}`);
            if (line) {
                // One fixed-height line: the subject truncates rather than wrapping
                line.append(
                    h('span.version-subject', { text: `“${g.commit.subject}”`, title: g.commit.subject }),
                    h('span', { text: formatAgo(g.commit.time * 1000) }));
                if (g.dirty) line.appendChild(h('span.chip.warn', { title: 'Tracked files have uncommitted changes; git will refuse a pull that would overwrite them' }, 'local changes'));
                if (g.ahead) line.appendChild(h('span.chip.info', { title: 'Commits on this Pi that are not on the remote' }, `${g.ahead} unpushed`));
            }
        }

        // The last result stays on screen while a re-check runs (instead of
        // flipping back to "checking"), so a reopened dialog is already its final size.
        async function checkUpdates() {
            if (!updateState) renderUpdate();
            let next;
            try {
                next = await postJSON('/api/server/check_updates', {}, 70000);
            } catch (e) {
                next = { error: e.message };
            }
            if (JSON.stringify(next) === JSON.stringify(updateState)) return;
            updateState = next;
            renderUpdate();
        }

        // Every state has the same shape (one chip row, a fixed description), so
        // the dialog never changes height as the check resolves; only a list of
        // incoming commits, which is new content, adds height.
        function renderUpdate() {
            const state = $('srv-update-state');
            const hint = $('srv-update-hint');
            const list = $('srv-update-list');
            const btn = $('srv-update-btn');
            if (!state || !list || !btn) return;
            clear(list);
            list.hidden = true;
            hint.hidden = true;
            btn.disabled = false;
            let chip;
            if (!updateState) {
                chip = h('span.chip', icon('refresh', 'spin'), 'Checking for updates');
            } else if (updateState.error) {
                chip = h('span.chip.warn', { title: updateState.error }, icon('alert-triangle'), 'Couldn’t check for updates');
            } else if ((updateState.behind || 0) > 0) {
                const n = updateState.behind;
                chip = h('span.chip.accent', icon('download'), `${n} update${n === 1 ? '' : 's'} available`);
                (updateState.incoming || []).forEach(c => list.appendChild(h('div.update-commit', { title: `${c.subject} — ${c.author}` },
                    h('code', { text: c.hash }), h('span', { text: c.subject }), h('time', { text: formatAgo(c.time * 1000) }))));
                list.hidden = !(updateState.incoming || []).length;
                if (updateState.dirty) {
                    hint.textContent = 'This checkout has uncommitted changes; git will refuse a pull that would overwrite them.';
                    hint.hidden = false;
                }
            } else {
                chip = h('span.chip.ok', icon('check'), 'Up to date');
                btn.disabled = true;
            }
            clear(state).append(chip);
        }

        function open() {
            openModal('serverModal');
            loadInfo();
            checkUpdates();
        }

        function setBusy(btn, on) {
            if (!btn) return;
            btn.classList.toggle('spinning', on);
            btn.disabled = on;
        }

        async function restart(update) {
            if (busy) return;
            busy = true;
            const btn = $(update ? 'srv-update-btn' : 'srv-restart-btn');
            setBusy(btn, true);
            const before = info || await loadInfo();
            try {
                const res = await postJSON('/api/server/restart', { update: !!update }, 600000);
                closeModal('serverModal');
                let detail = '';
                const u = res.update;
                if (u) {
                    detail = u.updated
                        ? `Updated ${u.from} → ${u.to} · ${u.commits.length} commit${u.commits.length === 1 ? '' : 's'}${u.requirements_installed ? ' · dependencies installed' : ''}`
                        : 'Already up to date — restarting anyway.';
                }
                overlay({ kind: update ? 'update' : 'restart', before, detail, unitChanged: !!(u && u.unit_changed) });
            } catch (e) {
                toast(`Couldn’t ${update ? 'update' : 'restart'} the webserver: ${e.message}`, 'error', 9000);
            } finally {
                busy = false;
                setBusy(btn, false);
                if (update) renderUpdate();
            }
        }

        async function reboot() {
            if (busy) return;
            const host = hostName();
            const ok = await confirmDialog({
                title: `Restart ${host}?`,
                body: `The Raspberry Pi reboots now. Every service, network share and remote connection, including this dashboard, goes offline for about a minute.`,
                confirmLabel: 'Restart host',
            });
            if (!ok) return;
            busy = true;
            const before = info || await loadInfo();
            try {
                await postJSON('/api/server/reboot', { confirm: 'reboot' }, 15000);
                closeModal('serverModal');
                overlay({ kind: 'reboot', before });
            } catch (e) {
                toast(`Couldn’t restart ${host}: ${e.message}`, 'error', 9000);
            } finally {
                busy = false;
            }
        }

        const KINDS = {
            restart: { title: 'Restarting webserver', steps: ['Restart requested', 'Webserver restarting', 'Back online'], icon: 'refresh', slowAfter: 45 },
            update: { title: 'Updating webserver', steps: ['Code updated', 'Webserver restarting', 'Back online'], icon: 'download', slowAfter: 60 },
            reboot: { title: null, steps: ['Shutting down', 'Booting up', 'Back online'], icon: 'power', slowAfter: 240 },
        };

        function overlay({ kind, before, detail, unitChanged }) {
            const cfg = KINDS[kind];
            const root = $('powerOverlay');
            const ring = $('power-ring');
            const stepsEl = $('power-steps');
            const title = $('power-overlay-title');
            const detailEl = $('power-overlay-detail');
            const elapsedEl = $('power-elapsed');
            const reloadBtn = $('power-reload-btn');
            root.classList.toggle('is-reboot', kind === 'reboot');
            ring.classList.remove('done');
            clear(ring).appendChild(icon(cfg.icon));
            title.textContent = cfg.title || `Restarting ${hostName()}`;
            detailEl.textContent = detail || (kind === 'reboot' ? 'This usually takes about a minute.' : 'Back in a few seconds.');
            reloadBtn.hidden = true;
            reloadBtn.onclick = () => location.reload();
            clear(stepsEl);
            const steps = cfg.steps.map(text => {
                const li = h('li', h('span.step-dot', icon('check')), h('span', { text }));
                stepsEl.appendChild(li);
                return li;
            });
            const setStep = (i) => steps.forEach((li, j) => {
                li.classList.toggle('done', j < i);
                li.classList.toggle('active', j === i);
            });
            // the update already happened; a reboot is "shutting down" until the server stops answering
            setStep(kind === 'reboot' ? 0 : 1);
            root.classList.add('open');
            document.body.style.overflow = 'hidden';
            setConnection('connecting', kind === 'reboot' ? 'Rebooting…' : 'Restarting…');

            const started = Date.now();
            const tick = setInterval(() => {
                const s = Math.floor((Date.now() - started) / 1000);
                elapsedEl.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
                if (s >= cfg.slowAfter && reloadBtn.hidden) {
                    reloadBtn.hidden = false;
                    detailEl.textContent = 'This is taking longer than usual. It may still be coming up — or reload to check.';
                }
            }, 1000);

            let sawDown = false;
            const isBack = (now) => {
                if (!now) return false;
                if (!before) return sawDown;
                return kind === 'reboot'
                    ? now.host_booted > before.host_booted + 5
                    : now.webserver_started > before.webserver_started + 0.5;
            };
            const poll = async () => {
                let now = null;
                try {
                    now = await fetchJSON('/api/server/info', { cache: 'no-store' }, 2500);
                } catch (e) {
                    if (!sawDown) {
                        sawDown = true;
                        if (kind === 'reboot') setStep(1);
                    }
                }
                if (isBack(now)) {
                    clearInterval(tick);
                    setStep(steps.length);
                    ring.classList.add('done');
                    clear(ring).appendChild(icon('check'));
                    title.textContent = 'Back online';
                    detailEl.textContent = unitChanged
                        ? 'Reloading… Note: the systemd unit changed; run scripts/service_mod.sh --install to apply it.'
                        : 'Reloading…';
                    setTimeout(() => location.reload(), unitChanged ? 4000 : 900);
                    return;
                }
                setTimeout(poll, 1000);
            };
            setTimeout(poll, 1200);
        }

        function wire() {
            const pb = $('power-btn');
            if (pb) pb.addEventListener('click', open);
            const r = $('srv-restart-btn');
            if (r) r.addEventListener('click', () => restart(false));
            const u = $('srv-update-btn');
            if (u) u.addEventListener('click', () => restart(true));
            const b = $('srv-reboot-btn');
            if (b) b.addEventListener('click', reboot);
            const a = $('srv-alerts-btn');
            if (a) a.addEventListener('click', () => openAlerts('system'));
        }

        return { open, restart, reboot, wire, loadInfo };
    })();

    // ------------------------------------------------------ command palette
    /**
     * Ctrl/⌘+K (or "/") opens a searchable list of actions. Pages contribute
     * their own via Cockpit.registerCommands(() => [{title, subtitle, icon,
     * group, keywords, run}]) — a function, so the list reflects live state
     * (e.g. "Stop X" vs "Start X") each time the palette opens.
     */
    const commandProviders = [];
    let palette = null;
    let paletteItems = [];
    let paletteIndex = 0;

    function registerCommands(provider) {
        commandProviders.push(provider);
    }

    function globalCommands() {
        const go = (path) => () => { location.href = path; };
        const theme = (t) => () => {
            store.set('cockpit.theme', t);
            if (t !== 'matrix' && store.get('cockpit.bg') === 'matrix') store.set('cockpit.bg', 'aurora');
            if (t === 'matrix') { store.set('cockpit.bg', 'matrix'); store.set('cockpit.accent', MATRIX_ACCENT); }
            applyTheme();
        };
        return [
            { group: 'Go to', title: 'Dashboard', icon: 'grid', run: go('/') },
            { group: 'Go to', title: 'Monitor', icon: 'monitor', run: go('/monitor') },
            { group: 'Go to', title: 'Charts', icon: 'chart', run: go('/charts') },
            { group: 'Go to', title: 'Speed test', icon: 'gauge', keywords: 'iperf iperf3 network bandwidth throughput tailscale wifi latency', run: go('/iperf') },
            { group: 'Go to', title: 'How temperature predictions work', icon: 'info', keywords: 'help weather forecast outliers accuracy model', run: go('/help/predictions') },
            { group: 'Layout', title: isEditing() ? 'Finish customizing' : 'Customize layout', icon: 'layout', run: () => setEditing(!isEditing()) },
            { group: 'Layout', title: 'Reset this page’s layout', icon: 'rotate-ccw', run: resetLayout },
            { group: 'Appearance', title: 'Theme: Graphite (dark)', icon: 'moon', run: theme('graphite') },
            { group: 'Appearance', title: 'Theme: Light', icon: 'sun', run: theme('light') },
            { group: 'Appearance', title: 'Theme: Auto (follow system)', icon: 'sliders', run: theme('auto') },
            { group: 'Appearance', title: 'Theme: Matrix', icon: 'terminal', keywords: 'green rain classic', run: theme('matrix') },
            prefs.contrast() === 'high'
                ? { group: 'Appearance', title: 'Contrast: standard', icon: 'sun', keywords: 'high contrast off', run: () => setColorPref('cockpit.contrast', 'standard') }
                : { group: 'Appearance', title: 'Contrast: high', icon: 'sun', keywords: 'accessibility readable legible borders', run: () => setColorPref('cockpit.contrast', 'high') },
            prefs.status() === 'colorblind'
                ? { group: 'Appearance', title: 'Status colors: standard', icon: 'check-circle', keywords: 'green red', run: () => setColorPref('cockpit.status', null) }
                : { group: 'Appearance', title: 'Status colors: colorblind-safe', icon: 'check-circle', keywords: 'color blind deuteranopia protanopia accessibility blue orange', run: () => setColorPref('cockpit.status', 'colorblind') },
            ...colors.PALETTES.filter(p => p.id !== prefs.palette()).map(p => ({
                group: 'Appearance', title: `Chart colors: ${p.name}`, icon: 'chart', keywords: 'palette series',
                run: () => setColorPref('cockpit.palette', p.id === 'default' ? null : p.id),
            })),
            ...colors.TINTS.filter(t => t.id !== prefs.tint()).map(t => ({
                group: 'Appearance', title: `Surface tint: ${t.name}`, icon: 'layers', keywords: 'background tone color',
                run: () => setColorPref('cockpit.tint', t.id === 'slate' ? null : t.id),
            })),
            ...(colors.isDefault() ? [] : [{
                group: 'Appearance', title: 'Reset colors', icon: 'rotate-ccw', keywords: 'default accent tint palette',
                run: () => { colors.reset(); applyTheme(); syncAppearancePanel(); },
            }]),
            { group: 'Settings', title: 'Open settings', icon: 'sliders', run: () => window.openSettingsModal() },
            { group: 'Server', title: 'Restart webserver', icon: 'refresh', keywords: 'dashboard service reload', run: () => server.restart(false) },
            { group: 'Server', title: 'Update & restart webserver', icon: 'download', keywords: 'git pull upgrade', run: () => server.restart(true) },
            { group: 'Server', title: 'Restart host…', icon: 'power', danger: true, keywords: 'reboot pi', run: () => server.reboot() },
            { group: 'Server', title: 'Server info & updates', icon: 'server', keywords: 'version commit uptime', run: () => server.open() },
            // The Charts page registers the full Alerts set (static/alerts.js); elsewhere these lead there
            ...(window.Alerts ? [] : [
                { group: 'Alerts', title: 'Alerts & notifications', icon: 'bell', keywords: 'threshold ntfy notify reboot', run: go('/charts#alerts') },
                { group: 'Alerts', title: 'Service alerts', icon: 'server', keywords: 'down crash restart systemd watch dashboard', run: go('/charts#alerts/system') },
                { group: 'Alerts', title: 'Pause notifications for 1 hour', icon: 'bell-off', keywords: 'mute silence maintenance', run: pauseNotifications },
            ]),
        ];
    }

    /** Alerts & notifications (static/alerts.js) live on Charts; other pages link there. */
    function openAlerts(tab) {
        if (window.Alerts) {
            closeModal('serverModal');
            window.Alerts.open(tab);
        } else {
            location.href = `/charts#alerts${tab ? '/' + tab : ''}`;
        }
    }

    async function pauseNotifications() {
        try {
            const res = await postJSON('/api/notify/mute', { minutes: 60 }, 10000);
            toast(`Notifications paused until ${formatClock(res.muted_until * 1000)}`, 'success');
        } catch (e) {
            toast(`Couldn’t pause notifications: ${e.message}`, 'error', 8000);
        }
    }

    function buildPalette() {
        const input = h('input.input.palette-input', {
            type: 'text', placeholder: 'Search actions, services, automations…', autocomplete: 'off',
            spellcheck: 'false', 'aria-label': 'Search commands', role: 'combobox', 'aria-expanded': 'true',
            'aria-controls': 'palette-list',
        });
        const list = h('div.palette-list#palette-list', { role: 'listbox' });
        const modal = h('div.modal.palette-modal#paletteModal', { role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Command palette' },
            h('div.modal-content.palette',
                h('div.palette-search', icon('search'), input, h('kbd', { text: 'esc' })),
                list,
                h('div.palette-foot', h('span', h('kbd', { text: '↑↓' }), ' navigate'), h('span', h('kbd', { text: '↵' }), ' run'))));
        document.body.appendChild(modal);
        input.addEventListener('input', () => renderPalette(input.value));
        input.addEventListener('keydown', (e) => {
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                movePalette(e.key === 'ArrowDown' ? 1 : -1);
            } else if (e.key === 'Enter') {
                e.preventDefault();
                runPaletteItem(paletteIndex);
            }
        });
        list.addEventListener('click', (e) => {
            const row = e.target.closest('.palette-item');
            if (row) runPaletteItem(parseInt(row.dataset.index, 10));
        });
        list.addEventListener('mousemove', (e) => {
            const row = e.target.closest('.palette-item');
            if (row && parseInt(row.dataset.index, 10) !== paletteIndex) {
                paletteIndex = parseInt(row.dataset.index, 10);
                highlightPalette();
            }
        });
        palette = { modal, input, list };
    }

    function allCommands() {
        let cmds = [];
        commandProviders.forEach(p => {
            try { cmds = cmds.concat(p() || []); } catch (e) { console.error('command provider failed', e); }
        });
        return cmds.concat(globalCommands());
    }

    /**
     * Every query word must appear in the text (any order). Score favours
     * matches early in the text and at word starts; -1 = no match.
     */
    function fuzzyScore(text, query) {
        if (!query) return 0;
        const t = text.toLowerCase();
        let score = 0;
        for (const word of query.split(/\s+/).filter(Boolean)) {
            const idx = t.indexOf(word);
            if (idx === -1) return -1;
            score += 100 - Math.min(idx, 90) + (idx === 0 || /[\s:(/-]/.test(t[idx - 1]) ? 40 : 0);
        }
        return score;
    }

    function renderPalette(query) {
        const q = String(query || '').toLowerCase().trim();
        const scored = [];
        allCommands().forEach((cmd, order) => {
            const hay = `${cmd.title} ${cmd.subtitle || ''} ${cmd.group || ''} ${cmd.keywords || ''}`;
            const s = fuzzyScore(hay, q);
            if (s >= 0) scored.push({ cmd, s, order });
        });
        if (q) scored.sort((a, b) => b.s - a.s || a.order - b.order);
        paletteItems = scored.slice(0, 60).map(x => x.cmd);
        paletteIndex = 0;
        clear(palette.list);
        if (!paletteItems.length) {
            palette.list.appendChild(h('div.palette-empty', { text: 'No matching actions' }));
            return;
        }
        let lastGroup = null;
        paletteItems.forEach((cmd, i) => {
            if (!q && cmd.group !== lastGroup) {
                palette.list.appendChild(h('div.palette-group', { text: cmd.group || '' }));
                lastGroup = cmd.group;
            }
            palette.list.appendChild(h('div.palette-item', { role: 'option', dataset: { index: String(i) }, class: cmd.danger ? 'is-danger' : '' },
                h('span.palette-icon', icon(cmd.icon || 'arrow-right')),
                h('span.palette-text', h('span.palette-title', { text: cmd.title }),
                    cmd.subtitle ? h('span.palette-sub', { text: cmd.subtitle }) : null),
                q && cmd.group ? h('span.palette-tag', { text: cmd.group }) : null));
        });
        highlightPalette();
    }

    function highlightPalette() {
        palette.list.querySelectorAll('.palette-item').forEach(el => {
            const on = parseInt(el.dataset.index, 10) === paletteIndex;
            el.classList.toggle('is-active', on);
            el.setAttribute('aria-selected', on ? 'true' : 'false');
            if (on) el.scrollIntoView({ block: 'nearest' });
        });
    }

    function movePalette(delta) {
        if (!paletteItems.length) return;
        paletteIndex = (paletteIndex + delta + paletteItems.length) % paletteItems.length;
        highlightPalette();
    }

    function runPaletteItem(i) {
        const cmd = paletteItems[i];
        if (!cmd) return;
        closeModal(palette.modal);
        setTimeout(() => {
            try { cmd.run(); } catch (e) { toast(`Action failed: ${e.message}`, 'error'); }
        }, 10);
    }

    function openPalette() {
        if (!palette) buildPalette();
        palette.input.value = '';
        renderPalette('');
        openModal(palette.modal);
        setTimeout(() => palette.input.focus(), 20);
    }

    document.addEventListener('keydown', (e) => {
        const typing = e.target && (e.target.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(e.target.tagName));
        if ((e.key === 'k' || e.key === 'K') && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            if (palette && isModalOpen(palette.modal)) closeModal(palette.modal); else openPalette();
        } else if (e.key === '/' && !typing && !openStack.length) {
            e.preventDefault();
            openPalette();
        }
    });

    // ------------------------------------------------- stale page reload
    /**
     * A home-screen web app resumed from the app switcher keeps running the
     * page it loaded hours ago: restarting the webserver doesn't reload it, so
     * fixes never reach the phone. Each page carries the start time of the
     * server process that rendered it (<meta name="cockpit-server-started">).
     * When the tab comes back and the server has restarted since, the page
     * reloads itself (a resume is the least disruptive moment), or offers a
     * Reload toast if a dialog is open / a field has focus / Customize is on.
     */
    const freshness = (function () {
        const meta = document.querySelector('meta[name="cockpit-server-started"]');
        const started = meta ? parseFloat(meta.content) : NaN;
        let checking = false;
        let offered = false;

        function busy() {
            const el = document.activeElement;
            const typing = !!el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
            return typing || isEditing() || !!document.querySelector('.modal.open');
        }

        async function check() {
            if (!isFinite(started) || checking || document.visibilityState !== 'visible') return false;
            checking = true;
            try {
                const info = await fetchJSON('/api/server/info', { cache: 'no-store' }, 5000);
                if (!info || !(Math.abs(Number(info.webserver_started) - started) > 1)) return false;
                if (!busy()) {
                    location.reload();
                } else if (!offered) {
                    offered = true;
                    toast('The dashboard was updated', 'info', 15000, { label: 'Reload', run: () => location.reload() });
                }
                return true;
            } catch (e) {
                return false;   // server unreachable: nothing to compare against
            } finally {
                checking = false;
            }
        }

        function start() {
            document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible') check(); });
            window.addEventListener('pageshow', (e) => { if (e.persisted) check(); });
        }
        return { start, check, started };
    })();

    // ------------------------------------------------ safe-area insets
    /**
     * Safe-area insets in an iPhone home-screen app. Its first frames are laid
     * out with every env(safe-area-inset-*) at 0 and the real values arrive a
     * few frames later: the header started under the status bar and the tab
     * bar over the home indicator, then both jumped (a launch recording on
     * 2026-12-16: three frames at 0, then +62px at the top, +34px at the
     * bottom). The boot script in base.html stands in this device's insets
     * from last launch, in this orientation (`cockpit.safeArea`, per device,
     * never synced), for the --safe-* variables everything reads. This probes
     * the real ones and, once they arrive, saves them and hands --safe-* back
     * to env() in the same frame (a ResizeObserver callback runs before
     * paint), so a right guess moves nothing. Insets that never arrive within
     * SETTLE_MS drop the guess and its saved entry. A browser tab is left
     * alone: its insets are there from the first frame.
     */
    const safeArea = (function () {
        const KEY = 'cockpit.safeArea';
        const SIDES = ['top', 'right', 'bottom', 'left'];
        const SETTLE_MS = 1500;
        const root = document.documentElement;
        // what the load report carries: was a guess used, how the real insets
        // moved (ms since navigation, [top, right, bottom, left] px), and the end
        const state = { standalone: false, guess: null, timeline: [], settled: null };
        const orientation = () => (window.innerWidth > window.innerHeight ? 'landscape' : 'portrait');
        const ms = () => Math.round(performance.now());

        function load() {
            try {
                const v = JSON.parse(localStorage.getItem(KEY) || 'null');
                return v && typeof v === 'object' ? v : {};
            } catch (e) {
                return {};
            }
        }

        function save(key, insets) {
            const saved = load();
            if (insets) saved[key] = insets;
            else delete saved[key];
            try {
                if (Object.keys(saved).length) localStorage.setItem(KEY, JSON.stringify(saved));
                else localStorage.removeItem(KEY);
            } catch (e) { /* storage full or blocked: next launch just jumps */ }
        }

        function start() {
            state.standalone = !!(navigator.standalone ||
                (window.matchMedia && matchMedia('(display-mode: standalone)').matches));
            if (!state.standalone) return;
            if (root.hasAttribute('data-safe-guess')) state.guess = load()[orientation()] || null;
            const probe = document.createElement('div');
            probe.id = 'cockpit-safe-probe';
            probe.setAttribute('aria-hidden', 'true');
            probe.style.cssText = 'position:fixed;left:0;top:0;width:0;height:0;box-sizing:content-box;'
                + 'visibility:hidden;pointer-events:none;padding:env(safe-area-inset-top,0px) '
                + 'env(safe-area-inset-right,0px) env(safe-area-inset-bottom,0px) env(safe-area-inset-left,0px)';
            document.body.appendChild(probe);
            const read = () => {
                const cs = getComputedStyle(probe);
                return [cs.paddingTop, cs.paddingRight, cs.paddingBottom, cs.paddingLeft]
                    .map(v => Math.round(parseFloat(v) || 0));
            };
            let ro = null;
            let timer = null;

            function finish(insets, why) {
                if (state.settled) return;
                state.settled = { t: ms(), why, insets };
                if (why === 'insets') save(orientation(), insets);
                else if (state.guess) save(orientation(), null);
                SIDES.forEach(side => root.style.removeProperty('--safe-' + side));
                root.removeAttribute('data-safe-guess');
                if (ro) ro.disconnect();
                clearTimeout(timer);
                probe.remove();
            }

            // Runs after layout (ResizeObserver), so reading the probe's style
            // costs nothing extra, and a change made here is laid out again
            // before the frame paints.
            function check() {
                const insets = read();
                const last = state.timeline[state.timeline.length - 1];
                if (!last || last.insets.join() !== insets.join()) state.timeline.push({ t: ms(), insets });
                if (insets.some(v => v > 0)) finish(insets, 'insets');
            }

            if (window.ResizeObserver) {
                ro = new ResizeObserver(check);
                // border-box: the insets are the probe's padding, and the
                // default (content-box, 0x0 here) never changes, so it never fired
                ro.observe(probe, { box: 'border-box' });
            }
            timer = setTimeout(() => {
                check();
                finish(read(), 'timeout');
            }, SETTLE_MS);
        }

        return { start, state };
    })();

    // ------------------------------------------------ scroll jump reporter
    /*
     * Page-load timing, as this browser measured it: navigation (DNS, connect,
     * first byte, HTML, DOMContentLoaded, load), paints and every resource,
     * sent once per load to POST /api/client/load_report (read back with GET
     * /api/client/load_reports; journalctl -u pi-dashboard | grep load-report).
     * A slow load on a phone then shows where its seconds went (the network
     * before the first byte, a file, or the page's own work) instead of being
     * guessed at. Sent 4 s after `load`, so late requests are in it too.
     */
    const loadReporter = (function () {
        const SETTLE_MS = 4000;
        const ms = (v) => (typeof v === 'number' && v > 0 ? Math.round(v) : 0);
        const path = (url) => { try { const u = new URL(url, location.href); return u.origin === location.origin ? u.pathname + u.search : u.href; } catch (e) { return String(url); } };

        function collect() {
            const perf = window.performance;
            if (!perf || !perf.getEntriesByType) return null;
            const nav = perf.getEntriesByType('navigation')[0];
            const navOut = {};
            if (nav) {
                ['redirectStart', 'redirectEnd', 'fetchStart', 'domainLookupStart', 'domainLookupEnd', 'connectStart',
                    'connectEnd', 'secureConnectionStart', 'requestStart', 'responseStart', 'responseEnd', 'domInteractive',
                    'domContentLoadedEventEnd', 'loadEventEnd', 'transferSize', 'encodedBodySize'].forEach(k => { navOut[k] = ms(nav[k]); });
                navOut.type = nav.type;
                navOut.protocol = nav.nextHopProtocol || '';
                navOut.redirects = nav.redirectCount || 0;
            }
            const paints = {};
            perf.getEntriesByType('paint').forEach(p => { paints[p.name] = ms(p.startTime); });
            const resources = perf.getEntriesByType('resource').slice(0, 60).map(r => ({
                url: path(r.name).slice(0, 120), type: r.initiatorType, start: ms(r.startTime),
                connect: ms(r.connectEnd - r.connectStart), firstByte: ms(r.responseStart), end: ms(r.responseEnd),
                kb: Math.round((r.transferSize || 0) / 102.4) / 10,
            }));
            return {
                page: location.pathname, host: location.host, standalone: !!(navigator.standalone ||
                    (window.matchMedia && matchMedia('(display-mode: standalone)').matches)),
                ua: navigator.userAgent, timeOrigin: Math.round(perf.timeOrigin || 0), at: Date.now(),
                visibility: document.visibilityState, nav: navOut, paints, resources,
                colorScheme: window.matchMedia ? (matchMedia('(prefers-color-scheme: dark)').matches ? 'dark' : 'light') : '',
                safeArea: safeArea.state,
            };
        }

        function send() {
            const report = collect();
            if (!report) return;
            const body = JSON.stringify(report);
            if (!(navigator.sendBeacon && navigator.sendBeacon('/api/client/load_report', new Blob([body], { type: 'application/json' })))) {
                fetch('/api/client/load_report', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body, keepalive: true }).catch(() => {});
            }
        }

        function start() {
            const later = () => setTimeout(send, SETTLE_MS);
            if (document.readyState === 'complete') later();
            else window.addEventListener('load', later, { once: true });
        }

        return { start, collect };
    })();

    /**
     * Instrumentation for "the page jumps by itself": when the window scrolls
     * by MIN_JUMP_PX or more in one step with no touch / wheel / key input in
     * the last QUIET_MS, report it to the server log (journalctl -u
     * pi-dashboard | grep scroll-jump) with what resized just before it, the
     * viewport metrics and the iOS healer's state. A jump on a real phone then
     * names its own cause instead of being guessed at from a screen recording.
     */
    const jumpReporter = (function () {
        const QUIET_MS = 3000;
        const MIN_JUMP_PX = 40;
        const RECENT_MS = 1500;
        const MAX_REPORTS = 10;          // per page load
        let touching = false;
        let lastInput = -Infinity;
        let lastY = null;
        let reports = 0;
        let lastReport = null;
        const WATCH = '.widget, .section, .page-head, main';
        const resized = [];
        const heights = new WeakMap();
        const now = () => performance.now();

        function describe(el) {
            if (!el || !el.tagName) return '?';
            if (el.id) return '#' + el.id;
            const wid = el.dataset && (el.dataset.widgetId || el.dataset.sectionId || el.dataset.sortId);
            const cls = (typeof el.className === 'string' ? el.className : '').trim().split(/\s+/).slice(0, 2).join('.');
            return el.tagName.toLowerCase() + (cls ? '.' + cls : '') + (wid ? `[${wid}]` : '');
        }

        // Every scroll / focus API call, with where it came from: a jump with
        // one of these just before it was our code; without, it was the engine.
        const calls = [];
        const mutated = [];
        function wrap(obj, name, label) {
            const orig = obj && obj[name];
            if (typeof orig !== 'function') return;
            obj[name] = function () {
                try {
                    const stack = String(new Error().stack || '').split('\n').slice(1, 6)
                        .map(l => l.trim().replace(/https?:\/\/[^/]+/g, '').replace(/\?v=\d+/g, '')).join(' < ');
                    calls.push({ t: now(), what: label, el: this && this.nodeType === 1 ? describe(this) : null,
                        args: Array.prototype.slice.call(arguments, 0, 2).map(a => typeof a === 'object' ? JSON.stringify(a) : String(a)).join(','),
                        stack });
                    if (calls.length > 40) calls.shift();
                } catch (e) { /* never break the call */ }
                return orig.apply(this, arguments);
            };
        }
        function instrument() {
            wrap(window, 'scrollTo', 'window.scrollTo');
            wrap(window, 'scrollBy', 'window.scrollBy');
            wrap(window, 'scroll', 'window.scroll');
            wrap(Element.prototype, 'scrollIntoView', 'scrollIntoView');
            wrap(Element.prototype, 'scrollTo', 'el.scrollTo');
            wrap(Element.prototype, 'scrollBy', 'el.scrollBy');
            wrap(HTMLElement.prototype, 'focus', 'focus');
            wrap(SVGElement.prototype, 'focus', 'svg.focus');
            ['focusin', 'focusout'].forEach(type => document.addEventListener(type, (e) => {
                calls.push({ t: now(), what: type, el: describe(e.target) });
                if (calls.length > 40) calls.shift();
            }, true));
        }

        // Card heights, from a ResizeObserver: it reports every size change after
        // layout and before paint (so it sees each state a paint could show)
        // without forcing a layout of its own. This used to read every card's
        // offsetHeight after every DOM mutation batch, which forced a synchronous
        // layout per batch: dozens during a page's first render, and one on every
        // live update (each socket push, each clock tick) for as long as the page
        // stayed open. snapshot() still measures once just before a report, which
        // also covers browsers without ResizeObserver and headless runs, where
        // rendering steps (and so its callbacks) never happen.
        function snapshot() {
            const t = now();
            document.querySelectorAll(WATCH).forEach(el => {
                const hgt = el.offsetHeight;
                const prev = heights.get(el);
                heights.set(el, hgt);
                if (prev !== undefined && prev !== hgt) resized.push({ t, el: describe(el), dh: hgt - prev });
            });
            while (resized.length > 60) resized.shift();
        }
        const observed = new WeakSet();
        let sizes = null;
        function watch(el) {
            if (sizes && el.nodeType === 1 && !observed.has(el)) {
                observed.add(el);
                sizes.observe(el);
            }
        }
        function watchAdded(node) {
            if (node.nodeType !== 1) return;
            if (node.matches(WATCH)) watch(node);
            node.querySelectorAll(WATCH).forEach(watch);
        }
        function onResize(entries) {
            const t = now();
            entries.forEach(e => {
                const el = e.target;
                if (!el.isConnected) {  // removed from the page: not a resize
                    sizes.unobserve(el);
                    observed.delete(el);
                    heights.delete(el);
                    return;
                }
                const box = e.borderBoxSize && e.borderBoxSize[0];
                const hgt = Math.round(box ? box.blockSize : el.offsetHeight);
                const prev = heights.get(el);
                heights.set(el, hgt);
                if (prev !== undefined && prev !== hgt) resized.push({ t, el: describe(el), dh: hgt - prev });
            });
            while (resized.length > 60) resized.shift();
        }

        // A short timeline of where the page was: every scroll event, and every
        // DOM mutation batch once the page has loaded (reading scrollY there
        // lays the page out, which is where an engine-side adjustment would
        // happen, so `k: 'm'` with a new y and no scroll event yet means the
        // browser moved the page while laying it out). Not sampled during the
        // first load: a layout per mutation batch is what made loads slow.
        const trace = [];
        let traceFrom = Infinity;
        function sample(k) {
            if (now() < traceFrom) return;
            const se = document.scrollingElement || document.documentElement;
            const vv = window.visualViewport;
            trace.push({ t: now(), k, y: Math.round(window.scrollY), h: se.scrollHeight,
                vt: vv ? Math.round(vv.offsetTop) : null, vh: vv ? Math.round(vv.height) : null });
            while (trace.length > 80) trace.shift();
        }

        // The card just under the header: where the reader was, and where the
        // jump put them. A jump that always lands with some card flush under
        // the header is an alignment; one that doesn't is an offset.
        function underHeader() {
            try {
                const header = document.querySelector('.app-header');
                const hb = header ? header.getBoundingClientRect().bottom : 0;
                const hit = document.elementFromPoint(window.innerWidth / 2, hb + 4);
                const card = hit && hit.closest('[data-widget-id], .section, .widget, .card');
                return card ? { el: describe(card), top: Math.round(card.getBoundingClientRect().top - hb) } : null;
            } catch (e) {
                return null;
            }
        }
        let atRest = null;         // where the page settled after the last scroll
        let restTimer = null;
        let lastScrollAt = -Infinity;
        let lastDiscrete = -Infinity;
        let lastTouchEnd = -Infinity;

        function insetBottom() {
            const probe = document.createElement('div');
            probe.style.cssText = 'position:fixed;visibility:hidden;pointer-events:none;height:env(safe-area-inset-bottom,0px)';
            document.body.appendChild(probe);
            const v = probe.offsetHeight;
            probe.remove();
            return v;
        }

        // A jump: a big step that hits a page at rest (nothing scrolled for
        // REST_MS) with no finger down. Momentum and the user's own drags are
        // continuous streams of scroll events, so neither qualifies, which is
        // why this no longer waits QUIET_MS after the last touch: the jumps
        // that matter land about a second after the user stops scrolling.
        const REST_MS = 250;
        function onScroll() {
            const t = now();
            const y = window.scrollY;
            const dy = lastY === null ? 0 : y - lastY;
            const restedMs = t - lastScrollAt;
            const before = atRest;
            lastY = y;
            lastScrollAt = t;
            sample('s');
            clearTimeout(restTimer);
            restTimer = setTimeout(() => {
                const se = document.scrollingElement || document.documentElement;
                atRest = { y: Math.round(window.scrollY), h: se.scrollHeight, under: underHeader() };
            }, REST_MS);
            // momentum starts the moment the finger lifts, so a page that's
            // been still for a while can still be flung right after a touchend
            const resting = (restedMs >= REST_MS && t - lastTouchEnd >= REST_MS) || t - lastInput >= QUIET_MS;
            // a wheel notch, a key (space, PgDn) or a scrollbar click moves a
            // resting page in one step too: those are the user's
            const discrete = t - lastDiscrete < 1000;
            if (touching || discrete || !resting || Math.abs(dy) < MIN_JUMP_PX || reports >= MAX_REPORTS) return;
            reports++;
            snapshot();
            const se = document.scrollingElement || document.documentElement;
            const vv = window.visualViewport;
            const healer = window.viewportHealer;
            const css = (el, p) => (el ? getComputedStyle(el)[p] : null);
            const report = {
                v: 2,
                page: location.pathname,
                dy: Math.round(dy), y: Math.round(y), max: se.scrollHeight - se.clientHeight,
                restedMs: Math.round(Math.min(restedMs, 1e6)),
                before,
                after: { y: Math.round(y), h: se.scrollHeight, under: underHeader() },
                inner: [window.innerWidth, window.innerHeight],
                client: se.clientHeight,
                vv: vv ? [Math.round(vv.height), Math.round(vv.offsetTop), vv.scale, Math.round(vv.pageTop)] : null,
                insetBottom: insetBottom(),
                bodyPad: css(document.body, 'paddingBottom'),
                standalone: !!window.navigator.standalone,
                sinceInputMs: isFinite(lastInput) ? Math.round(t - lastInput) : null,
                resized: resized.filter(r => t - r.t < RECENT_MS).map(r => ({ ago: Math.round(t - r.t), el: r.el, dh: r.dh })),
                calls: calls.filter(c => t - c.t < 3000).map(c => Object.assign({}, c, { t: undefined, ago: Math.round(t - c.t) })),
                mutated: mutated.filter(m => t - m.t < 600).map(m => ({ ago: Math.round(t - m.t), n: m.n, els: m.els })),
                active: describe(document.activeElement),
                anchor: [css(document.documentElement, 'overflowAnchor'), css(document.body, 'overflowAnchor'),
                    css(document.querySelector('.widget, .card'), 'overflowAnchor')],
                healer: healer && healer.stats ? {
                    heals: healer.stats.heals, deferred: healer.stats.deferred,
                    armed: typeof healer.isArmed === 'function' ? healer.isArmed() : 'old',
                    last: healer.stats.lastAssessment && healer.stats.lastAssessment.reason,
                } : null,
                server: freshness.started,
                ua: navigator.userAgent.slice(0, 160),
            };
            lastReport = report;
            // Send a moment later, so the timeline shows what followed too
            // (did it move back, did the page height change after).
            setTimeout(() => {
                report.trace = trace.filter(s => s.t > t - 2500).map(s => Object.assign({}, s, { t: Math.round(s.t - t) }));
                const body = JSON.stringify(report);
                try {
                    if (!(navigator.sendBeacon && navigator.sendBeacon('/api/client/scroll_jump', new Blob([body], { type: 'application/json' })))) {
                        fetch('/api/client/scroll_jump', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body, keepalive: true }).catch(() => {});
                    }
                } catch (e) { /* diagnostics must never break the page */ }
            }, 400);
        }

        function input() { lastInput = now(); }

        function start() {
            if (window.ResizeObserver) {
                sizes = new ResizeObserver(onResize);
                document.querySelectorAll(WATCH).forEach(watch);
            }
            instrument();
            new MutationObserver((records) => {
                const t = now();
                const seen = new Set();
                records.forEach(r => {
                    const el = r.target.nodeType === 1 ? r.target : r.target.parentElement;
                    if (el && seen.size < 6) seen.add(describe(el) + (r.type === 'attributes' ? '@' + r.attributeName : r.type === 'childList' ? '+' : '~'));
                    if (r.type === 'childList') r.addedNodes.forEach(watchAdded);
                });
                mutated.push({ t, n: records.length, els: [...seen] });
                while (mutated.length > 40) mutated.shift();
                sample('m');
            }).observe(document.body, { childList: true, subtree: true, attributes: true, characterData: true });
            const traceLater = () => { traceFrom = now() + 3000; };
            if (document.readyState === 'complete') traceLater();
            else window.addEventListener('load', traceLater, { once: true });
            lastY = window.scrollY;
            const opts = { passive: true, capture: true };
            window.addEventListener('touchstart', () => { touching = true; input(); }, opts);
            window.addEventListener('touchend', (e) => { touching = !!(e.touches && e.touches.length); lastTouchEnd = now(); input(); }, opts);
            window.addEventListener('touchcancel', () => { touching = false; lastTouchEnd = now(); input(); }, opts);
            ['touchmove', 'wheel', 'keydown', 'pointerdown', 'mousedown'].forEach(type => window.addEventListener(type, input, opts));
            ['wheel', 'keydown', 'mousedown'].forEach(type => window.addEventListener(type, () => { lastDiscrete = now(); }, opts));
            window.addEventListener('scroll', onScroll, { passive: true });
        }
        function state() {
            return { touching, sinceInputMs: Math.round(now() - lastInput), lastY, reports, last: lastReport, atRest, traceLength: trace.length };
        }
        return { start, state };
    })();

    // ------------------------------------------------------ legacy globals
    window.showToast = toast;
    // Pages override this (function declaration in the page script) to fill in
    // their own fields first, then call Cockpit.openSettings().
    window.openSettingsModal = function () { openSettings(); };
    window.closeSettingsModal = function () { closeModal('settingsModal'); };
    window.closeModal = function (id) { closeModal(id || document.querySelector('.modal.open')); };

    window.Cockpit = {
        store, h, icon, clear, morph,
        formatBytes, formatDuration, formatAgo, formatClock, humanizeName, severity,
        toast, openModal, closeModal, isModalOpen, confirm: confirmDialog,
        setConnection, fetchJSON, postJSON, plotly,
        sparkline, Series, colorPicker, gradients,
        prefs, applyTheme, colors, cssVar, hexToRgb, seriesColors, plotlyTheme,
        openSettings, selectSettingsTab,
        setEditing, isEditing, pageKey,
        matrix,
        registerCommands, openPalette, server, deviceClass, scrollFades, freshness, jumpReporter, loadReporter, safeArea,
        sync,
        // pages start after: the first sync pull, the layout-key migration, and series renames
        ready: sync.ready.then(() => applySeriesRenames()).catch(() => false),
        applySeriesRenames, applySeriesRenameMap,
    };

    function boot() {
        safeArea.start();
        applyTheme();
        screenEdges.start();
        wireShell();
        scrollFades.start();
        freshness.start();
        jumpReporter.start();
        loadReporter.start();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', boot);
    } else {
        boot();
    }
})();
