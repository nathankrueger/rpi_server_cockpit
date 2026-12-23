/**
 * Analyses on charts (window.Analysis): a question asked of a series, like
 * "how long will this battery last?". The server answers (timeseries/
 * analysis.py); this file knows no analysis by name: the form comes from the
 * answer's `fields`, and the text, numbers and chart from its generic result,
 * so a new kind of analysis on the server shows up here by itself.
 *
 *  - The chart card's Analyze button opens the dialog (open()) on the chart's
 *    analyses, a card each (answer, settings, its forecast line on or off,
 *    change, remove) and Add; on a chart with none, straight to a new one:
 *    pick a series, adjust the settings, see the answer, add it to the chart.
 *  - A chart's analyses live in its config, `chartConfig.analyses` =
 *    [{id, type, seriesId, params, forecast?: false}], any number, several of
 *    one series too, so they sync and follow renames like its colors do.
 *  - Each shows as a line under the chart's header (stripItems()), which opens
 *    its settings, and its forecast as a dashed line on the chart itself
 *    (forecastTraces()), as far ahead as the page's Ahead buttons say (Auto: a
 *    quarter of the chart), with
 *    a dot where it reaches one of the series' alerts (an analysis has no
 *    thresholds of its own: the server hands it the series' alert rules).
 *  - A setting that must be right (`keep`: which place a sensor is at) is
 *    always saved, a default too, since defaults move: refresh() writes the
 *    answer's into an analysis saved without one. A kind's `suggests` names
 *    the settings whose default takes after its other analyses (sent along
 *    as `others`). A choice of one isn't shown.
 *
 * charts.js owns the charts: it calls init(host) with what this needs of them,
 * and loads after this file.
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const DAY = 86400;
    const REFRESH_MS = 5 * 60000;     // the server keeps an answer this long too
    const ASK_DELAY_MS = 250;
    const WAIT_MS = 6000;             // an answer still waiting for something: asked again
    const WAIT_TRIES = 3;
    const ASK_MAX = 32;               // the server's limit per request
    // How far ahead a forecast is drawn is the Charts page's Ahead setting
    // (host.ahead(): seconds, or null for Auto). Auto draws a third of what
    // the range looks back (a quarter of the chart, so the readings keep the
    // rest), on any range: it used to draw nothing while the range was a
    // sliver of what's left, which on 24 hours of a two-week forecast looked
    // broken. A chosen Ahead is drawn as chosen, as far as the forecast goes.
    const AUTO_SHARE = 1 / 3;
    // A forecast starts at the series' latest reading, which may be newer than
    // the chart's last fetch (Live off): drawn on from there if it's at most
    // this (or a tenth of the range) past the chart's end.
    const FORECAST_SLACK_S = 3 * 3600;

    let types = [];                   // [{type, label, icon, description, units, units_help, suggests}]
    let host = null;
    let results = {};                 // key(item) -> result or {error}
    let askedAt = 0;
    let waited = 0;                   // times asked again for an answer that was waiting
    let seq = 0;
    let timer = null;
    let wired = false;

    const $ = (id) => document.getElementById(id);

    // -------------------------------------------------------------- the text
    const HALF = (v) => {
        const r = Math.round(v * 2) / 2;
        const whole = Math.floor(r);
        return r === whole ? String(whole) : `${whole || ''}½`;
    };

    /** "40 min", "9 hours", "12 days", "5½ months", "2 years" as [number text, unit]. */
    function durationParts(s) {
        const months = s / (30.44 * DAY);
        let n;
        let unit;
        if (s < 5400) [n, unit] = [String(Math.max(1, Math.round(s / 60))), 'min'];
        else if (s < 2 * DAY) [n, unit] = [String(Math.round(s / 3600)), 'hour'];
        else if (s < 45 * DAY) [n, unit] = [String(Math.round(s / DAY)), 'day'];
        else if (months < 23.5) [n, unit] = [HALF(months), 'month'];
        else [n, unit] = [HALF(months / 12), 'year'];
        return [n, unit === 'min' || n === '1' ? unit : `${unit}s`];
    }

    function duration(s) {
        return durationParts(s).join(' ');
    }

    function durations([a, b]) {
        const [n1, u1] = durationParts(a);
        const [n2, u2] = durationParts(b);
        if (n1 === n2 && u1 === u2) return `${n1} ${u1}`;
        return u1 === u2 ? `${n1} to ${n2} ${u2}` : `${n1} ${u1} to ${n2} ${u2}`;
    }

    const isNear = (t) => Math.abs(t * 1000 - Date.now()) < 2 * DAY * 1000;
    const thisYear = (t) => new Date(t * 1000).getFullYear() === new Date().getFullYear();

    /** A moment: the hour matters within two days of now, the year when it isn't this one. */
    function date(t) {
        const d = new Date(t * 1000);
        if (isNear(t)) return d.toLocaleString([], { weekday: 'short', hour: 'numeric' });
        return d.toLocaleDateString([], Object.assign({ month: 'short', day: 'numeric' }, thisYear(t) ? {} : { year: 'numeric' }));
    }

    /** A moment in the coming week by its weekday and hour ("Wed 3 AM"), further off as a date. */
    function time(t) {
        if (Math.abs(t * 1000 - Date.now()) < 6.5 * DAY * 1000) {
            return new Date(t * 1000).toLocaleString([], { weekday: 'short', hour: 'numeric' });
        }
        return date(t);
    }

    function dates([a, b]) {
        if (isNear(a) && isNear(b)) return `${date(a)} – ${date(b)}`;
        const o = { month: 'short', day: 'numeric' };
        if (!thisYear(a) || !thisYear(b)) o.year = 'numeric';
        const f = new Intl.DateTimeFormat([], o);
        return f.formatRange ? f.formatRange(new Date(a * 1000), new Date(b * 1000)) : `${date(a)} – ${date(b)}`;
    }

    /** The server's text parts (strings, {time}, {date}, {dates}, {duration}, {durations}) in the viewer's locale and zone. */
    function text(parts) {
        if (parts == null) return '';
        return (Array.isArray(parts) ? parts : [parts]).map((p) => {
            if (typeof p !== 'object' || p === null) return String(p);
            if (p.time !== undefined) return time(p.time);
            if (p.date !== undefined) return date(p.date);
            if (p.dates) return dates(p.dates);
            if (p.duration !== undefined) return duration(p.duration);
            if (p.durations) return durations(p.durations);
            return '';
        }).join('');
    }


    // ------------------------------------------------------- what's analyzed
    function typeInfo(type) {
        return types.find(t => t.type === type);
    }

    const infoOf = (type) => typeInfo(type) || { type, label: type, icon: 'activity' };
    const seriesName = (id) => (host.meta(id) || {}).name || id;

    function accepts(info, units) {
        return !info.units || info.units.some(u => u.toLowerCase() === String(units || '').trim().toLowerCase());
    }

    /** Series of a chart that some analysis can be asked of. */
    function suited(config) {
        return config.seriesIds.filter(id => {
            const meta = host.meta(id);
            return meta && types.some(t => accepts(t, meta.units));
        });
    }

    /** A chart's analyses, each with its own `id`, so a chart can have any
     *  number of them, several of one series too. One saved before ids gets
     *  its kind and series as one (the same on every device, so it syncs). */
    function analysesOf(config) {
        const list = (Array.isArray(config.analyses) ? config.analyses : [])
            .filter(a => a && typeof a.type === 'string' && config.seriesIds.includes(a.seriesId));
        const ids = new Set();
        list.forEach(a => {
            if (typeof a.id !== 'string' || !a.id || ids.has(a.id)) {
                let id = `${a.type}:${a.seriesId}`;
                for (let n = 2; ids.has(id); n++) id = `${a.type}:${a.seriesId}:${n}`;
                a.id = id;
            }
            ids.add(a.id);
        });
        return list;
    }

    const newId = () => `a${Date.now().toString(36)}${Math.random().toString(36).slice(2, 6)}`;

    /** The question an analysis asks (its answer's key): kind, series, settings. */
    function key(a) {
        const p = a.params || {};
        return JSON.stringify([a.type, a.seriesId, Object.keys(p).sort().map(k => [k, p[k]])]);
    }

    /** What's asked of the server. A setting left for it to suggest comes with
     *  the kind's other analyses on the charts, which the suggestion follows. */
    function toItem(a) {
        const params = a.params || {};
        const item = { type: a.type, series_id: a.seriesId, params };
        if ((infoOf(a.type).suggests || []).some(name => params[name] === undefined)) {
            item.others = everyAnalysis().filter(b => b.type === a.type && b.id !== a.id && b.params)
                .map(b => ({ series_id: b.seriesId, params: b.params }));
        }
        return item;
    }

    const everyAnalysis = () => host.configs().flatMap(config => analysesOf(config));

    /** How many of the charts' analyses have setting `name` at `value`. */
    const using = (name, value) => (host ? everyAnalysis().filter(a => (a.params || {})[name] === value).length : 0);

    async function ask(items) {
        const out = [];
        for (let i = 0; i < items.length; i += ASK_MAX) {
            out.push(...(await C.postJSON('/api/timeseries/analyze', { items: items.slice(i, i + ASK_MAX) })).results);
        }
        return out;
    }

    // --------------------------------------------------- what it's set to
    /** A setting's value: as saved, else its default. */
    const valueOf = (a, f) => ((a.params || {})[f.name] !== undefined ? a.params[f.name] : f.default);
    const offers = (f, v) => (f.options || []).some(o => o.value === v);
    /** Whether a setting is a choice at all: one option isn't (one place). */
    const isChoice = (f) => f.kind === 'number' || (f.options || []).length > 1;

    /** A setting in words ("Learn from: The last 30 days", "Empty at 3000 mV"),
     *  or short, to tell two apart ("30 days", "warn below 38 °F"). */
    function describe(f, v, r, short) {
        if (f.kind === 'number') {
            let n = v;
            if (n == null || n === '') {
                const auto = ((r && r.placeholders) || {})[f.name];
                n = auto !== undefined ? auto : f.placeholder;
            }
            if (n == null || n === '' || !isFinite(Number(n))) return '';
            const s = `${f.label} ${n}${f.unit ? ` ${f.unit}` : ''}`;
            return short ? s.charAt(0).toLowerCase() + s.slice(1) : s;
        }
        if (!isChoice(f)) return '';
        const options = f.options || [];
        const o = options.find(x => x.value === v) || options.find(x => x.value === f.default);
        if (!o) return '';
        return short ? (o.short || o.label) : `${f.label}: ${o.label}`;
    }

    /** All its settings, for its card in the dialog. */
    function settingsText(a, r) {
        return ((r && r.fields) || []).map(f => describe(f, valueOf(a, f), r, false)).filter(Boolean).join(' · ');
    }

    /** What tells it from the chart's other analyses of its series: their kind
     *  (if `withKind`), the settings where they differ ("30 days"). */
    function variant(a, list, withKind) {
        const twins = list.filter(b => b !== a && b.seriesId === a.seriesId);
        if (!twins.length) return '';
        const parts = [];
        if (withKind && twins.some(b => b.type !== a.type)) parts.push(infoOf(a.type).label);
        const r = results[key(a)];
        const alike = twins.filter(b => b.type === a.type);
        ((r && !r.error && r.fields) || []).forEach(f => {
            if (alike.some(b => valueOf(b, f) !== valueOf(a, f))) parts.push(describe(f, valueOf(a, f), r, true));
        });
        return parts.filter(Boolean).join(', ');
    }

    // --------------------------------------------------------- on the charts
    /** Fetch the charts' answers if they're missing or `force`d or old
     *  (`again`: a retry of its own for one that was still waiting). */
    async function refresh({ force = false, again = false } = {}) {
        if (!host) return;
        if (force && !again) waited = 0;
        const items = new Map();
        host.configs().forEach(config => analysesOf(config).forEach(a => items.set(key(a), a)));
        if (!items.size) return;
        const missing = [...items.keys()].some(k => !results[k]);
        if (!force && !missing && Date.now() - askedAt < REFRESH_MS) return;
        askedAt = Date.now();
        const keys = [...items.keys()];
        let answers;
        try {
            answers = await ask(keys.map(k => toItem(items.get(k))));
        } catch (e) {
            return; // the last answers stay; the next Live tick past REFRESH_MS asks again
        }
        // a setting that must be right is saved as answered, so it can't move with its default
        let pinned = false;
        keys.forEach((k, i) => {
            const keep = (answers[i].fields || []).filter(f => f.keep && answers[i].params && answers[i].params[f.name] !== undefined);
            if (!keep.length) return;
            everyAnalysis().filter(a => key(a) === k).forEach(a => keep.forEach(f => {
                if ((a.params || {})[f.name] !== undefined) return;
                a.params = Object.assign({}, a.params, { [f.name]: answers[i].params[f.name] });
                keys[i] = key(a);
                pinned = true;
            }));
        });
        if (pinned) host.save();
        // only what the charts still have, including one saved while this was away
        const next = {};
        host.configs().forEach(config => analysesOf(config).forEach(a => { next[key(a)] = results[key(a)]; }));
        keys.forEach((k, i) => { if (k in next) next[k] = answers[i]; });
        results = next;
        host.configs().forEach(config => {
            if (!analysesOf(config).length) return;
            syncStrip(config);
            host.redraw(config);
        });
        if (dlg && dlg.view === 'list') renderList();
        // right after a restart the forecast is a few seconds away
        if (answers.some(r => r.state === 'waiting') && waited++ < WAIT_TRIES) setTimeout(() => refresh({ force: true, again: true }), WAIT_MS);
    }

    function toneIcon(result) {
        const el = icon(result && result.icon || 'activity', 'analysis-icon');
        el.dataset.tone = result && !result.error ? result.tone : 'idle';
        return el;
    }

    /** A chart card's analyses, one button each. Its height depends only on how
     *  many there are, never on the answers, so nothing moves when they land. */
    function stripItems(config) {
        const list = analysesOf(config);
        const names = ChartReadout.shortNames(config.seriesIds.map(seriesName));
        const multi = config.seriesIds.length > 1;
        return list.map(a => {
            const r = results[key(a)];
            const info = infoOf(a.type);
            const says = !r ? 'Working it out…' : r.error ? r.error : text(r.summary);
            const base = multi ? names[config.seriesIds.indexOf(a.seriesId)] : info.label;
            const extra = variant(a, list, multi);
            const full = !r || r.error ? '' : text(r.headline);
            return h('button.chart-analysis', {
                type: 'button', title: [`${info.label}: ${seriesName(a.seriesId)}`, full].filter(Boolean).join('\n'),
                dataset: { key: a.id },
            }, toneIcon(r && !r.error ? r : { icon: info.icon, error: true }),
            h('span.chart-analysis-name', { text: extra ? `${base} · ${extra}` : base }), h('span.chart-analysis-says.tnum', { text: says }));
        });
    }

    function syncStrip(config, wrapper) {
        wrapper = wrapper || host.card(config.id);
        if (!wrapper) return;
        let el = wrapper.querySelector('.chart-analyses');
        const items = stripItems(config);
        if (!items.length) {
            if (el) el.remove();
        } else {
            if (!el) {
                el = h('div.chart-analyses');
                el.addEventListener('click', (e) => {
                    const b = e.target.closest('.chart-analysis');
                    if (b) open(config.id, { id: b.dataset.key });
                });
                wrapper.querySelector('.chart-header').after(el);
            }
            C.morph(el, items);
        }
        const btn = wrapper.querySelector('.analyze-btn');
        if (btn) btn.hidden = !suited(config).length && !analysesOf(config).length;
    }

    /** Dashed continuations for a chart showing [start, end] (epoch seconds),
     *  and a dot where each reaches one of its series' alerts (with when). */
    function forecastTraces(config, start, end) {
        const span = end - start;
        if (!(span > 0)) return [];
        const chosen = host.ahead ? host.ahead() : null;
        const out = [];
        analysesOf(config).forEach(a => {
            const r = results[key(a)];
            const f = r && !r.error && r.chart && r.chart.forecast;
            if (a.forecast === false || !f || f.length < 2) return;
            // It starts at the latest reading, which can be newer than the chart's
            // own last fetch (Live off): drawn on from there. A chart of some
            // stretch in the past gets none.
            const f0 = f[0][0];
            if (f0 < start || f0 > end + Math.max(FORECAST_SLACK_S, span * 0.1)) return;
            const from = Math.max(end, f0);
            const until = from + (chosen || span * AUTO_SHARE);
            const pts = f.filter(p => p[0] <= until);
            const over = f[pts.length];
            if (over && pts.length) {
                const p = pts[pts.length - 1];
                pts.push([until, p[1] + (over[1] - p[1]) * (until - p[0]) / (over[0] - p[0])]);
            }
            if (pts.length < 2) return;
            const color = host.color(config, a.seriesId);
            out.push({
                x: pts.map(p => new Date(p[0] * 1000)), y: pts.map(p => p[1]),
                mode: 'lines', name: `${r.series_name} (forecast)`, showlegend: false,
                meta: { units: r.units, readout: 'near' },
                line: { width: 2, dash: 'dash', color },
            });
            ((r.chart.marks) || []).filter(m => m.alert && m.value != null && m.t >= f0 && m.t <= until).forEach(m => {
                const tone = C.cssVar(`--${m.tone || 'warn'}`) || color;
                out.push({
                    x: [new Date(m.t * 1000)], y: [m.value], mode: 'markers+text', showlegend: false,
                    name: `${r.series_name}: ${m.label}`, text: [time(m.t)], textposition: 'top right',
                    textfont: { size: 11.5, color: C.cssVar('--text') }, hoverinfo: 'skip',
                    meta: { readout: false },
                    marker: { size: 10, color: tone, line: { width: 2, color: C.cssVar('--surface-solid') } },
                    line: { color: tone },
                });
            });
        });
        return out;
    }

    // ------------------------------------------------------------ the dialog
    // One dialog, two views: the chart's analyses ("list": a card each, Add) and
    // one analysis being made or changed ("edit"). An edit never turns into
    // another analysis: picking another series changes this one's series.
    // dlg = {chartId, view, back: came from the list (Save / Cancel go back to
    // it), edit: {id (null: new), type, seriesId, params, forecast, n, result,
    // answerKey, error, errorKey}}
    let dlg = null;
    let edits = 0;

    function configOf(chartId) {
        return host.configs().find(c => c.id === chartId);
    }

    /** The Analyze button and the palette: the chart's analyses, or a new one if
     *  it has none. {id}: that analysis' settings (its line under the header). */
    function open(chartId, opts = {}) {
        const config = configOf(chartId);
        if (!config) return;
        const list = analysesOf(config);
        if (!list.length && !suited(config).length) return;
        wire();
        dlg = { chartId, view: null, back: false, edit: null };
        $('analysis-subtitle').textContent = config.name;
        const one = opts.id && list.find(a => a.id === opts.id);
        if (one) startEdit(one, false);
        else if (list.length && !opts.add) showList();
        else startEdit(null, false);
        C.openModal('analysis-modal');
    }

    function wire() {
        if (wired) return;
        wired = true;
        const modal = $('analysis-modal');
        modal.addEventListener('modal:close', () => {
            clearTimeout(timer);
            seq++;
            const plot = $('analysis-plot');
            if (plot && window.Plotly) { Plotly.purge(plot); delete plot.dataset.plotted; }
            dlg = null;
        });
        $('analysis-save').addEventListener('click', () => dlg && save());
        $('analysis-cancel').addEventListener('click', () => dlg && leave());
        $('analysis-remove').addEventListener('click', () => dlg && removeEditing());
        $('analysis-back').addEventListener('click', () => dlg && showList());
        $('analysis-add').addEventListener('click', () => dlg && startEdit(null, true));
        $('analysis-done').addEventListener('click', () => C.closeModal('analysis-modal'));
        $('analysis-list').addEventListener('click', onListClick);
    }

    function renderView() {
        const config = configOf(dlg.chartId);
        const listing = dlg.view === 'list';
        $('analysis-list').hidden = !listing;
        $('analysis-edit-view').hidden = listing;
        $('analysis-add').hidden = !listing || !suited(config).length;
        $('analysis-done').hidden = !listing;
        $('analysis-cancel').hidden = listing;
        $('analysis-save').hidden = listing;
        $('analysis-remove').hidden = listing || !dlg.edit.id;
        $('analysis-back').hidden = listing || !analysesOf(config).length;
        if (listing) {
            $('analysis-title').textContent = 'Analyses';
            $('analysis-help').hidden = true;
            C.clear($('analysis-chip')).appendChild(icon('trend-up'));
            renderList();
        } else {
            renderForm();
            renderResult();
        }
    }

    // --- the list
    function showList() {
        clearTimeout(timer);
        seq++;                         // an answer on its way to the editor is dropped
        dlg.view = 'list';
        dlg.edit = null;
        renderView();
        refresh();                     // answers it doesn't have yet
    }

    function renderList() {
        const config = configOf(dlg.chartId);
        const list = analysesOf(config);
        C.morph($('analysis-list'), list.length ? list.map(a => card(a, list))
            : [h('div.analysis-empty', { text: 'Nothing on this chart is analyzed yet.' })]);
    }

    function card(a, list) {
        const r = results[key(a)];
        const ok = r && !r.error;
        const info = infoOf(a.type);
        const name = seriesName(a.seriesId);
        const line = ok && r.chart && (r.chart.forecast || []).length > 1;
        const settings = ok ? settingsText(a, r) : '';
        const extra = variant(a, list, false);
        return h('div.analysis-card', { dataset: { key: a.id } },
            toneIcon(ok ? r : { icon: info.icon, error: true }),
            h('button.analysis-card-main', { type: 'button', dataset: { act: 'edit' }, title: 'Change its settings' },
                h('span.analysis-card-title', h('span.analysis-card-name', { text: extra ? `${name} · ${extra}` : name }),
                    h('span.chip', { text: info.label })),
                h('span.analysis-card-says', { text: !r ? 'Working it out…' : r.error ? r.error : text(r.headline) }),
                settings ? h('span.analysis-card-sub', { text: settings }) : null),
            h('div.analysis-card-actions',
                line ? h('label.analysis-card-line', { title: 'Its forecast as a dashed line on the chart' }, 'Forecast line',
                    h('button.switch.switch-sm', {
                        type: 'button', role: 'switch', dataset: { act: 'line' },
                        'aria-checked': String(a.forecast !== false), 'aria-label': `${name}: forecast line on the chart`,
                    })) : null,
                h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', dataset: { act: 'edit' }, title: 'Change', 'aria-label': `Change ${info.label}: ${name}` }, icon('pencil')),
                h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', dataset: { act: 'remove' }, title: 'Remove', 'aria-label': `Remove ${info.label}: ${name}` }, icon('trash'))));
    }

    function onListClick(e) {
        const act = e.target.closest('[data-act]');
        const el = e.target.closest('.analysis-card');
        if (!act || !el || !dlg) return;
        const config = configOf(dlg.chartId);
        const a = analysesOf(config).find(x => x.id === el.dataset.key);
        if (!a) return;
        if (act.dataset.act === 'edit') {
            startEdit(a, true);
        } else if (act.dataset.act === 'line') {
            if (a.forecast === false) delete a.forecast;
            else a.forecast = false;
            store(config, analysesOf(config));
            renderList();
        } else if (act.dataset.act === 'remove') {
            removeEntry(config, a).then(gone => { if (gone && dlg) renderView(); });
        }
    }

    /** Take one off its chart, once asked. Resolves to whether it went. */
    async function removeEntry(config, a) {
        const ok = await C.confirm({
            title: `Remove ${infoOf(a.type).label} of ${seriesName(a.seriesId)}?`,
            body: 'Its line under the chart’s header and its forecast come off the chart. Its alerts stay as they are.',
            confirmLabel: 'Remove', icon: 'trash',
        });
        if (!ok || !dlg) return false;
        store(config, analysesOf(config).filter(x => x.id !== a.id));
        return true;
    }

    // --- one analysis
    /** Its kind, if that doesn't suit the series: the first that does (and its own settings). */
    function fitType(e) {
        const units = (host.meta(e.seriesId) || {}).units;
        const info = typeInfo(e.type);
        if (info && accepts(info, units)) return;
        const t = types.find(x => accepts(x, units));
        if (t) e.type = t.type;
        e.params = {};
    }

    /** Change `entry`, or make a new one (null) for the first series that has none. */
    function startEdit(entry, back) {
        const config = configOf(dlg.chartId);
        const series = suited(config);
        const e = entry
            ? { id: entry.id, type: entry.type, seriesId: entry.seriesId, params: Object.assign({}, entry.params), forecast: entry.forecast !== false }
            : { id: null, type: null, params: {}, forecast: true,
                seriesId: series.find(id => !analysesOf(config).some(a => a.seriesId === id)) || series[0] };
        if (!entry) fitType(e);
        const r = entry && results[key(entry)];
        Object.assign(e, { n: ++edits, result: r && !r.error ? r : null, error: null, errorKey: null });
        e.answerKey = e.result ? key(e) : null;
        dlg.view = 'edit';
        dlg.back = back;
        dlg.edit = e;
        renderView();
        request(0);
    }

    function request(delay, tries = 0) {
        clearTimeout(timer);
        const mine = ++seq;
        const e = dlg.edit;
        if (!tries) $('analysis-result').classList.add('is-loading');
        timer = setTimeout(async () => {
            const k = key(e);
            let answer;
            try {
                [answer] = await ask([toItem(e)]);
            } catch (err) {
                answer = { error: err.message || 'Couldn’t reach the server' };
            }
            if (mine !== seq || !dlg || dlg.edit !== e) return;
            if (answer.error) {
                Object.assign(e, { error: answer, errorKey: k });
            } else {
                Object.assign(e, { error: null, errorKey: null, result: answer, answerKey: k });
            }
            renderForm();
            renderResult();
            // a place just added: its forecast is a few seconds away
            if (answer.state === 'waiting' && tries < WAIT_TRIES) request(WAIT_MS, tries + 1);
        }, delay);
    }

    function select(options, value, label, onChange) {
        const sel = h('select.select', { 'aria-label': label });
        const groups = {};
        options.forEach(o => {
            const opt = h('option', { value: o.value, disabled: !!o.disabled, text: o.dates ? `${o.label} (${dates(o.dates)})` : o.label });
            if (!o.group) { sel.appendChild(opt); return; }
            if (!groups[o.group]) { groups[o.group] = h('optgroup', { label: o.group }); sel.appendChild(groups[o.group]); }
            groups[o.group].appendChild(opt);
        });
        sel.value = value;
        sel.addEventListener('change', () => onChange(sel.value));
        return sel;
    }

    /** A setting: its label, its control, and its help behind an ⓘ beside the
     *  label (shown under the control when asked: always there, it made the
     *  form a wall of text and put the controls out of line). */
    function fieldRow(name, label, control, help) {
        const tip = help ? h('div.hint.analysis-help', { hidden: true, text: help }) : null;
        const info = help ? h('button.analysis-help-btn', {
            type: 'button', title: help, 'aria-label': `About ${label}`, 'aria-expanded': 'false',
            onclick: () => { tip.hidden = !tip.hidden; info.setAttribute('aria-expanded', String(!tip.hidden)); },
        }, icon('info')) : null;
        return h('div.field.analysis-field', { dataset: { field: name } },
            h('div.analysis-field-head', h('label.field-label', { text: label }), info), control, tip);
    }

    /** The form, rebuilt only when what it offers changes (another series, other
     *  options), so a field being typed in keeps its text and focus. */
    function renderForm() {
        const e = dlg.edit;
        const config = configOf(dlg.chartId);
        const series = suited(config);
        const units = (host.meta(e.seriesId) || {}).units;
        const kinds = types.filter(t => accepts(t, units));
        // refused with the settings on offer: another can be picked
        const refusal = !!e.error && e.errorKey === key(e) && e.error.fields;
        const fields = ((refusal && refusal.length ? refusal : e.result && e.result.fields) || [])
            .filter(f => isChoice(f) || (f.keep && e.params[f.name] !== undefined && !offers(f, e.params[f.name])));
        const form = $('analysis-form');
        const sig = JSON.stringify([e.n, series, e.seriesId, kinds.map(k => k.type), e.type, fields]);
        const changed = () => {
            Object.assign(e, { result: null, answerKey: null, error: null, errorKey: null });
            renderForm();
            renderResult();
            request(0);
        };
        if (form.dataset.sig !== sig) {
            form.dataset.sig = sig;
            C.clear(form);
            if (series.length > 1) {
                form.appendChild(fieldRow('series', 'Series', select(
                    series.map(id => ({ value: id, label: seriesName(id) })), e.seriesId, 'Series',
                    v => { e.seriesId = v; fitType(e); changed(); })));
            }
            if (kinds.length > 1) {
                form.appendChild(fieldRow('type', 'Analysis', select(
                    kinds.map(t => ({ value: t.type, label: t.label })), e.type, 'Analysis',
                    v => { e.type = v; e.params = {}; changed(); })));
            }
            fields.forEach(f => form.appendChild(fieldRow(f.name, f.label, control(f), f.help)));
        }
        const info = infoOf(e.type);
        $('analysis-title').textContent = info.label;
        C.clear($('analysis-chip')).appendChild(icon(info.icon));
        $('analysis-help').hidden = !info.help_url;
        if (info.help_url) $('analysis-help').href = info.help_url;
        fields.filter(f => f.kind === 'number').forEach(f => {
            const input = form.querySelector(`[data-field="${f.name}"] input`);
            const auto = ((e.result || {}).placeholders || {})[f.name];
            if (input) input.placeholder = auto !== undefined ? auto : f.placeholder || '';
        });
        const refused = !!e.error && e.errorKey === key(e);
        form.querySelectorAll('.input, .select').forEach(el => {
            el.classList.toggle('is-invalid', refused && e.error.field === el.closest('.field').dataset.field);
        });
        $('analysis-save').textContent = e.id ? 'Save' : 'Add to chart';
        $('analysis-save').disabled = refused;
        $('analysis-remove').hidden = !e.id;
    }

    function control(f) {
        const e = dlg.edit;
        const change = (v, delay) => {
            if (v === '' || v == null || (v === f.default && !f.keep)) delete e.params[f.name];
            else e.params[f.name] = v;
            request(delay);
        };
        if (f.kind === 'number') {
            const input = h('input.input', { type: 'number', step: 'any', inputmode: 'decimal', 'aria-label': f.label, min: f.min, max: f.max });
            input.value = e.params[f.name] !== undefined ? e.params[f.name] : '';
            input.addEventListener('input', () => change(input.value === '' ? '' : parseFloat(input.value), ASK_DELAY_MS));
            return h('div.field-inline', input, f.unit ? h('span.subtle', { text: f.unit }) : null);
        }
        // a saved choice that's no longer offered reads as the default, as on
        // the server; one that must be right has to be picked again
        const saved = e.params[f.name];
        if (f.keep && saved !== undefined && !offers(f, saved)) {
            return select([{ value: '', label: 'Choose…', disabled: true }, ...f.options], '', f.label, v => change(v, 0));
        }
        return select(f.options, offers(f, saved) ? saved : f.default, f.label, v => change(v, 0));
    }

    function renderResult() {
        const e = dlg.edit;
        const box = $('analysis-result');
        const r = e.result;
        if (!box.firstChild) {
            box.append(
                h('div.analysis-error.callout.bad#analysis-error', { hidden: true }),
                h('div.analysis-headline#analysis-headline', { 'aria-live': 'polite' }),
                h('div.analysis-stats#analysis-stats'),
                h('div.analysis-plot#analysis-plot'),
                h('div.analysis-under',
                    h('div.analysis-key#analysis-key'),
                    h('label.analysis-forecast#analysis-forecast-row', { hidden: true, title: 'Draws the forecast on the chart, as far as Ahead says (above the charts)' },
                        'Forecast on the chart',
                        h('button.switch.switch-sm#analysis-forecast', { type: 'button', role: 'switch', 'aria-checked': 'true',
                            onclick: () => { if (dlg && dlg.edit) { dlg.edit.forecast = !dlg.edit.forecast; syncForecast(); } } }))),
                h('ul.analysis-notes#analysis-notes'));
        }
        const err = $('analysis-error');
        err.hidden = !e.error;
        if (e.error) C.clear(err).append(icon('alert-circle'), h('span', { text: e.error.error }));
        box.classList.toggle('is-loading', !r && !e.error);
        box.classList.toggle('is-empty', !r);
        C.morph($('analysis-headline'), r ? [toneIcon(r), h('span', { text: text(r.headline) })]
            : [h('span.subtle', { text: e.error ? 'No answer' : 'Working it out…' })]);
        C.morph($('analysis-stats'), ((r && r.stats) || []).map(s => h('div.analysis-stat',
            h('div.analysis-stat-label', { text: s.label }),
            h('div.analysis-stat-value.tnum', { text: text(s.value) }),
            h('div.analysis-stat-sub.tnum', { text: text(s.sub) }))));
        syncForecast();
        C.morph($('analysis-notes'), ((r && r.notes) || []).map(n => h('li', { text: text(n) })));
        drawPlot(r);
    }

    function syncForecast() {
        const e = dlg.edit;
        const r = e.result;
        $('analysis-forecast-row').hidden = !(r && r.chart && (r.chart.forecast || []).length > 1);
        $('analysis-forecast').setAttribute('aria-checked', String(e.forecast));
    }

    async function drawPlot(r) {
        const plot = $('analysis-plot');
        const chart = (r && r.chart) || {};
        const keyEl = $('analysis-key');
        const has = (name) => (chart[name] || []).length > 1;
        if (!has('history')) {
            C.clear(keyEl);
            if (window.Plotly && plot.dataset.plotted) { Plotly.purge(plot); delete plot.dataset.plotted; }
            return;
        }
        try { await C.plotly(); } catch (e) { return; }
        if (!dlg || !dlg.edit || dlg.edit.result !== r) return;
        const color = host.color(configOf(dlg.chartId), dlg.edit.seriesId);
        const rgb = C.hexToRgb(color) || { r: 128, g: 128, b: 128 };
        const soft = `rgba(${rgb.r}, ${rgb.g}, ${rgb.b}, 0.16)`;
        const x = (points) => points.map(p => new Date(p[0] * 1000));
        const silent = { readout: false };
        const line = (points, i, extra) => Object.assign({ x: x(points), y: points.map(p => p[i]), mode: 'lines', showlegend: false }, extra);
        const theme = C.plotlyTheme();
        const quiet = theme.xaxis.color;
        const traces = [];
        if (has('band')) {
            traces.push(line(chart.band, 1, { meta: silent, line: { width: 0, color } }),
                line(chart.band, 2, { meta: silent, line: { width: 0, color }, fill: 'tonexty', fillcolor: soft }));
        }
        traces.push(line(chart.history, 1, { name: 'Readings', meta: { units: r.units, readout: 'near' }, line: { width: 2, color } }));
        if (has('fit')) traces.push(line(chart.fit, 1, { meta: silent, line: { width: 1.25, color: quiet } }));
        if (has('left_out')) traces.push(line(chart.left_out, 1, { name: 'Left out', meta: { units: r.units, readout: 'near' }, line: { width: 2, color, dash: 'dot' } }));
        if (has('forecast')) traces.push(line(chart.forecast, 1, { name: 'Forecast', meta: { units: r.units, readout: 'near' }, line: { width: 2, color, dash: 'dash' } }));

        const shapes = (chart.levels || []).map(l => ({
            type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: l.value, y1: l.value, line: { color: quiet, width: 1, dash: 'dot' }, layer: 'below',
        }));
        const annotations = (chart.levels || []).map(l => ({
            xref: 'paper', x: 0, xanchor: 'left', yref: 'y', y: l.value, yanchor: 'bottom', showarrow: false,
            text: `${l.label} ${+l.value.toPrecision(4)} ${r.units}`, font: { size: 11, color: quiet },
        }));
        const end = (chart.forecast || []).slice(-1)[0];
        (chart.marks || []).forEach(m => {
            // at its own value, else where the forecast ends (a battery's empty)
            const y = m.value != null ? m.value : end && end[1];
            if (y == null) return;
            const fill = m.alert ? C.cssVar(`--${m.tone || 'warn'}`) || color : color;
            traces.push({ x: [new Date(m.t * 1000)], y: [y], mode: 'markers', showlegend: false, meta: silent,
                marker: { size: 9, color: fill, line: { width: 2, color: C.cssVar('--surface-solid') } } });
            // right of the line that comes down to it; under it where the line turns up again (a low)
            const next = (chart.forecast || []).find(p => p[0] > m.t + 6 * 3600);
            const under = !!next && next[1] > y;
            annotations.push({ x: new Date(m.t * 1000), y, xanchor: 'left', yanchor: under ? 'top' : 'bottom', xshift: 7, yshift: under ? -2 : 3, showarrow: false,
                bgcolor: C.cssVar('--surface-solid'), borderpad: 1, text: time(m.t), font: { size: 11.5, color: C.cssVar('--text') } });
        });
        const layout = Object.assign(theme, {
            margin: { l: 52, r: 14, t: 12, b: 32 }, showlegend: false, hovermode: false, autosize: true,
            dragmode: ChartReadout.touchFirst ? false : 'zoom', shapes, annotations,
        });
        layout.xaxis = Object.assign(theme.xaxis, { showgrid: false });
        layout.yaxis = Object.assign(theme.yaxis, { title: { text: r.units, font: theme.yaxis.title.font } });
        if (plot.dataset.plotted) Plotly.react(plot, traces, layout);
        else Plotly.newPlot(plot, traces, layout, { responsive: true, displayModeBar: false });
        plot.dataset.plotted = '1';
        ChartReadout.attach(plot);
        const swatch = (cls, label) => h('span.analysis-key-item', h(`span.analysis-key-mark.${cls}`), label);
        keyEl.style.setProperty('--c', color);
        keyEl.style.setProperty('--c-soft', soft);
        C.morph(keyEl, [swatch('is-line', 'Readings'), has('fit') ? swatch('is-fit', 'Fit') : null,
            has('left_out') ? swatch('is-dot', 'Left out') : null,
            has('forecast') ? swatch('is-dash', 'Forecast') : null, has('band') ? swatch('is-band', 'Likely range') : null].filter(Boolean));
    }

    // ------------------------------------------------------------------ save
    function store(config, list) {
        if (list.length) config.analyses = list;
        else delete config.analyses;
        host.save();
        syncStrip(config);
        host.redraw(config);
    }

    /** Settings worth saving: those that differ from the defaults and are still
     *  offered (`r`: the answer to them), as the server reads them anyway, and
     *  the ones that must be right (`keep`), as answered. */
    function cleanParams(params, r) {
        const out = Object.assign({}, params);
        if (!r) return out;
        const fields = r.fields || [];
        Object.keys(out).forEach(k => {
            const f = fields.find(x => x.name === k);
            if (!f || out[k] === f.default || (f.kind !== 'number' && !offers(f, out[k]))) delete out[k];
        });
        fields.filter(f => f.keep).forEach(f => { out[f.name] = (r.params || {})[f.name]; });
        return out;
    }

    function save() {
        const config = configOf(dlg.chartId);
        const e = dlg.edit;
        const answered = e.result && e.answerKey === key(e) ? e.result : null;
        const entry = { id: e.id || newId(), type: e.type, seriesId: e.seriesId, params: cleanParams(e.params, answered) };
        if (!e.forecast) entry.forecast = false;
        // the answer to exactly these settings, if it's in; else the chart asks
        // (never an answer to the settings before: that read as "not saved")
        if (answered) results[key(entry)] = answered;
        askedAt = askedAt || Date.now();
        const k = key(entry);
        const list = analysesOf(config).filter(a => a.id === entry.id || key(a) !== k);   // a twin of it goes
        const i = list.findIndex(a => a.id === entry.id);
        if (i < 0) list.push(entry);
        else list[i] = entry;
        store(config, list);
        refresh();
        leave();
    }

    /** Back where the edit came from: the list, or the chart. */
    function leave() {
        if (dlg.back) showList();
        else C.closeModal('analysis-modal');
    }

    async function removeEditing() {
        const config = configOf(dlg.chartId);
        const a = analysesOf(config).find(x => x.id === dlg.edit.id);
        if (!a) return leave();
        if (!(await removeEntry(config, a))) return;
        if (dlg.back && analysesOf(config).length) showList();
        else C.closeModal('analysis-modal');
    }

    /** {configs(), meta(id), color(config, id), card(chartId), redraw(config), save(), ahead()} from charts.js. */
    async function init(h_) {
        host = h_;
        try {
            types = (await C.fetchJSON('/api/timeseries/analyses')).analyses || [];
        } catch (e) {
            types = []; // no Analyze buttons; saved analyses still show
        }
    }

    /** Whether any chart has a forecast line to draw (the Ahead buttons show only then). */
    function hasForecasts() {
        return host ? host.configs().some(config => analysesOf(config).some(a => {
            const r = results[key(a)];
            const f = a.forecast !== false && r && !r.error && r.chart && r.chart.forecast;
            return !!f && f.length >= 2;
        })) : false;
    }

    window.Analysis = {
        init, open, refresh, syncStrip, forecastTraces, hasForecasts, using,
        canAnalyze: (config) => suited(config).length > 0 || analysesOf(config).length > 0,
        text, // tests
        _state: () => dlg,
    };
})();
