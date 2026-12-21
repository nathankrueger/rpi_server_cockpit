/**
 * Analyses on charts (window.Analysis): a question asked of a series, like
 * "how long will this battery last?". The server answers (timeseries/
 * analysis.py); this file knows no analysis by name: the form comes from the
 * answer's `fields`, and the text, numbers and chart from its generic result,
 * so a new kind of analysis on the server shows up here by itself.
 *
 *  - The chart card's Analyze button opens the dialog (open()): pick a series,
 *    adjust the settings, see the answer, add it to the chart.
 *  - A chart's analyses live in its config, `chartConfig.analyses` =
 *    [{type, seriesId, params, forecast?: false}] (one per type and series),
 *    so they sync and follow renames like its colors do.
 *  - Each shows as a line under the chart's header (strip()), and its forecast
 *    as a dashed line on the chart itself (forecastTraces()) once the range is
 *    long enough to see it move.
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
    const ASK_MAX = 32;               // the server's limit per request
    // A forecast is drawn as far ahead as the chart looks back, so the readings
    // keep half the chart, and not at all while that's a sliver of what's left:
    // an hour of a five-month forecast is a flat line.
    const FORECAST_MIN_SHARE = 0.08;

    let types = [];                   // [{type, label, icon, description, units, units_help}]
    let host = null;
    let results = {};                 // key(item) -> result or {error}
    let askedAt = 0;
    let state = null;                 // the open dialog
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

    function dates([a, b]) {
        if (isNear(a) && isNear(b)) return `${date(a)} – ${date(b)}`;
        const o = { month: 'short', day: 'numeric' };
        if (!thisYear(a) || !thisYear(b)) o.year = 'numeric';
        const f = new Intl.DateTimeFormat([], o);
        return f.formatRange ? f.formatRange(new Date(a * 1000), new Date(b * 1000)) : `${date(a)} – ${date(b)}`;
    }

    /** The server's text parts (strings, {date}, {dates}, {duration}, {durations}) in the viewer's locale and zone. */
    function text(parts) {
        if (parts == null) return '';
        return (Array.isArray(parts) ? parts : [parts]).map((p) => {
            if (typeof p !== 'object' || p === null) return String(p);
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

    function analysesOf(config) {
        return (Array.isArray(config.analyses) ? config.analyses : [])
            .filter(a => a && typeof a.type === 'string' && config.seriesIds.includes(a.seriesId));
    }

    const same = (a, b) => a.type === b.type && a.seriesId === b.seriesId;

    function key(a) {
        const p = a.params || {};
        return JSON.stringify([a.type, a.seriesId, Object.keys(p).sort().map(k => [k, p[k]])]);
    }

    const toItem = (a) => ({ type: a.type, series_id: a.seriesId, params: a.params || {} });

    async function ask(items) {
        const out = [];
        for (let i = 0; i < items.length; i += ASK_MAX) {
            out.push(...(await C.postJSON('/api/timeseries/analyze', { items: items.slice(i, i + ASK_MAX) })).results);
        }
        return out;
    }

    // --------------------------------------------------------- on the charts
    /** Fetch the charts' answers if they're missing or `force`d or old. */
    async function refresh({ force = false } = {}) {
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
    }

    function toneIcon(result) {
        const el = icon(result && result.icon || 'activity', 'analysis-icon');
        el.dataset.tone = result && !result.error ? result.tone : 'idle';
        return el;
    }

    /** A chart card's analyses, one button each. Its height depends only on how
     *  many there are, never on the answers, so nothing moves when they land. */
    function stripItems(config) {
        const names = ChartReadout.shortNames(config.seriesIds.map(id => (host.meta(id) || {}).name || id));
        return analysesOf(config).map(a => {
            const r = results[key(a)];
            const info = typeInfo(a.type) || { label: a.type, icon: 'activity' };
            const says = !r ? 'Working it out…' : r.error ? r.error : text(r.summary);
            const name = config.seriesIds.length > 1 ? names[config.seriesIds.indexOf(a.seriesId)] : info.label;
            const full = !r || r.error ? '' : text(r.headline);
            return h('button.chart-analysis', {
                type: 'button', title: [`${info.label}: ${(host.meta(a.seriesId) || {}).name || a.seriesId}`, full].filter(Boolean).join('\n'),
                dataset: { key: `${a.type}:${a.seriesId}` },
            }, toneIcon(r && !r.error ? r : { icon: info.icon, error: true }),
            h('span.chart-analysis-name', { text: name }), h('span.chart-analysis-says.tnum', { text: says }));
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
                    if (!b) return;
                    const [type, ...sid] = b.dataset.key.split(':');
                    open(config.id, { type, seriesId: sid.join(':') });
                });
                wrapper.querySelector('.chart-header').after(el);
            }
            C.morph(el, items);
        }
        const btn = wrapper.querySelector('.analyze-btn');
        if (btn) btn.hidden = !suited(config).length;
    }

    /** Dashed continuations for a chart showing [start, end] (epoch seconds). */
    function forecastTraces(config, start, end) {
        const span = end - start;
        if (!(span > 0)) return [];
        return analysesOf(config).map(a => {
            const r = results[key(a)];
            const f = r && r.chart && r.chart.forecast;
            if (a.forecast === false || !f || f.length < 2 || f[0][0] < start || f[0][0] > end) return null;
            const until = end + span;
            const last = f[f.length - 1][0];
            if (span < FORECAST_MIN_SHARE * (last - end)) return null;
            const pts = f.filter(p => p[0] <= until);
            const over = f[pts.length];
            if (over && pts.length) {
                const p = pts[pts.length - 1];
                pts.push([until, p[1] + (over[1] - p[1]) * (until - p[0]) / (over[0] - p[0])]);
            }
            if (pts.length < 2) return null;
            return {
                x: pts.map(p => new Date(p[0] * 1000)), y: pts.map(p => p[1]),
                mode: 'lines', name: `${r.series_name} (forecast)`, showlegend: false,
                meta: { units: r.units, readout: 'near' },
                line: { width: 2, dash: 'dash', color: host.color(config, a.seriesId) },
            };
        }).filter(Boolean);
    }

    // ------------------------------------------------------------ the dialog
    function configOf(chartId) {
        return host.configs().find(c => c.id === chartId);
    }

    function open(chartId, opts = {}) {
        const config = configOf(chartId);
        if (!config) return;
        const series = suited(config);
        if (!series.length) return;
        const seriesId = series.includes(opts.seriesId) ? opts.seriesId
            : series.find(id => !analysesOf(config).some(a => a.seriesId === id)) || series[0];
        state = { chartId, seriesId, type: opts.type, params: {}, forecast: true, saved: null, result: null };
        load();
        wire();
        $('analysis-subtitle').textContent = config.name;
        renderForm();
        renderResult();
        C.openModal('analysis-modal');
        request(0);
    }

    /** The settings of the series and analysis picked: the chart's own, or fresh ones. */
    function load() {
        const units = (host.meta(state.seriesId) || {}).units;
        const info = typeInfo(state.type);
        if (!info || !accepts(info, units)) state.type = types.find(t => accepts(t, units)).type;
        state.saved = analysesOf(configOf(state.chartId)).find(a => same(a, state)) || null;
        state.params = Object.assign({}, state.saved && state.saved.params);
        state.forecast = !state.saved || state.saved.forecast !== false;
        state.result = null;
        state.error = null;
    }

    function wire() {
        if (wired) return;
        wired = true;
        const modal = $('analysis-modal');
        modal.addEventListener('modal:close', () => {
            clearTimeout(timer);
            seq++;
            const plot = $('analysis-plot');
            if (plot && window.Plotly) Plotly.purge(plot);
            state = null;
        });
        $('analysis-save').addEventListener('click', save);
        $('analysis-remove').addEventListener('click', remove);
    }

    function request(delay) {
        clearTimeout(timer);
        const mine = ++seq;
        $('analysis-result').classList.add('is-loading');
        timer = setTimeout(async () => {
            let answer;
            try {
                [answer] = await ask([toItem(state)]);
            } catch (e) {
                answer = { error: e.message || 'Couldn’t reach the server' };
            }
            if (mine !== seq || !state) return;
            if (answer.error) {
                state.error = answer;
            } else {
                state.error = null;
                state.result = answer;
            }
            renderForm();
            renderResult();
        }, delay);
    }

    function select(options, value, label, onChange) {
        const sel = h('select.select', { 'aria-label': label });
        const groups = {};
        options.forEach(o => {
            const opt = h('option', { value: o.value, text: o.dates ? `${o.label} (${dates(o.dates)})` : o.label });
            if (!o.group) { sel.appendChild(opt); return; }
            if (!groups[o.group]) { groups[o.group] = h('optgroup', { label: o.group }); sel.appendChild(groups[o.group]); }
            groups[o.group].appendChild(opt);
        });
        sel.value = value;
        sel.addEventListener('change', () => onChange(sel.value));
        return sel;
    }

    const fieldRow = (name, label, control, hint) => h('div.field.analysis-field', { dataset: { field: name } },
        h('label.field-label', { text: label }), control, hint ? h('div.hint', { text: hint }) : null);

    /** The form, rebuilt only when what it offers changes (another series, other
     *  options), so a field being typed in keeps its text and focus. */
    function renderForm() {
        const config = configOf(state.chartId);
        const series = suited(config);
        const units = (host.meta(state.seriesId) || {}).units;
        const kinds = types.filter(t => accepts(t, units));
        const fields = state.result ? state.result.fields : [];
        const form = $('analysis-form');
        const sig = JSON.stringify([series, state.seriesId, kinds.map(k => k.type), state.type, fields]);
        if (form.dataset.sig !== sig) {
            form.dataset.sig = sig;
            C.clear(form);
            if (series.length > 1) {
                form.appendChild(fieldRow('series', 'Series', select(
                    series.map(id => ({ value: id, label: host.meta(id).name })), state.seriesId, 'Series',
                    v => { state.seriesId = v; load(); renderForm(); renderResult(); request(0); })));
            }
            if (kinds.length > 1) {
                form.appendChild(fieldRow('type', 'Analysis', select(
                    kinds.map(t => ({ value: t.type, label: t.label })), state.type, 'Analysis',
                    v => { state.type = v; load(); renderForm(); renderResult(); request(0); })));
            }
            fields.forEach(f => form.appendChild(fieldRow(f.name, f.label, control(f), f.help)));
        }
        const info = typeInfo(state.type);
        $('analysis-title').textContent = info.label;
        C.clear($('analysis-chip')).appendChild(icon(info.icon));
        fields.filter(f => f.kind === 'number').forEach(f => {
            const input = form.querySelector(`[data-field="${f.name}"] input`);
            const auto = (state.result.placeholders || {})[f.name];
            if (input) input.placeholder = auto !== undefined ? auto : f.placeholder || '';
        });
        form.querySelectorAll('.input').forEach(el => {
            const bad = !!state.error && state.error.field === el.closest('.field').dataset.field;
            el.classList.toggle('is-invalid', bad);
        });
        $('analysis-save').textContent = state.saved ? 'Save' : 'Add to chart';
        $('analysis-save').disabled = !state.result || !!state.error;
        $('analysis-remove').hidden = !state.saved;
    }

    function control(f) {
        const change = (v, delay) => {
            if (v === '' || v == null || v === f.default) delete state.params[f.name];
            else state.params[f.name] = v;
            request(delay);
        };
        if (f.kind === 'number') {
            const input = h('input.input', { type: 'number', step: 'any', inputmode: 'decimal', 'aria-label': f.label, min: f.min, max: f.max });
            input.value = state.params[f.name] !== undefined ? state.params[f.name] : '';
            input.addEventListener('input', () => change(input.value === '' ? '' : parseFloat(input.value), ASK_DELAY_MS));
            return h('div.field-inline', input, f.unit ? h('span.subtle', { text: f.unit }) : null);
        }
        // a saved choice that's no longer offered reads as the default, as on the server
        const saved = state.params[f.name];
        const value = f.options.some(o => o.value === saved) ? saved : f.default;
        return select(f.options, value, f.label, v => change(v, 0));
    }

    function renderResult() {
        const box = $('analysis-result');
        const r = state.result;
        if (!box.firstChild) {
            box.append(
                h('div.analysis-error.callout.bad#analysis-error', { hidden: true }),
                h('div.analysis-headline#analysis-headline', { 'aria-live': 'polite' }),
                h('div.analysis-stats#analysis-stats'),
                h('div.analysis-plot#analysis-plot'),
                h('div.analysis-under',
                    h('div.analysis-key#analysis-key'),
                    h('label.analysis-forecast#analysis-forecast-row', { hidden: true, title: 'Drawn on the chart when its range is long enough to see it move' },
                        'Forecast on the chart',
                        h('button.switch.switch-sm#analysis-forecast', { type: 'button', role: 'switch', 'aria-checked': 'true', onclick: () => { state.forecast = !state.forecast; syncForecast(); } }))),
                h('ul.analysis-notes#analysis-notes'));
        }
        const err = $('analysis-error');
        err.hidden = !state.error;
        if (state.error) C.clear(err).append(icon('alert-circle'), h('span', { text: state.error.error }));
        box.classList.toggle('is-loading', !r && !state.error);
        box.classList.toggle('is-empty', !r);
        C.morph($('analysis-headline'), r ? [toneIcon(r), h('span', { text: text(r.headline) })]
            : [h('span.subtle', { text: state.error ? 'No answer' : 'Working it out…' })]);
        C.morph($('analysis-stats'), ((r && r.stats) || []).map(s => h('div.analysis-stat',
            h('div.analysis-stat-label', { text: s.label }),
            h('div.analysis-stat-value.tnum', { text: text(s.value) }),
            h('div.analysis-stat-sub.tnum', { text: text(s.sub) }))));
        syncForecast();
        C.morph($('analysis-notes'), ((r && r.notes) || []).map(n => h('li', { text: text(n) })));
        drawPlot(r);
    }

    function syncForecast() {
        const r = state.result;
        $('analysis-forecast-row').hidden = !(r && r.chart && (r.chart.forecast || []).length > 1);
        $('analysis-forecast').setAttribute('aria-checked', String(state.forecast));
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
        if (!state || state.result !== r) return;
        const color = host.color(configOf(state.chartId), state.seriesId);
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
        if (has('fit')) traces.push(line(chart.fit, 1, { meta: silent, line: { width: 1.5, color: quiet, dash: 'dot' } }));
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
            if (!end) return;
            traces.push({ x: [new Date(m.t * 1000)], y: [end[1]], mode: 'markers', showlegend: false, meta: silent,
                marker: { size: 9, color, line: { width: 2, color: C.cssVar('--surface-solid') } } });
            // right of the line that comes down to it
            annotations.push({ x: new Date(m.t * 1000), y: end[1], xanchor: 'left', yanchor: 'bottom', xshift: 7, yshift: 3, showarrow: false,
                text: date(m.t), font: { size: 11.5, color: C.cssVar('--text') } });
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

    function save() {
        const config = configOf(state.chartId);
        const entry = { type: state.type, seriesId: state.seriesId, params: Object.assign({}, state.params) };
        if (!state.forecast) entry.forecast = false;
        results[key(entry)] = state.result;
        askedAt = askedAt || Date.now();
        const list = analysesOf(config).slice();
        const i = list.findIndex(a => same(a, entry));
        if (i < 0) list.push(entry);
        else list[i] = entry;
        C.closeModal('analysis-modal');
        store(config, list);
    }

    function remove() {
        const config = configOf(state.chartId);
        const gone = state.saved;
        C.closeModal('analysis-modal');
        store(config, analysesOf(config).filter(a => !same(a, gone)));
    }

    /** {configs(), meta(id), color(config, id), card(chartId), redraw(config), save()} from charts.js. */
    async function init(h_) {
        host = h_;
        try {
            types = (await C.fetchJSON('/api/timeseries/analyses')).analyses || [];
        } catch (e) {
            types = []; // no Analyze buttons; saved analyses still show
        }
    }

    window.Analysis = {
        init, open, refresh, syncStrip, forecastTraces,
        canAnalyze: (config) => suited(config).length > 0,
        text, // tests
    };
})();
