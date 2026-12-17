/**
 * Alerts & notifications dialog (Charts page → Alerts, a chart's bell, or
 * /charts#alerts from anywhere): threshold rules on chart data, delivery
 * channels (ntfy today), system alerts (unexpected reboots), and history.
 *
 * Talks to /api/notify/* (routes/notify_api.py). The server owns everything:
 * rules are evaluated there whether or not a page is open, and stored in
 * config/notifications.json, which can also be edited by hand. While a rule is
 * edited, a debounced preview replays the draft over the last 7 days with the
 * server's own state machine, so the filters (hold, repeat, smoothing,
 * hysteresis) can be tuned against real data before saving.
 *
 * window.Alerts also owns the rules summary the Charts page draws from
 * (threshold lines, bells): refreshSummary() / onChange(fn).
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const $ = (id) => document.getElementById(id);

    // ------------------------------------------------------------ presets
    const HOLD = [['0', 'Immediately'], ['1m', '1 minute'], ['2m', '2 minutes'], ['5m', '5 minutes'], ['10m', '10 minutes'],
        ['15m', '15 minutes'], ['30m', '30 minutes'], ['1h', '1 hour'], ['2h', '2 hours'], ['6h', '6 hours']];
    const REPEAT = [['0', 'Never, notify once'], ['15m', 'Every 15 minutes'], ['30m', 'Every 30 minutes'], ['1h', 'Every hour'],
        ['2h', 'Every 2 hours'], ['6h', 'Every 6 hours'], ['12h', 'Every 12 hours'], ['1d', 'Every day']];
    const WINDOW = [['1m', '1 minute'], ['5m', '5 minutes'], ['10m', '10 minutes'], ['15m', '15 minutes'], ['30m', '30 minutes'],
        ['1h', '1 hour'], ['6h', '6 hours']];
    const STALE = [['5m', '5 minutes'], ['10m', '10 minutes'], ['15m', '15 minutes'], ['30m', '30 minutes'], ['1h', '1 hour'],
        ['2h', '2 hours'], ['6h', '6 hours'], ['1d', '1 day']];
    const SVC_HOLD = [['0', 'Immediately'], ['15s', '15 seconds'], ['30s', '30 seconds'], ['1m', '1 minute'], ['2m', '2 minutes'],
        ['5m', '5 minutes'], ['15m', '15 minutes']];
    const CLEAR = [['0', 'Immediately'], ['1m', '1 minute'], ['5m', '5 minutes'], ['15m', '15 minutes'], ['30m', '30 minutes'], ['1h', '1 hour']];
    const REDUCE = [['latest', 'Latest reading'], ['avg', 'Average'], ['median', 'Median'], ['min', 'Lowest'], ['max', 'Highest']];
    const PRIORITY = [['low', 'Low'], ['default', 'Normal'], ['high', 'High'], ['urgent', 'Urgent']];
    // ntfy.sh asks Firebase to wake an Android phone only at High and above;
    // lower levels wait until the phone is next used (unless the ntfy app has
    // instant delivery on). iOS delivers every level at once.
    const ANDROID_WAITS = 'A locked Android phone may not see it until it’s next used.';
    const PRIORITY_HINT = {
        low: `Delivered quietly, no sound. ${ANDROID_WAITS}`,
        default: `A normal notification. ${ANDROID_WAITS}`,
        high: 'Wakes a locked phone; long vibration, stands out on the lock screen.',
        urgent: 'The most insistent: breaks through on Android; marked time-sensitive on iOS.',
    };
    const PRIORITY_NOTE = 'High and Urgent wake a locked Android phone; Normal and Low can wait until it’s next used.';
    const STATE = {
        firing: ['Firing', 'bad'], clearing: ['Clearing', 'warn'], pending: ['Pending', 'warn'], ok: ['OK', 'ok'],
        no_data: ['No recent data', ''], missing: ['Series not found', 'bad'], disabled: ['Off', ''], error: ['Invalid', 'bad'],
    };
    const BACKTEST_DAYS = 7;

    // ------------------------------------------------------------ durations (mirror notify/model.py)
    const UNIT_S = { s: 1, m: 60, h: 3600, d: 86400 };

    function parseDur(v) {
        if (typeof v === 'number') return v;
        const s = String(v == null ? '' : v).trim().toLowerCase();
        if (/^\d+(\.\d+)?$/.test(s)) return parseFloat(s);
        let total = 0;
        s.replace(/(\d+(?:\.\d+)?)\s*([smhd])/g, (_, n, u) => { total += parseFloat(n) * UNIT_S[u]; return ''; });
        return total;
    }

    function fmtDur(sec) {
        sec = Math.round(sec);
        if (sec <= 0) return '0';
        let out = '';
        ['d', 'h', 'm', 's'].forEach(u => {
            const n = Math.floor(sec / UNIT_S[u]);
            if (n) { out += n + u; sec -= n * UNIT_S[u]; }
        });
        return out;
    }

    /** "45 s", "10 min", "1h 10m", "3d 4h" */
    function humanDur(sec) {
        sec = Math.max(0, Math.round(sec));
        if (sec < 60) return `${sec} s`;
        if (sec < 3600) return `${Math.floor(sec / 60)} min`;
        if (sec < 86400) {
            const hh = Math.floor(sec / 3600);
            const mm = Math.floor((sec % 3600) / 60);
            return mm ? `${hh}h ${String(mm).padStart(2, '0')}m` : `${hh}h`;
        }
        const d = Math.floor(sec / 86400);
        const hh = Math.floor((sec % 86400) / 3600);
        return hh ? `${d}d ${hh}h` : `${d}d`;
    }

    /** For sentences: "10 minutes", "1 hour", "1 hour 30 minutes" */
    function wordsDur(sec) {
        sec = Math.round(sec);
        const parts = [];
        [['day', 86400], ['hour', 3600], ['minute', 60], ['second', 1]].forEach(([w, n]) => {
            const k = Math.floor(sec / n);
            if (k) { parts.push(`${k} ${w}${k === 1 ? '' : 's'}`); sec -= k * n; }
        });
        return parts.slice(0, 2).join(' ') || '0 seconds';
    }

    /** Before a noun: "5-minute", "1-hour"; "1h 30m" when it doesn't fit one unit */
    function adjDur(sec) {
        const one = [['day', 86400], ['hour', 3600], ['minute', 60], ['second', 1]].find(([, n]) => sec >= n && sec % n === 0);
        return one ? `${sec / one[1]}-${one[0]}` : humanDur(sec);
    }

    /** "every hour", "every 15 minutes" */
    function everyDur(sec) {
        const one = [['day', 86400], ['hour', 3600], ['minute', 60]].find(([, n]) => sec === n);
        return one ? `every ${one[0]}` : `every ${wordsDur(sec)}`;
    }

    // ------------------------------------------------------------ numbers (mirror notify/alerts.py)
    function fmtNum(v) {
        const a = Math.abs(v);
        if (a >= 1000) return Math.round(v).toLocaleString();
        let s = a >= 100 ? v.toFixed(0) : a >= 10 ? v.toFixed(1) : v.toFixed(2);
        if (s.includes('.')) s = s.replace(/0+$/, '').replace(/\.$/, '');
        return s === '-0' ? '0' : s;
    }

    function withUnits(text, units) {
        units = (units || '').trim();
        if (!units) return text;
        return units === '%' ? `${text}%` : `${text} ${units}`;
    }

    const fmtValue = (v, units) => (typeof v === 'number' ? withUnits(fmtNum(v), units) : '—');
    const fmtWhen = (t) => (t ? new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }) : '—');
    const fmtTime = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    const ago = (t) => (t ? C.formatAgo(t * 1000) : 'never');

    // ------------------------------------------------------------ state
    let ov = null;            // GET /api/notify/overview
    let series = [];          // GET /api/timeseries/list
    let meta = {};            // series id -> {name, units, category}
    let tab = 'rules';
    let view = null;          // null (the tab) | {kind: 'rule'|'channel', ...}
    let filter = null;        // {seriesIds, label}: rules tab scoped to a chart
    let summary = null;       // GET /api/notify/rules (the Charts page draws from it)
    const listeners = [];

    function seriesName(id) {
        return (meta[id] && meta[id].name) || id;
    }

    function unitsOf(ids) {
        const m = meta[(ids || [])[0]];
        return (m && m.units) || '';
    }

    function hostSlug() {
        const t = $('hostname-title');
        return ((t && t.textContent) || 'server').trim().toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '') || 'server';
    }

    function randomTopicSuffix() {
        const abc = 'abcdefghijkmnpqrstuvwxyz23456789';
        const bytes = new Uint8Array(8);
        (window.crypto || {}).getRandomValues ? crypto.getRandomValues(bytes) : bytes.forEach((_, i) => { bytes[i] = Math.random() * 256; });
        return Array.from(bytes, b => abc[b % abc.length]).join('');
    }

    async function api(method, url, body, timeoutMs = 20000) {
        const opts = { method, headers: { 'Content-Type': 'application/json' } };
        if (body !== undefined) opts.body = JSON.stringify(body);
        return C.fetchJSON(url, opts, timeoutMs);
    }

    // ------------------------------------------------------------ summary (Charts page)
    async function refreshSummary() {
        try {
            summary = await C.fetchJSON('/api/notify/rules', { cache: 'no-store' }, 10000);
        } catch (e) {
            return summary;   // optional: no lines, no badge
        }
        paintBadge();
        listeners.forEach(fn => { try { fn(summary); } catch (e) { console.error(e); } });
        return summary;
    }

    function onChange(fn) {
        listeners.push(fn);
        if (summary) fn(summary);
    }

    function isFiring(r) {
        return r.state === 'firing' || r.state === 'clearing';
    }

    function paintBadge() {
        const chip = $('alerts-firing');
        const btn = $('alerts-btn');
        if (!chip || !summary) return;
        const firing = summary.rules.filter(isFiring).length;
        chip.hidden = !firing;
        chip.textContent = firing ? String(firing) : '';
        if (btn) {
            btn.classList.toggle('is-firing', firing > 0);
            btn.title = firing ? `${firing} alert${firing === 1 ? '' : 's'} firing` : 'Threshold, service and reboot alerts, and where notifications go';
        }
    }

    async function changed() {
        await Promise.all([load(), refreshSummary()]);
    }

    // ------------------------------------------------------------ load / frame
    async function load() {
        const body = $('alerts-body');
        if (!ov) {
            C.clear(body).appendChild(h('div.alerts-loading', h('div.skeleton', { style: { height: '74px' } }),
                h('div.skeleton', { style: { height: '74px' } }), h('div.skeleton', { style: { height: '74px' } })));
        }
        $('alerts-refresh').classList.add('spinning');
        try {
            const [o, list] = await Promise.all([
                C.fetchJSON('/api/notify/overview', { cache: 'no-store' }, 20000),
                series.length ? Promise.resolve(series) : C.fetchJSON('/api/timeseries/list', {}, 15000).catch(() => []),
            ]);
            ov = o;
            series = list || [];
            meta = {};
            series.forEach(s => { meta[s.id] = s; });
            renderFrame();
            if (!view) render();
        } catch (e) {
            C.clear(body).appendChild(h('div.empty', icon('alert-triangle'), h('div.empty-title', { text: 'Couldn’t load alerts' }), h('div', { text: e.message })));
        } finally {
            $('alerts-refresh').classList.remove('spinning');
        }
    }

    function renderFrame() {
        if (!ov) return;
        const firing = ov.rules.filter(isFiring).length;
        const enabled = ov.channels.filter(c => c.enabled && !c.error);
        const parts = [`${ov.rules.length} alert${ov.rules.length === 1 ? '' : 's'}`];
        if (firing) parts.push(`${firing} firing`);
        parts.push(enabled.length ? `sending to ${enabled.map(c => c.name).join(', ')}` : 'no channel yet');
        $('alerts-subtitle').textContent = parts.join(' · ');

        const banner = $('alerts-banner');
        C.clear(banner);
        const notes = [];
        if (!ov.sending_enabled) {
            notes.push(h('div.callout.warn', icon('bell-off'), h('span', { text: 'Sending is turned off on this server (COCKPIT_NOTIFICATIONS=0). Alerts are evaluated and recorded, nothing is sent.' })));
        }
        if (ov.muted_until) {
            notes.push(h('div.callout.info', icon('bell-off'),
                h('span', { text: `Notifications are paused until ${fmtWhen(ov.muted_until)}. Alerts keep being evaluated.` }),
                h('button.btn.btn-sm', { type: 'button', onclick: () => mute(0) }, 'Resume')));
        }
        (ov.errors || []).forEach(err => notes.push(h('div.callout.bad', icon('alert-circle'), h('span', { text: err }))));
        banner.append(...notes);
        banner.hidden = !notes.length;
    }

    function selectTab(name) {
        tab = name;
        view = null;
        document.querySelectorAll('#alerts-tabs [role="tab"]').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === name ? 'true' : 'false'));
        render();
    }

    function setFooter(...children) {
        const footer = $('alerts-footer');
        C.clear(footer);
        const kids = children.filter(Boolean);
        footer.append(...kids);
        footer.hidden = !kids.length;
    }

    function render() {
        if (!ov) return;
        setFooter();
        const body = $('alerts-body');
        C.clear(body);
        body.scrollTop = 0;
        ({ rules: renderRules, channels: renderChannels, system: renderSystem, history: renderHistory })[tab](body);
    }

    // ------------------------------------------------------------ rules: list
    function stateChip(state) {
        const [label, tone] = STATE[state] || [state, ''];
        return h('span', { class: `chip alert-state ${tone}`, dataset: { state } }, label);
    }

    function conditionText(r, units) {
        const c = r.condition || {};
        if (c.op === 'stale') return `No data for ${humanDur(parseDur(c.after))}`;
        return `${c.op === 'below' ? '<' : '>'} ${withUnits(String(c.value), units)}`;
    }

    function reduceText(r) {
        const s = r.smooth || {};
        if (!s.reduce || s.reduce === 'latest' || (r.condition || {}).op === 'stale') return '';
        const label = { avg: 'average', median: 'median', min: 'low', max: 'high' }[s.reduce];
        return `${humanDur(parseDur(s.window))} ${label}`;
    }

    function ruleSummary(r) {
        const units = unitsOf(r.series);
        const bits = [conditionText(r, units)];
        const red = reduceText(r);
        if (red) bits.push(red);
        if (parseDur(r.hold)) bits.push(`holds ${humanDur(parseDur(r.hold))}`);
        bits.push(parseDur(r.repeat) ? `reminds every ${humanDur(parseDur(r.repeat))}` : 'notifies once');
        if (r.notify_resolved) bits.push('+ when resolved');
        if (r.priority && r.priority !== 'default') bits.push(`${r.priority} priority`);
        return bits.join(' · ');
    }

    function renderRules(body) {
        const enabledChannels = ov.channels.filter(c => c.enabled && !c.error);
        if (!enabledChannels.length) {
            body.appendChild(h('div.callout.warn', icon('bell-off'),
                h('span', { text: 'No channel yet: alerts are evaluated and recorded, but can’t reach your phone.' }),
                h('button.btn.btn-sm', { type: 'button', onclick: () => selectTab('channels') }, 'Add a channel')));
        }
        let rules = ov.rules;
        const head = h('div.alerts-toolbar');
        if (filter) {
            const want = new Set(filter.seriesIds);
            rules = rules.filter(r => (r.series || []).some(s => want.has(s)));
            head.append(h('span.chip.accent', icon('chart'), h('span', { text: filter.label })),
                h('button.btn.btn-ghost.btn-sm', { type: 'button', onclick: () => { filter = null; render(); } }, 'Show all alerts'));
        } else {
            head.append(h('p.alerts-intro', { text: 'Rules run on the server, whether or not this page is open. A chart’s bell sets one up for its series.' }));
        }
        head.append(h('span.spacer'), h('button.btn.btn-primary.btn-sm.new-alert-btn', {
            type: 'button', onclick: () => openEditor(null, filter ? { seriesIds: filter.seriesIds } : {}),
        }, icon('plus'), 'New alert'));
        body.appendChild(head);

        if (!rules.length) {
            body.appendChild(h('div.empty', icon('bell'), h('div.empty-title', { text: filter ? 'No alerts on this chart yet' : 'No alerts yet' }),
                h('div', { text: 'Get a notification when a value crosses a threshold, or when a sensor goes quiet.' })));
            return;
        }
        const list = h('div.alert-list');
        rules.forEach(r => list.appendChild(ruleCard(r)));
        body.appendChild(list);
    }

    function ruleCard(r) {
        const units = unitsOf(r.series);
        const status = r.status || {};
        const sw = h('button.switch.switch-sm', {
            type: 'button', role: 'switch', 'aria-checked': r.enabled === false ? 'false' : 'true',
            'aria-label': `Enable ${r.name || r.id}`, title: r.enabled === false ? 'Turn on' : 'Turn off', disabled: !!r.error,
        });
        sw.addEventListener('click', async () => {
            sw.classList.add('pending');
            try {
                await api('PUT', `/api/notify/rules/${encodeURIComponent(r.id)}`, Object.assign({}, r, { enabled: r.enabled === false }));
                await changed();
            } catch (e) {
                sw.classList.remove('pending');
                C.toast(e.message, 'error', 8000);
            }
        });
        const seriesRows = (r.series || []).map(sid => {
            const st = status[sid] || {};
            const multi = (r.series || []).length > 1;
            return h('div.alert-series',
                h('span.alert-series-name', { text: seriesName(sid), title: sid }),
                h('span.alert-series-val.tnum', { text: st.state === 'missing' ? 'not found' : (r.condition || {}).op === 'stale'
                    ? (st.value != null ? `last ${humanDur(st.value)} ago` : '—') : fmtValue(st.value, units) }),
                multi && st.state ? stateChip(st.state) : null);
        });
        return h('div.alert-rule', { dataset: { state: r.state, rule: r.id } },
            h('span', { class: `alert-dot ${r.state}` }),
            h('div.alert-rule-main',
                h('div.alert-rule-title', h('span.alert-rule-name', { text: r.name || r.id }), stateChip(r.state),
                    r.status && Object.values(r.status).some(s => s.state === 'firing' && s.fired_at)
                        ? h('span.subtle.tnum', { text: `since ${fmtWhen(Math.min(...Object.values(r.status).filter(s => s.fired_at).map(s => s.fired_at)))}` }) : null),
                r.error ? h('div.callout.bad', icon('alert-circle'), h('span', { text: `${r.error}. Fix it in config/notifications.json or delete it.` }))
                    : h('div.alert-rule-sub', { text: ruleSummary(r) }),
                h('div.alert-series-list', seriesRows)),
            h('div.alert-rule-actions', sw,
                h('button.btn.btn-ghost.btn-icon.btn-sm.edit-alert-btn', { type: 'button', title: 'Edit', 'aria-label': `Edit ${r.name || r.id}`, disabled: !!r.error, onclick: () => openEditor(r) }, icon('pencil')),
                h('button.btn.btn-ghost.btn-icon.btn-sm.delete-alert-btn', { type: 'button', title: 'Delete', 'aria-label': `Delete ${r.name || r.id}`, onclick: () => deleteRule(r) }, icon('trash'))));
    }

    async function deleteRule(r) {
        const ok = await C.confirm({ title: `Delete “${r.name || r.id}”?`, body: 'The rule stops being evaluated. Its history stays in the History tab.', confirmLabel: 'Delete', icon: 'trash' });
        if (!ok) return;
        try {
            await api('DELETE', `/api/notify/rules/${encodeURIComponent(r.id)}`);
            C.toast('Alert deleted', 'success');
            await changed();
        } catch (e) {
            C.toast(e.message, 'error', 8000);
        }
    }

    // ------------------------------------------------------------ rules: editor
    function formFromRule(r, opts) {
        if (r) {
            const c = r.condition || {};
            const s = r.smooth || {};
            return {
                id: r.id, name: r.name || '', nameTouched: true, enabled: r.enabled !== false, series: (r.series || []).slice(),
                op: c.op || 'above', value: c.op === 'stale' ? '' : String(c.value ?? ''), after: c.op === 'stale' ? c.after : '30m',
                reduce: s.reduce || 'latest', window: s.window || '5m', hold: r.hold || '0', repeat: r.repeat || '0',
                notify_resolved: r.notify_resolved !== false, hysteresis: r.hysteresis ? String(r.hysteresis) : '',
                clear_hold: r.clear_hold || '0', priority: r.priority || 'default', channels: (r.channels || []).slice(),
                chartLabel: null,
            };
        }
        // A new rule from a chart: its series that share the first one's units
        let ids = (opts.seriesIds || []).filter(id => meta[id]);
        if (ids.length) {
            const u = unitsOf(ids);
            ids = ids.filter(id => (meta[id].units || '') === u);
        }
        const latest = opts.latest && ids.length ? opts.latest[ids[0]] : null;
        return {
            id: null, name: '', nameTouched: false, enabled: true, series: ids, op: 'above',
            value: typeof latest === 'number' ? fmtNum(latest) : '', after: '30m', reduce: 'latest', window: '5m',
            hold: '5m', repeat: '0', notify_resolved: true, hysteresis: '', clear_hold: '0', priority: 'default', channels: [],
            chartLabel: ids.length > 1 ? opts.chartName || null : null,
        };
    }

    function ruleFromForm(f) {
        const rule = {
            name: f.name.trim() || autoName(f), enabled: f.enabled, series: f.series.slice(),
            hold: f.hold, repeat: f.repeat, notify_resolved: f.notify_resolved, clear_hold: f.clear_hold,
            priority: f.priority, channels: f.channels.slice(),
        };
        if (f.op === 'stale') {
            rule.condition = { op: 'stale', after: f.after };
        } else {
            const v = parseFloat(f.value);
            rule.condition = { op: f.op, value: Number.isFinite(v) ? v : f.value === '' ? undefined : f.value };
            rule.smooth = f.reduce === 'latest' ? { reduce: 'latest' } : { reduce: f.reduce, window: f.window };
            const hy = parseFloat(f.hysteresis);
            rule.hysteresis = Number.isFinite(hy) && hy > 0 ? hy : 0;
        }
        if (f.id) rule.id = f.id;
        return rule;
    }

    function targetLabel(f) {
        if (!f.series.length) return 'a series';
        if (f.series.length === 1) return seriesName(f.series[0]);
        return f.chartLabel || `${seriesName(f.series[0])} +${f.series.length - 1}`;
    }

    function autoName(f) {
        const units = unitsOf(f.series);
        if (f.op === 'stale') return `${targetLabel(f)} silent`;
        const v = parseFloat(f.value);
        return `${targetLabel(f)} ${f.op} ${Number.isFinite(v) ? withUnits(fmtNum(v), units) : '…'}`;
    }

    /** The rule in one plain-language paragraph. */
    function sentence(f) {
        const units = unitsOf(f.series);
        const who = f.series.length > 1 ? `any of ${f.series.length} series (${f.series.map(seriesName).join(', ')})` : targetLabel(f);
        const hold = parseDur(f.hold);
        const repeat = parseDur(f.repeat);
        const clear = parseDur(f.clear_hold);
        const out = [];
        if (f.op === 'stale') {
            out.push(`Notify when ${who} sends no data for ${wordsDur(parseDur(f.after))}${hold ? `, and that lasts another ${wordsDur(hold)}` : ''}.`);
        } else {
            const v = parseFloat(f.value);
            const thr = Number.isFinite(v) ? withUnits(fmtNum(v), units) : '…';
            const what = f.reduce === 'latest' ? who
                : `the ${adjDur(parseDur(f.window))} ${{ avg: 'average', median: 'median', min: 'lowest value', max: 'highest value' }[f.reduce]} of ${who}`;
            out.push(`Notify when ${what} ${hold ? 'stays' : 'goes'} ${f.op} ${thr}${hold ? ` for ${wordsDur(hold)}` : ''}.`);
        }
        out.push(repeat ? `Remind ${everyDur(repeat)} while it lasts.` : 'One notification per episode, no reminders.');
        if (f.notify_resolved) {
            let back = 'Notify again when it recovers';
            if (f.op !== 'stale') {
                const v = parseFloat(f.value);
                const hy = parseFloat(f.hysteresis) || 0;
                if (Number.isFinite(v) && hy > 0) back += ` (${f.op === 'above' ? 'back below' : 'back above'} ${withUnits(fmtNum(f.op === 'above' ? v - hy : v + hy), units)})`;
            } else {
                back = 'Notify again when data comes back';
            }
            out.push(`${back}${clear ? ` and stays that way for ${wordsDur(clear)}` : ''}.`);
        } else {
            out.push('No notification when it recovers.');
        }
        return out.join(' ');
    }

    function durSelect(presets, value, onChange, label) {
        const sel = h('select.select.select-sm', { 'aria-label': label });
        const secs = parseDur(value);
        const known = presets.some(([v]) => parseDur(v) === secs);
        if (!known) sel.appendChild(h('option', { value: fmtDur(secs), text: humanDur(secs) }));
        presets.forEach(([v, text]) => sel.appendChild(h('option', { value: v, text })));
        sel.value = known ? presets.find(([v]) => parseDur(v) === secs)[0] : fmtDur(secs);
        sel.addEventListener('change', () => onChange(sel.value));
        return sel;
    }

    function segmented(options, value, onChange, label) {
        const seg = h('div.segmented', { role: 'group', 'aria-label': label });
        options.forEach(([v, text]) => {
            const b = h('button', { type: 'button', 'aria-pressed': v === value ? 'true' : 'false', dataset: { value: v } }, text);
            b.addEventListener('click', () => {
                seg.querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b ? 'true' : 'false'));
                onChange(v);
            });
            seg.appendChild(b);
        });
        return seg;
    }

    function field(label, control, hint, cls) {
        return h('div', { class: `field ${cls || ''}` }, h('span.field-label', { text: label }), control, hint ? h('div.hint', { text: hint }) : null);
    }

    function openEditor(rule, opts = {}) {
        if (tab !== 'rules') {
            tab = 'rules';
            document.querySelectorAll('#alerts-tabs [role="tab"]').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === 'rules' ? 'true' : 'false'));
        }
        const f = formFromRule(rule, opts);
        view = { kind: 'rule', form: f };
        const body = $('alerts-body');
        C.clear(body);
        body.scrollTop = 0;

        const preview = h('div.alert-preview');
        const sentenceEl = h('p.alert-sentence');
        let seq = 0;
        let timer = null;
        const refresh = () => {
            if (!f.nameTouched) nameInput.placeholder = autoName(f);
            sentenceEl.textContent = sentence(f);
            clearTimeout(timer);
            timer = setTimeout(() => runPreview(++seq), 400);
        };
        const runPreview = async (mine) => {
            // Left the editor while the debounce ran: a backtest nobody will see is a waste of the Pi
            if (!view || view.form !== f) return;
            if (!f.series.length) {
                C.clear(preview).appendChild(h('div.callout', icon('info'), h('span', { text: 'Pick at least one series to watch.' })));
                return;
            }
            if (f.op !== 'stale' && !Number.isFinite(parseFloat(f.value))) {
                C.clear(preview).appendChild(h('div.callout', icon('info'), h('span', { text: 'Enter a threshold to see how this rule would have behaved.' })));
                return;
            }
            preview.classList.add('is-loading');
            try {
                const res = await api('POST', '/api/notify/rules/preview', { rule: Object.assign(ruleFromForm(f), { id: f.id || 'preview' }), days: BACKTEST_DAYS }, 60000);
                if (mine !== seq) return;
                renderPreview(preview, res, f);
            } catch (e) {
                if (mine !== seq) return;
                C.clear(preview).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
            } finally {
                if (mine === seq) preview.classList.remove('is-loading');
            }
        };

        // --- name
        const nameInput = h('input.input', { type: 'text', maxlength: '80', placeholder: autoName(f), 'aria-label': 'Alert name' });
        nameInput.value = f.nameTouched ? f.name : '';
        nameInput.addEventListener('input', () => { f.name = nameInput.value; f.nameTouched = !!nameInput.value.trim(); });

        // --- series
        const seriesBox = h('div.alert-series-pick');
        const drawSeries = () => {
            C.clear(seriesBox);
            f.series.forEach(id => seriesBox.appendChild(h('span.series-pill',
                h('span.series-pill-name', { text: seriesName(id), title: id }),
                meta[id] && meta[id].units ? h('span.series-pill-unit', { text: meta[id].units }) : null,
                h('button.series-pill-remove', { type: 'button', 'aria-label': `Remove ${seriesName(id)}`, onclick: () => { f.series = f.series.filter(x => x !== id); drawSeries(); updateUnits(); refresh(); } }, icon('x')))));
            const add = h('select.select.select-sm.alert-series-add', { 'aria-label': 'Add a series' }, h('option', { value: '', text: f.series.length ? 'Add another series…' : 'Choose a series…' }));
            const byCat = {};
            series.filter(s => !f.series.includes(s.id)).forEach(s => { (byCat[s.category || 'Other'] = byCat[s.category || 'Other'] || []).push(s); });
            Object.keys(byCat).sort().forEach(cat => add.appendChild(h('optgroup', { label: cat },
                byCat[cat].sort((a, b) => a.name.localeCompare(b.name)).map(s => h('option', { value: s.id, text: `${s.name}${s.units ? ` (${s.units})` : ''}` })))));
            add.addEventListener('change', () => {
                if (add.value) { f.series.push(add.value); f.chartLabel = null; drawSeries(); updateUnits(); refresh(); }
            });
            seriesBox.appendChild(add);
        };

        // --- condition
        const valueInput = h('input.input.input-sm.alert-value', { type: 'number', step: 'any', inputmode: 'decimal', 'aria-label': 'Threshold' });
        valueInput.value = f.value;
        valueInput.addEventListener('input', () => { f.value = valueInput.value; refresh(); });
        const unitsLabel = h('span.subtle.alert-units');
        const staleSel = durSelect(STALE, f.after, (v) => { f.after = v; refresh(); }, 'No data for');
        const thresholdRow = h('div.field-inline.alert-threshold', valueInput, unitsLabel);
        const staleRow = h('div.field-inline', h('span.subtle', { text: 'for longer than' }), staleSel);
        const hyInput = h('input.input.input-sm.alert-hysteresis', { type: 'number', step: 'any', min: '0', inputmode: 'decimal', placeholder: '0', 'aria-label': 'Clear margin' });
        hyInput.value = f.hysteresis;
        hyInput.addEventListener('input', () => { f.hysteresis = hyInput.value; refresh(); });
        const hyUnits = h('span.subtle');
        const updateUnits = () => {
            const u = unitsOf(f.series);
            unitsLabel.textContent = u;
            hyUnits.textContent = u;
        };

        // --- smoothing
        const windowSel = durSelect(WINDOW, f.window, (v) => { f.window = v; refresh(); }, 'Smoothing window');
        const windowWrap = h('span.field-inline', h('span.subtle', { text: 'over' }), windowSel);
        const reduceSel = h('select.select.select-sm', { 'aria-label': 'Compare' }, REDUCE.map(([v, text]) => h('option', { value: v, text })));
        reduceSel.value = f.reduce;
        reduceSel.addEventListener('change', () => { f.reduce = reduceSel.value; windowWrap.hidden = f.reduce === 'latest'; refresh(); });
        windowWrap.hidden = f.reduce === 'latest';

        const thresholdOnly = [];
        const opSeg = segmented([['above', 'Above'], ['below', 'Below'], ['stale', 'No data']], f.op, (v) => {
            f.op = v;
            thresholdRow.hidden = v === 'stale';
            staleRow.hidden = v !== 'stale';
            thresholdOnly.forEach(el => { el.hidden = v === 'stale'; });
            refresh();
        }, 'Condition');
        thresholdRow.hidden = f.op === 'stale';
        staleRow.hidden = f.op !== 'stale';

        const smoothField = field('Compare', h('div.field-inline.alert-smooth', reduceSel, windowWrap),
            'An average or median over a window rides out a single bad reading; latest reacts at once.');
        const hyField = field('Clear margin', h('div.field-inline', hyInput, hyUnits),
            'Only counts as recovered once it’s back past the threshold by this much, so a value hovering at the line doesn’t flap.');
        thresholdOnly.push(smoothField, hyField);
        thresholdOnly.forEach(el => { el.hidden = f.op === 'stale'; });

        // --- timing
        const holdSel = durSelect(HOLD, f.hold, (v) => { f.hold = v; refresh(); }, 'Must hold for');
        const repeatSel = durSelect(REPEAT, f.repeat, (v) => { f.repeat = v; refresh(); }, 'Remind');
        const clearSel = durSelect(CLEAR, f.clear_hold, (v) => { f.clear_hold = v; refresh(); }, 'Must stay clear for');
        const resolvedSw = h('button.switch', { type: 'button', role: 'switch', 'aria-checked': f.notify_resolved ? 'true' : 'false', 'aria-label': 'Notify when resolved' });
        resolvedSw.addEventListener('click', () => {
            f.notify_resolved = !f.notify_resolved;
            resolvedSw.setAttribute('aria-checked', f.notify_resolved ? 'true' : 'false');
            refresh();
        });

        // --- delivery
        const prioHint = h('div.hint.priority-hint', { text: PRIORITY_HINT[f.priority] || '' });
        const prioSeg = segmented(PRIORITY, f.priority, (v) => { f.priority = v; prioHint.textContent = PRIORITY_HINT[v]; }, 'Priority');
        const enabledChannels = ov.channels.filter(c => !c.error);
        let channelsCtl;
        if (enabledChannels.length > 1) {
            channelsCtl = h('div.alert-channel-pick', enabledChannels.map(c => {
                const cb = h('input', { type: 'checkbox', value: c.id });
                cb.checked = f.channels.includes(c.id);
                cb.addEventListener('change', () => {
                    f.channels = enabledChannels.filter(x => x.id === c.id ? cb.checked : f.channels.includes(x.id)).map(x => x.id);
                });
                return h('label.alert-channel-opt', cb, h('span', { text: c.name }), h('span.subtle', { text: c.summary || '' }));
            }), h('div.hint', { text: 'None ticked: every channel.' }));
        } else {
            channelsCtl = h('div.subtle', { text: enabledChannels.length ? `Sent to ${enabledChannels[0].name} (${enabledChannels[0].summary}).` : 'No channel yet: add one in the Channels tab.' });
        }

        body.append(
            h('button.btn.btn-ghost.btn-sm.alert-back', { type: 'button', onclick: () => { view = null; render(); } }, icon('chevron-right', 'flip'), 'All alerts'),
            h('div.alert-editor',
                h('div.alert-editor-form',
                    h('section.ret-section',
                        h('div.ret-head', icon('activity'), h('div.ret-title', { text: 'Watch' })),
                        field('Series', seriesBox),
                        field('When it goes', h('div.alert-condition', opSeg, thresholdRow, staleRow)),
                        smoothField),
                    h('section.ret-section',
                        h('div.ret-head', icon('clock'), h('div.ret-title', { text: 'Timing' })),
                        field('Must hold for', holdSel, 'How long the condition must last before you’re notified. Rides out brief spikes.'),
                        field('While it lasts', repeatSel),
                        h('div.field-row',
                            h('div.field-text', h('span.field-label', { text: 'Notify when resolved' }), h('span.hint', { text: 'A follow-up once it’s back to normal.' })),
                            resolvedSw),
                        field('Must stay clear for', clearSel, 'Before it counts as resolved. A relapse in this time continues the same alert, quietly.'),
                        hyField),
                    h('section.ret-section',
                        h('div.ret-head', icon('bell'), h('div.ret-title', { text: 'Notification' })),
                        field('Name', nameInput, 'The notification’s title. Leave blank to use the suggestion.'),
                        field('Priority', h('div', prioSeg), null),
                        prioHint,
                        field('Send to', channelsCtl))),
                h('aside.alert-editor-side',
                    h('div.alert-side-card', h('div.alert-side-title', icon('info'), 'In plain words'), sentenceEl),
                    h('div.alert-side-card', h('div.alert-side-title', icon('history'), `If it had been on for the last ${BACKTEST_DAYS} days`), preview))));

        const save = h('button.btn.btn-primary.save-alert-btn', { type: 'button' }, icon('check'), f.id ? 'Save' : 'Create alert');
        save.addEventListener('click', async () => {
            save.disabled = true;
            try {
                const rule = ruleFromForm(f);
                const res = f.id ? await api('PUT', `/api/notify/rules/${encodeURIComponent(f.id)}`, rule)
                    : await api('POST', '/api/notify/rules', rule);
                C.toast(f.id ? 'Alert saved' : `Alert created: ${res.rule.name}`, 'success');
                view = null;
                await changed();
            } catch (e) {
                save.disabled = false;
                C.toast(e.message, 'error', 8000);
            }
        });
        setFooter(
            f.id ? h('button.btn.btn-ghost.btn-danger', { type: 'button', onclick: () => deleteRule(rule) }, icon('trash'), 'Delete') : null,
            h('span.spacer'),
            h('button.btn', { type: 'button', onclick: () => { view = null; render(); } }, 'Cancel'),
            save);
        drawSeries();
        updateUnits();
        refresh();
        if (!f.series.length) setTimeout(() => { const a = seriesBox.querySelector('select'); if (a) a.focus(); }, 40);
        else if (f.op !== 'stale' && !f.value) setTimeout(() => valueInput.focus(), 40);
    }

    function renderPreview(el, res, f) {
        C.clear(el);
        if (!res.valid) {
            el.appendChild(h('div.callout.warn', icon('alert-triangle'), h('span', { text: res.error })));
            return;
        }
        const units = unitsOf(f.series);
        const now = h('div.preview-now');
        Object.keys(res.current || {}).forEach(sid => {
            const c = res.current[sid];
            let chip;
            if (c.missing) chip = h('span.chip.bad', 'not found');
            else if (c.value == null) chip = h('span.chip', 'no recent data');
            else chip = h('span', { class: `chip ${c.breached ? 'bad' : 'ok'}` }, c.breached ? 'past the threshold' : 'OK');
            const val = c.missing || c.value == null ? '' : f.op === 'stale' ? `last reading ${humanDur(c.value)} ago` : fmtValue(c.value, units);
            now.appendChild(h('div.preview-now-row', h('span.preview-now-label', { text: `Now · ${seriesName(sid)}` }), h('span.tnum', { text: val }), chip));
        });
        el.appendChild(now);
        if (res.backtest_error) {
            el.appendChild(h('div.callout.warn', icon('alert-triangle'), h('span', { text: res.backtest_error })));
            return;
        }
        const bt = res.backtest;
        const n = bt.counts.firing + bt.counts.reminder + (f.notify_resolved ? bt.counts.resolved : 0);
        const parts = [];
        if (bt.counts.firing) parts.push(`${bt.counts.firing} alert${bt.counts.firing === 1 ? '' : 's'}`);
        if (bt.counts.reminder) parts.push(`${bt.counts.reminder} reminder${bt.counts.reminder === 1 ? '' : 's'}`);
        if (f.notify_resolved && bt.counts.resolved) parts.push(`${bt.counts.resolved} resolved`);
        el.appendChild(h('div', { class: `preview-verdict ${n ? (n > 20 ? 'is-noisy' : 'is-some') : 'is-quiet'}` },
            h('b.tnum', { text: n ? `${n} notification${n === 1 ? '' : 's'}` : 'No notifications' }),
            h('span', { text: n ? ` (${parts.join(', ')}), firing for ${humanDur(bt.firing_seconds)} in total.` : '. It would have stayed quiet.' }),
            n > 20 ? h('div.hint', { text: 'That’s a lot: a longer hold, a smoothing window or a clear margin would calm it down.' }) : null));
        const span = bt.end - bt.start;
        const rows = h('div.bt-rows');
        Object.keys(bt.series || {}).forEach(sid => {
            const s = bt.series[sid];
            const track = h('div.bt-track', { title: `${seriesName(sid)}: ${s.samples.toLocaleString()} samples` });
            s.intervals.forEach(([a, b]) => {
                const left = Math.max(0, (a - bt.start) / span) * 100;
                const right = Math.min(1, ((b == null ? bt.end : b) - bt.start) / span) * 100;
                track.appendChild(h('span.bt-seg', {
                    style: { left: `${left}%`, width: `${Math.max(0.6, right - left)}%` },
                    title: `${fmtWhen(a)} → ${b == null ? 'still firing' : fmtWhen(b)} (${humanDur((b == null ? bt.end : b) - a)})`,
                }));
            });
            rows.appendChild(h('div.bt-row', Object.keys(bt.series).length > 1 ? h('span.bt-label', { text: seriesName(sid) }) : null, track));
        });
        rows.appendChild(h('div.bt-axis.subtle', h('span', { text: `${BACKTEST_DAYS} days ago` }), h('span', { text: 'now' })));
        el.appendChild(rows);
        if (bt.events.length) {
            const recent = bt.events.slice(-6).reverse();
            el.appendChild(h('ul.preview-events', recent.map(ev => h('li',
                h('span', { class: `chip ${ev.kind === 'resolved' ? 'ok' : ev.kind === 'firing' ? 'bad' : 'warn'}` }, ev.kind),
                h('span.tnum', { text: fmtWhen(ev.at) }),
                h('span.subtle.tnum', { text: f.op === 'stale' ? '' : fmtValue(ev.value, units) })))));
        }
    }

    // ------------------------------------------------------------ channels
    function typeSchema(type) {
        return (ov.channel_types || []).find(t => t.type === type);
    }

    function renderChannels(body) {
        body.appendChild(h('div.alerts-toolbar',
            h('p.alerts-intro', { text: 'Where notifications go. Every alert goes to every channel unless it names its own.' }),
            h('span.spacer'),
            h('button.btn.btn-primary.btn-sm.add-channel-btn', { type: 'button', onclick: () => openChannelEditor(null) }, icon('plus'), 'Add channel')));
        if (!ov.channels.length) {
            body.appendChild(h('div.empty', icon('bell'), h('div.empty-title', { text: 'No channels yet' }),
                h('div', { text: 'Add ntfy or Telegram to get alerts as push notifications on your iPhone or Android phone.' })));
            return;
        }
        const list = h('div.alert-list');
        ov.channels.forEach(c => list.appendChild(channelCard(c)));
        body.appendChild(list);
    }

    function channelCard(c) {
        const result = h('div.channel-test-result');
        const sw = h('button.switch.switch-sm', { type: 'button', role: 'switch', 'aria-checked': c.enabled ? 'true' : 'false', 'aria-label': `Enable ${c.name}`, disabled: !!c.error });
        sw.addEventListener('click', async () => {
            sw.classList.add('pending');
            try {
                await api('PUT', `/api/notify/channels/${encodeURIComponent(c.id)}`, Object.assign({}, c, { enabled: !c.enabled }));
                await changed();
            } catch (e) {
                sw.classList.remove('pending');
                C.toast(e.message, 'error', 8000);
            }
        });
        const testBtn = h('button.btn.btn-sm.test-channel-btn', { type: 'button', disabled: !!c.error }, icon('bell'), 'Send test');
        testBtn.addEventListener('click', () => sendTest({ id: c.id }, testBtn, result));
        const schema = typeSchema(c.type);
        return h('div.alert-rule.channel-card', { dataset: { channel: c.id } },
            h('span', { class: `alert-dot ${c.error ? 'error' : c.enabled ? 'ok' : 'disabled'}` }),
            h('div.alert-rule-main',
                h('div.alert-rule-title', h('span.alert-rule-name', { text: c.name }), h('span.chip', { text: schema ? schema.label : c.type }),
                    c.enabled ? null : h('span.chip', 'Off')),
                c.error ? h('div.callout.bad', icon('alert-circle'), h('span', { text: c.error })) : h('div.alert-rule-sub.mono', { text: c.summary || '' }),
                result),
            h('div.alert-rule-actions', sw, testBtn,
                h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', title: 'Edit', 'aria-label': `Edit ${c.name}`, disabled: !!c.error, onclick: () => openChannelEditor(c) }, icon('pencil')),
                h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', title: 'Delete', 'aria-label': `Delete ${c.name}`, onclick: () => deleteChannel(c) }, icon('trash'))));
    }

    async function sendTest(payload, btn, result) {
        btn.disabled = true;
        C.clear(result).appendChild(h('span.chip', icon('refresh', 'spin'), 'Sending…'));
        try {
            const res = await api('POST', '/api/notify/channels/test', payload, 30000);
            C.clear(result).appendChild(res.ok
                ? h('span.chip.ok', icon('check'), 'Delivered: check your phone')
                : h('div.callout.bad', icon('alert-circle'), h('span', { text: res.error })));
        } catch (e) {
            C.clear(result).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
        } finally {
            btn.disabled = false;
        }
    }

    async function deleteChannel(c) {
        const ok = await C.confirm({ title: `Delete ${c.name}?`, body: 'Notifications stop going there. Alerts that named only this channel fall back to every channel.', confirmLabel: 'Delete', icon: 'trash' });
        if (!ok) return;
        try {
            await api('DELETE', `/api/notify/channels/${encodeURIComponent(c.id)}`);
            await changed();
        } catch (e) {
            C.toast(e.message, 'error', 8000);
        }
    }

    function openChannelEditor(existing) {
        const types = ov.channel_types || [];
        if (!types.length) return;
        tab = 'channels';
        view = { kind: 'channel' };
        const body = $('alerts-body');
        C.clear(body);
        body.scrollTop = 0;
        let type = existing ? existing.type : types[0].type;
        const values = { name: existing ? existing.name : '' };
        const inputs = {};
        const formEl = h('div.channel-form');
        const helpEl = h('div.channel-help');
        const result = h('div.channel-test-result');

        const draft = () => {
            const d = { type, name: values.name.trim() || typeSchema(type).label, enabled: existing ? existing.enabled : true };
            typeSchema(type).fields.forEach(fd => { d[fd.name] = (values[fd.name] || '').trim(); });
            if (existing) d.id = existing.id;
            return d;
        };

        const drawHelp = () => {
            const schema = typeSchema(type);
            C.clear(helpEl);
            if (!schema.setup_help || !schema.setup_help.length) return;
            const steps = h('ol.channel-steps', schema.setup_help.map(s => h('li', { text: s })));
            helpEl.append(h('div.ret-head', icon('info'), h('div.ret-title', { text: `Setting up ${schema.label}` })), steps);
            if (type === 'ntfy') {
                const server = (values.server || 'https://ntfy.sh').replace(/\/+$/, '');
                const topic = (values.topic || '').trim();
                if (topic) {
                    helpEl.appendChild(h('div.channel-subscribe',
                        h('span.subtle', 'Subscribe to'), h('code', { text: topic }),
                        server !== 'https://ntfy.sh' ? h('span.subtle', { text: `on ${server}` }) : null,
                        h('a.btn.btn-sm.btn-ghost', { href: `${server}/${encodeURIComponent(topic)}`, target: '_blank', rel: 'noopener' }, icon('external'), 'Open in ntfy web')));
                }
            }
        };

        // A field with an `action` (Telegram's "Find my chat"): the button asks the
        // server, which asks the service, and the answers fill the field when picked
        const lookupControl = (fd, input) => {
            const btn = h('button.btn.btn-sm.lookup-btn', { type: 'button' }, icon('search'), fd.action);
            const out = h('div.lookup-results', { 'aria-live': 'polite' });
            const pick = (opt) => {
                values[fd.name] = input.value = opt.value;
                if (!values.name.trim()) {
                    values.name = opt.label;
                    const nameInput = formEl.querySelector('input[aria-label="Name"]');
                    if (nameInput) nameInput.value = opt.label;
                }
                out.querySelectorAll('.lookup-option').forEach(b => b.setAttribute('aria-pressed', b.dataset.value === opt.value ? 'true' : 'false'));
            };
            btn.addEventListener('click', async () => {
                btn.disabled = true;
                C.clear(out).appendChild(h('span.chip', icon('refresh', 'spin'), 'Looking…'));
                try {
                    const res = await api('POST', '/api/notify/channels/lookup', { channel: draft(), field: fd.name }, 30000);
                    const options = res.options || [];
                    C.clear(out).appendChild(h('div.subtle', { text: res.message || '' }));
                    if (options.length) {
                        out.appendChild(h('div.lookup-options', options.map(opt => h('button.lookup-option', {
                            type: 'button', 'aria-pressed': opt.value === input.value.trim() ? 'true' : 'false', dataset: { value: opt.value },
                            onclick: () => pick(opt),
                        }, h('span.lookup-option-label', { text: opt.label }), h('span.lookup-option-detail', { text: opt.detail || '' })))));
                        if (options.length === 1 && !input.value.trim()) pick(options[0]);
                    }
                    if (res.open_url && !options.length) {
                        out.appendChild(h('a.btn.btn-sm.btn-ghost.lookup-open', { href: res.open_url, target: '_blank', rel: 'noopener' },
                            icon('external'), res.open_label || 'Open'));
                    }
                } catch (e) {
                    C.clear(out).appendChild(h('div.callout.bad', icon('alert-circle'), h('span', { text: e.message })));
                } finally {
                    btn.disabled = false;
                }
            });
            return h('div.lookup-field', h('div.lookup-row', input, btn), out);
        };

        const drawForm = () => {
            const schema = typeSchema(type);
            C.clear(formEl);
            if (types.length > 1 && !existing) {
                const sel = h('select.select', { 'aria-label': 'Channel type' }, types.map(t => h('option', { value: t.type, text: t.label })));
                sel.value = type;
                sel.addEventListener('change', () => { type = sel.value; drawForm(); });
                formEl.appendChild(field('Type', sel, schema.description));
            } else {
                formEl.appendChild(h('p.alerts-intro', { text: schema.description }));
            }
            const name = h('input.input', { type: 'text', maxlength: '60', placeholder: 'e.g. My phone', 'aria-label': 'Name' });
            name.value = values.name;
            name.addEventListener('input', () => { values.name = name.value; });
            formEl.appendChild(field('Name', name));
            schema.fields.forEach(fd => {
                const secret = fd.kind === 'secret';
                const saved = existing && existing[`${fd.name}_set`];
                const input = h('input.input', {
                    type: secret ? 'password' : fd.kind === 'url' ? 'url' : 'text', autocomplete: secret ? 'new-password' : 'off',
                    spellcheck: 'false', maxlength: String(fd.max_length || 300), 'aria-label': fd.label,
                    placeholder: secret && saved ? 'Saved; leave blank to keep it' : (fd.placeholder || fd.default || ''),
                    dataset: { field: fd.name },
                });
                if (values[fd.name] === undefined) {
                    if (existing && !secret) values[fd.name] = existing[fd.name] || '';
                    else if (!existing && fd.default) values[fd.name] = fd.default;
                    else if (!existing && type === 'ntfy' && fd.name === 'topic') values[fd.name] = `cockpit-${hostSlug()}-${randomTopicSuffix()}`;
                    else values[fd.name] = '';
                }
                input.value = values[fd.name];
                input.addEventListener('input', () => { values[fd.name] = input.value; drawHelp(); });
                inputs[fd.name] = input;
                const control = fd.action ? lookupControl(fd, input) : input;
                formEl.appendChild(field(fd.label + (fd.required ? '' : ' (optional)'), control, fd.help));
            });
            drawHelp();
        };

        const testBtn = h('button.btn.test-draft-btn', { type: 'button' }, icon('bell'), 'Send test');
        testBtn.addEventListener('click', () => sendTest({ channel: draft() }, testBtn, result));
        body.append(
            h('button.btn.btn-ghost.btn-sm.alert-back', { type: 'button', onclick: () => { view = null; render(); } }, icon('chevron-right', 'flip'), 'All channels'),
            h('div.alert-editor',
                h('div.alert-editor-form', h('section.ret-section', formEl, h('div.field-inline', testBtn), result)),
                h('aside.alert-editor-side', h('div.alert-side-card', helpEl))));
        const save = h('button.btn.btn-primary.save-channel-btn', { type: 'button' }, icon('check'), existing ? 'Save' : 'Add channel');
        save.addEventListener('click', async () => {
            save.disabled = true;
            try {
                if (existing) await api('PUT', `/api/notify/channels/${encodeURIComponent(existing.id)}`, draft());
                else await api('POST', '/api/notify/channels', draft());
                // Links in notifications open the dashboard at the address this page was loaded from,
                // unless one was chosen already (over Tailscale, that's an address the phone can reach)
                if (!ov.settings.link_base) {
                    try { await api('PUT', '/api/notify/settings', { link_base: location.origin }); } catch (e) { /* optional */ }
                }
                C.toast(existing ? 'Channel saved' : 'Channel added. Send a test to check it works.', 'success');
                view = null;
                await changed();
            } catch (e) {
                save.disabled = false;
                C.toast(e.message, 'error', 8000);
            }
        });
        setFooter(h('span.spacer'), h('button.btn', { type: 'button', onclick: () => { view = null; render(); } }, 'Cancel'), save);
        drawForm();
    }

    // ------------------------------------------------------------ system
    function switchRow(label, hint, on, onToggle) {
        const sw = h('button.switch', { type: 'button', role: 'switch', 'aria-checked': on ? 'true' : 'false', 'aria-label': label });
        sw.addEventListener('click', () => onToggle(sw.getAttribute('aria-checked') !== 'true', sw));
        return h('div.field-row', h('div.field-text', h('span.field-label', { text: label }), hint ? h('span.hint', { text: hint }) : null), sw);
    }

    async function putSystem(patch, sw) {
        if (sw) sw.classList.add('pending');
        try {
            const res = await api('PUT', '/api/notify/system', patch);
            ov.system = res.system;
            render();
        } catch (e) {
            if (sw) sw.classList.remove('pending');
            C.toast(e.message, 'error', 8000);
        }
    }

    async function mute(minutes) {
        try {
            const res = await api('POST', '/api/notify/mute', { minutes });
            C.toast(minutes ? `Notifications paused until ${fmtTime(res.muted_until)}` : 'Notifications resumed', 'success');
            await changed();
        } catch (e) {
            C.toast(e.message, 'error', 8000);
        }
    }

    const REBOOT_HOW = {
        crash: 'no clean shutdown (a crash, hang or power loss)',
        clean: 'a clean shutdown, not from the dashboard',
        requested: 'restarted from the dashboard',
    };

    function renderSystem(body) {
        const s = ov.system;
        const host = ov.host || {};
        const last = host.last_reboot;
        const prioSel = (key, label) => {
            const sel = h('select.select.select-sm', { 'aria-label': label }, PRIORITY.map(([v, t]) => h('option', { value: v, text: t })));
            sel.value = s[key];
            sel.addEventListener('change', () => putSystem({ [key]: sel.value }));
            return h('div.field-row', h('span.field-label', { text: label }), sel);
        };
        body.appendChild(h('section.ret-section.reboot-section',
            h('div.ret-head', icon('power'), h('div',
                h('div.ret-title', { text: 'Reboots' }),
                h('div.subtle', { text: host.booted_at ? `Up since ${fmtWhen(host.booted_at)}.${last ? ` Last reboot: ${REBOOT_HOW[last.how] || last.how}${last.booted_at ? `, ${fmtWhen(last.booted_at)}` : ''}.` : ''}` : 'Each boot is recorded when the dashboard starts.' }))),
            switchRow('Notify when the host reboots unexpectedly',
                'A crash, power cut, or someone running “sudo reboot”: any reboot that didn’t come from Restart host here.',
                s.reboot_alert, (on, sw) => putSystem({ reboot_alert: on }, sw)),
            prioSel('crash_priority', 'Crash or power loss'),
            prioSel('reboot_priority', 'Clean reboot, not from the dashboard'),
            h('div.hint.priority-note', { text: PRIORITY_NOTE }),
            switchRow('Also after Restart host from the dashboard', 'A low-priority “back online” once it’s up again.',
                s.notify_dashboard_reboot, (on, sw) => putSystem({ notify_dashboard_reboot: on }, sw))));

        renderServices(body);

        const paused = ov.muted_until;
        body.appendChild(h('section.ret-section.pause-section',
            h('div.ret-head', icon('bell-off'), h('div',
                h('div.ret-title', { text: paused ? `Paused until ${fmtWhen(paused)}` : 'Pause notifications' }),
                h('div.subtle', { text: 'For maintenance: everything is still evaluated and recorded in History, nothing is sent. Test sends still go out.' }))),
            h('div.field-inline.pause-buttons',
                [[60, '1 hour'], [8 * 60, '8 hours'], [24 * 60, '24 hours']].map(([m, label]) => h('button.btn.btn-sm', { type: 'button', onclick: () => mute(m) }, label)),
                paused ? h('button.btn.btn-sm.btn-primary', { type: 'button', onclick: () => mute(0) }, 'Resume now') : null)));

        const link = h('input.input', { type: 'url', placeholder: location.origin, 'aria-label': 'Dashboard link' });
        link.value = ov.settings.link_base || '';
        const perHour = h('input.input.input-sm', { type: 'number', min: '1', max: '1000', step: '1', 'aria-label': 'Max notifications per hour', style: { width: '90px' } });
        perHour.value = ov.settings.max_per_hour;
        const save = h('button.btn.btn-primary.btn-sm', { type: 'button' }, icon('check'), 'Save');
        save.addEventListener('click', async () => {
            try {
                const res = await api('PUT', '/api/notify/settings', { link_base: link.value.trim(), max_per_hour: parseInt(perHour.value, 10) });
                ov.settings = res.settings;
                C.toast('Saved', 'success');
            } catch (e) {
                C.toast(e.message, 'error', 8000);
            }
        });
        body.appendChild(h('section.ret-section.delivery-section',
            h('div.ret-head', icon('sliders'), h('div.ret-title', { text: 'Delivery' })),
            field('Dashboard link', h('div.field-inline', link,
                h('button.btn.btn-sm.btn-ghost', { type: 'button', onclick: () => { link.value = location.origin; } }, 'Use this address')),
            'Tapping a notification opens this address. Use one your phone can reach (over Tailscale, the address you’re using now). Empty: no link.'),
            field('At most', h('div.field-inline', perHour, h('span.subtle', { text: 'notifications per hour' })),
                'A safety net against a misconfigured rule. Past it, one warning goes out and the rest are held.'),
            h('div.rename-actions', h('span.spacer'), save)));
    }

    // ------------------------------------------------------------ services
    async function putServices(patch, sw) {
        if (sw) sw.classList.add('pending');
        try {
            const res = await api('PUT', '/api/notify/services', patch);
            ov.services = res.services;
            // In place: the section sits below the fold, and a full render scrolls the body to the top
            const old = document.querySelector('#alerts-body .services-section');
            if (old) old.replaceWith(servicesSection());
        } catch (e) {
            if (sw) sw.classList.remove('pending');
            C.toast(e.message, 'error', 8000);
        }
    }

    /** [status line, tone] for a service row */
    function serviceStatus(x) {
        if (x.self) return ['Reports its own unexpected restarts once it’s back.', 'ok'];
        if (x.episode === 'down') return [`Down since ${fmtWhen(x.down_since)}${x.reason ? `: it ${x.reason}` : ''}`, 'bad'];
        if (x.episode === 'pending') return ['Down, checking whether that was asked for', 'warn'];
        if (x.episode === 'expected') return ['Stopped (asked to)', ''];
        if (x.running) {
            const up = x.since ? ` · up ${humanDur(Date.now() / 1000 - x.since)}` : '';
            const again = x.restarts ? ` · systemd restarted it ${x.restarts}×` : '';
            return [`Running${up}${again}`, 'ok'];
        }
        if (x.running === false) return [x.state === 'failed' ? 'Failed' : 'Stopped', x.state === 'failed' ? 'bad' : ''];
        return ['No status yet', ''];
    }

    function serviceRow(x) {
        const settings = ov.services.settings;
        const [text, tone] = serviceStatus(x);
        const name = x.self ? x.name : (C.humanizeName ? C.humanizeName(x.name) : x.name);
        const sw = h('button.switch', { type: 'button', role: 'switch', 'aria-checked': x.watched ? 'true' : 'false', 'aria-label': `Watch ${name}` });
        sw.addEventListener('click', () => {
            const on = sw.getAttribute('aria-checked') !== 'true';
            if (x.self) return putServices({ dashboard: on }, sw);
            const watch = settings.watch.filter(id => id !== x.id);
            if (on) watch.push(x.id);
            return putServices({ watch }, sw);
        });
        // The ongoing outage is already the status line
        const last = x.episode === 'down' && x.last_event && x.last_event.kind === 'down' ? null : x.last_event;
        return h('div', { class: `svc-watch-row${x.watched ? ' is-watched' : ''}`, dataset: { id: x.id } },
            h('span', { class: `alert-dot ${tone === 'bad' ? 'firing' : tone === 'warn' ? 'pending' : tone === 'ok' ? 'ok' : ''}` }),
            h('div.svc-watch-text',
                h('div.svc-watch-name', h('span', { text: name }), h('span.svc-watch-unit', { text: x.unit })),
                h('div', { class: `svc-watch-status ${tone}`, text }),
                last ? h('div.svc-watch-last', { text: `Last: ${last.text.charAt(0).toLowerCase()}${last.text.slice(1)}, ${fmtWhen(last.at)}` }) : null),
            sw);
    }

    function servicesSection() {
        const sv = ov.services;
        const s = sv.settings;
        const prio = (key, label) => {
            const sel = h('select.select.select-sm', { 'aria-label': label }, PRIORITY.map(([v, t]) => h('option', { value: v, text: t })));
            sel.value = s[key];
            sel.addEventListener('change', () => putServices({ [key]: sel.value }));
            return h('div.field-row', h('span.field-label', { text: label }), sel);
        };
        const watched = sv.services.filter(x => x.watched && !x.self).length;
        return h('section.ret-section.services-section',
            h('div.ret-head', icon('server'), h('div',
                h('div.ret-title', { text: 'Services' }),
                h('div.subtle', { text: 'Notify when a watched service goes down or restarts without anyone asking. Stopping or restarting it here or with systemctl is asking; a crash, a kill, or not coming back after a reboot isn’t.' }))),
            h('div.svc-watch-list', sv.services.map(serviceRow)),
            sv.services.length === 1 ? h('div.hint', { text: 'No services are configured on this dashboard (config/service_config.json).' }) : null,
            h('div.svc-watch-settings',
                h('div.field-row', h('span.field-label', { text: 'Notify once it’s been down for' }),
                    durSelect(SVC_HOLD, s.hold, v => putServices({ hold: v }), 'Notify once it’s been down for')),
                h('div.field-row', h('span.field-label', { text: 'While it stays down' }),
                    durSelect(REPEAT, s.repeat, v => putServices({ repeat: v }), 'While it stays down')),
                switchRow('Notify when it’s running again', 'After an outage that was reported.', s.notify_recovered,
                    (on, sw) => putServices({ notify_recovered: on }, sw)),
                prio('priority', 'Down'),
                prio('crash_priority', 'Restarted on its own'),
                h('div.hint.priority-note', { text: PRIORITY_NOTE })),
            watched || s.dashboard ? null : h('div.hint', { text: 'Nothing is watched.' }));
    }

    function renderServices(body) {
        if (ov.services) body.appendChild(servicesSection());
    }

    // ------------------------------------------------------------ history
    // Delivered is the normal case, so its chip stays neutral: color is kept for
    // the message's level (the dot and label) and for delivery problems.
    const RESULT = {
        delivered: ['', 'delivered'], queued: ['', 'queued'], retrying: ['warn', 'retrying'], failed: ['bad', 'failed'],
    };
    // Each level its own color and icon, so a timeline of mostly tests and
    // resolves still shows the one critical alert at a glance
    const LEVEL = {
        critical: ['Critical', 'alert-circle'],
        warning: ['Warning', 'alert-triangle'],
        ok: ['Resolved', 'check-circle'],
        info: ['Info', 'info'],
        test: ['Test', 'bell'],
    };

    function levelOf(e) {
        if (e.source === 'test') return 'test';
        return LEVEL[e.severity] ? e.severity : 'info';
    }
    const OVERALL = {
        muted: ['', 'paused'], rate_limited: ['warn', 'held: too many'], disabled: ['', 'sending off'], no_channels: ['warn', 'no channel'],
    };

    function renderHistory(body) {
        const hist = ov.history || [];
        if (!hist.length) {
            body.appendChild(h('div.empty', icon('history'), h('div.empty-title', { text: 'Nothing sent yet' }),
                h('div', { text: 'Every notification, test and delivery attempt is listed here.' })));
            return;
        }
        const names = {};
        ov.channels.forEach(c => { names[c.id] = c.name; });
        const list = h('ol.timeline.alert-history');
        hist.forEach(e => {
            const failed = Object.values(e.results || {}).filter(r => r.error && r.status !== 'delivered');
            const level = levelOf(e);
            const [levelLabel, levelIcon] = LEVEL[level];
            const label = level === 'ok' && e.source === 'system' ? 'OK' : levelLabel;
            const meta = [fmtWhen(e.at), level === 'test' ? '' : ['alert', 'service'].includes(e.source) ? e.source : 'system',
                e.priority !== 'default' ? `${e.priority} priority` : ''].filter(Boolean).join(' · ');
            list.appendChild(h('li', { class: `timeline-item hist-item lvl-${level}`, dataset: { level } },
                h('span', { class: `timeline-dot lvl-${level}`, title: label }, icon(levelIcon)),
                h('div.timeline-body',
                    h('div.timeline-title', h('span', { text: e.title }),
                        OVERALL[e.status] ? h('span', { class: `chip ${OVERALL[e.status][0]}` }, OVERALL[e.status][1]) : null,
                        Object.keys(e.results || {}).map(cid => {
                            const [tone2, label] = RESULT[e.results[cid].status] || ['', e.results[cid].status];
                            return h('span', { class: `chip ${tone2}`, title: e.results[cid].error || '' }, `${names[cid] || cid}: ${label}`);
                        })),
                    h('div.alert-history-msg', { text: e.message }),
                    h('div.hist-meta.tnum', h('span', { class: `hist-level lvl-${level}`, text: label }), h('span.subtle', { text: ` · ${meta}` })),
                    failed.map(r => h('div.timeline-error', { text: r.error })))));
        });
        body.appendChild(list);
    }

    // ------------------------------------------------------------ open
    /**
     * open(tab, {newRule: {seriesIds, latest, chartName}, filter: {seriesIds, label}})
     */
    async function open(which, opts = {}) {
        if (which) tab = which;
        view = null;
        filter = opts.filter || null;
        document.querySelectorAll('#alerts-tabs [role="tab"]').forEach(b => b.setAttribute('aria-selected', b.dataset.tab === tab ? 'true' : 'false'));
        setFooter();
        C.openModal('alertsModal');
        ov = null;
        await load();
        if (opts.newRule && ov) openEditor(null, opts.newRule);
    }

    /** A chart's bell: its alerts if it has any, else a new one for its series. */
    function openForChart({ seriesIds, latest, name }) {
        const want = new Set(seriesIds);
        const has = summary && summary.rules.some(r => (r.series || []).some(s => want.has(s)));
        if (has) open('rules', { filter: { seriesIds, label: name } });
        else open('rules', { newRule: { seriesIds, latest, chartName: name } });
    }

    function wire() {
        const tabs = $('alerts-tabs');
        if (!tabs) return;
        tabs.addEventListener('click', (e) => {
            const t = e.target.closest('[role="tab"]');
            if (t) selectTab(t.dataset.tab);
        });
        $('alerts-refresh').addEventListener('click', () => { if (!view) load(); });
        $('alertsModal').addEventListener('modal:close', () => {
            view = null;
            if (/^#alerts/.test(location.hash)) history.replaceState(null, '', location.pathname + location.search);
        });
        C.registerCommands(() => {
            const paused = summary && summary.muted_until && summary.muted_until * 1000 > Date.now();
            return [
                { group: 'Alerts', icon: 'bell', title: 'Alerts & notifications', keywords: 'threshold ntfy notify', run: () => open('rules') },
                { group: 'Alerts', icon: 'plus', title: 'New alert', keywords: 'threshold notify', run: () => open('rules', { newRule: {} }) },
                { group: 'Alerts', icon: 'bell', title: 'Notification channels', keywords: 'ntfy phone push test', run: () => open('channels') },
                { group: 'Alerts', icon: 'history', title: 'Notification history', keywords: 'sent delivered', run: () => open('history') },
                { group: 'Alerts', icon: 'power', title: 'Reboot alerts', keywords: 'crash power system', run: () => open('system') },
                { group: 'Alerts', icon: 'server', title: 'Service alerts', keywords: 'down crash restart systemd watch dashboard', run: () => open('system') },
                paused
                    ? { group: 'Alerts', icon: 'bell', title: 'Resume notifications', keywords: 'unmute unpause', run: () => mute(0) }
                    : { group: 'Alerts', icon: 'bell-off', title: 'Pause notifications for 1 hour', keywords: 'mute silence maintenance', run: () => mute(60) },
            ];
        });
    }

    window.Alerts = {
        open, openForChart, refreshSummary, onChange,
        summary: () => summary,
        _state: () => ({ ov, tab, view, filter }),
        _sentence: sentence, _parseDur: parseDur, _fmtDur: fmtDur,
    };
    if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', wire);
    else wire();
})();
