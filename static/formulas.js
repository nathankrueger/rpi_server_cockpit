/**
 * Formula series editor (Charts page): a series computed from other series,
 * e.g. "Inside − outside" = A − B. window.Formulas.open({id?, chartId?})
 * resolves with {series} after a save, {deleted: id} after a delete, or null.
 *
 * The server does the math (timeseries/derived.py): this dialog picks the
 * inputs, writes the formula and shows the server's 24-hour preview of it,
 * asked 300 ms after each change. Formula series are stored on the server,
 * so every device sees them, and read by id like any other series.
 */
(function () {
    'use strict';

    const C = window.Cockpit;
    const { h, icon } = C;
    const LETTERS = 'ABCDEFGH';
    const PREVIEW_DELAY_MS = 300;
    const TEMPLATES = [
        { expr: 'A - B', label: 'A − B', title: 'Difference' },
        { expr: 'A + B', label: 'A + B', title: 'Sum' },
        { expr: '(A + B) / 2', label: '(A + B) / 2', title: 'Average' },
        { expr: 'A / B', label: 'A ÷ B', title: 'Ratio' },
        { expr: 'abs(A - B)', label: '|A − B|', title: 'Size of the difference' },
        // every input the formula has (at least A and B)
        { expr: (ls) => `max(${ls.join(', ')})`, title: 'The highest of the inputs at each moment' },
        { expr: (ls) => `min(${ls.join(', ')})`, title: 'The lowest of the inputs at each moment' },
        { expr: '(A - 32) * 5 / 9', label: '°F → °C', title: 'Fahrenheit to Celsius' },
        { expr: 'deriv(A)', label: 'd/dt A', title: 'Rate of change of A, per hour' },
        { expr: 'deriv(A - B)', label: 'd/dt (A − B)', title: 'Rate of change of the difference, per hour' },
        { expr: 'deriv(A, 2, 120)', label: 'd²/dt² A', title: '2nd derivative of A (how fast its rate of change changes), per hour², over 2-hour windows' },
    ];
    const ORDINAL = ['', 'Rate of change of', '2nd derivative of', '3rd derivative of'];

    let series = [];          // stored series (not formulas), from /api/timeseries/list
    let byId = {};
    let state = null;         // the open editor
    let resolveOpen = null;
    let previewTimer = null;
    let previewSeq = 0;
    let wired = false;
    const $ = (id) => document.getElementById(id);

    const isFormula = (id) => typeof id === 'string' && id.startsWith('fx_');
    const pretty = (expr) => String(expr || '').replace(/\*\*/g, '^').replace(/\s*-\s*/g, ' − ').replace(/\*/g, '×').replace(/\//g, '÷')
        .replace(/\s+/g, ' ').replace(/\( /g, '(').replace(/ \)/g, ')').replace(/^ − /, '−').trim();

    function fmt(v) {
        if (v === null || v === undefined || !isFinite(v)) return '—';
        const a = Math.abs(v);
        return a >= 1000 ? v.toFixed(0) : a >= 100 ? v.toFixed(1) : a >= 1 ? v.toFixed(2) : v.toPrecision(3);
    }

    // ------------------------------------------------------------ open / close
    async function open(opts = {}) {
        if (resolveOpen) finish(null);
        const list = await C.fetchJSON('/api/timeseries/list', { cache: 'no-store' }, 15000);
        series = (list || []).filter(s => !isFormula(s.id));
        byId = {};
        (list || []).forEach(s => { byId[s.id] = s; });
        const existing = opts.id ? byId[opts.id] : null;
        state = {
            id: existing ? existing.id : null,
            chartId: opts.chartId || null,
            name: existing ? existing.name : '',
            nameEdited: !!existing,
            units: existing ? existing.units : '',
            unitsEdited: !!existing,
            expr: existing ? existing.derived.expr : 'A - B',
            inputs: existing ? Object.assign({}, existing.derived.inputs) : { A: (opts.seed || [])[0] || null, B: (opts.seed || [])[1] || null },
            hint: '',
            preview: null,
            error: null,
            saving: false,
        };
        wire();
        render();
        $('formula-title').textContent = existing ? 'Edit formula' : 'New formula';
        $('formula-save').textContent = existing ? 'Save' : 'Create';
        $('formula-delete').hidden = !existing;
        C.openModal('formula-modal');
        schedulePreview(0);
        return new Promise((resolve) => { resolveOpen = resolve; });
    }

    function finish(result) {
        const r = resolveOpen;
        resolveOpen = null;
        clearTimeout(previewTimer);
        if (C.isModalOpen('formula-modal')) {
            state = null;
            C.closeModal('formula-modal');
        }
        if (r) r(result);
    }

    function wire() {
        if (wired) return;
        wired = true;
        const modal = $('formula-modal');
        modal.addEventListener('modal:close', () => {
            closePickers();
            if (resolveOpen) { const r = resolveOpen; resolveOpen = null; r(null); }
        });
        modal.addEventListener('click', (e) => {
            if (!e.target.closest('.fx-pick')) closePickers();
        });
        $('formula-save').addEventListener('click', save);
        $('formula-delete').addEventListener('click', remove);
    }

    // ------------------------------------------------------------ render
    function usedLetters() {
        return LETTERS.split('').filter(l => l in state.inputs);
    }

    function render() {
        const body = $('formula-body');
        C.clear(body);

        // Inputs
        const rows = h('div.fx-inputs');
        usedLetters().forEach(letter => rows.appendChild(inputRow(letter)));
        const add = h('button.btn.btn-ghost.btn-sm.fx-add-input', { type: 'button', disabled: usedLetters().length >= LETTERS.length },
            icon('plus'), 'Add input');
        add.addEventListener('click', () => {
            const next = LETTERS.split('').find(l => !(l in state.inputs));
            if (!next) return;
            state.inputs[next] = null;
            render();
            const pick = body.querySelector(`.fx-input[data-letter="${next}"] .fx-pick-input`);
            if (pick) pick.focus();
        });
        body.appendChild(h('section.fx-section',
            h('div.fx-section-head', h('span.field-label', { text: 'Inputs' }),
                h('span.hint', { text: 'The series the formula reads, by letter.' })),
            rows, add));

        // Formula
        const expr = h('input.input.mono.fx-expr#formula-expr', {
            type: 'text', autocomplete: 'off', spellcheck: 'false', 'aria-label': 'Formula',
            placeholder: 'A - B', 'aria-describedby': 'formula-error',
        });
        expr.value = state.expr;
        expr.addEventListener('input', () => { state.expr = expr.value; schedulePreview(); });
        expr.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); save(); } });
        const all = usedLetters().length >= 2 ? usedLetters() : ['A', 'B'];
        const chips = h('div.fx-templates', { role: 'group', 'aria-label': 'Common formulas' },
            TEMPLATES.map(t => {
                const e = typeof t.expr === 'function' ? t.expr(all) : t.expr;
                return h('button.chip.fx-template', {
                    type: 'button', title: t.title, dataset: { expr: e },
                    onclick: () => applyTemplate(e),
                }, t.label || e);
            }));
        body.appendChild(h('section.fx-section',
            h('label.field-label', { for: 'formula-expr', text: 'Formula' }),
            h('div.fx-expr-row', h('span.fx-eq', { text: '=' }), expr),
            chips,
            h('div.fx-error#formula-error', { role: 'alert', hidden: !state.error, text: state.error || '' }),
            h('div.hint', { text: 'Letters are the inputs. + − × ÷ ^ and ( ), and abs, min, max, avg, round, sqrt, log, exp, clamp. '
                + 'Inputs are matched in time: each point is worked out wherever every input has a reading, in between readings by interpolation.' }),
            h('div.hint.fx-hint-deriv', { text: 'deriv(x) is how fast x changes, per hour, from a line fitted through 30 minutes of readings (longer for a sensor that moves in small steps, until it holds a few of them); '
                + 'deriv(x, 2) and deriv(x, 3) are the 2nd and 3rd derivatives, and they nest: deriv(A − B), deriv(deriv(A)). '
                + 'Those are noisier: a third number widens the window, in minutes, e.g. deriv(A, 2, 120).' })));

        // Preview
        body.appendChild(h('section.fx-section.fx-preview-section',
            h('div.fx-section-head', h('span.field-label', { text: 'Last 24 hours' })),
            h('div.fx-preview#formula-preview')));
        renderPreview();

        // Name + units
        const name = h('input.input.fx-name#formula-name', { type: 'text', maxlength: 64, autocomplete: 'off', placeholder: suggestedName() || 'Name on charts' });
        name.value = state.nameEdited ? state.name : '';
        name.addEventListener('input', () => { state.name = name.value; state.nameEdited = !!name.value.trim(); });
        const units = h('input.input.fx-units#formula-units', { type: 'text', maxlength: 24, autocomplete: 'off', placeholder: state.hint || 'none' });
        units.value = state.units;
        units.addEventListener('input', () => { state.units = units.value; state.unitsEdited = true; });
        body.appendChild(h('section.fx-section.fx-meta',
            h('div.field.fx-name-field', h('label', { for: 'formula-name', text: 'Name' }), name),
            h('div.field.fx-units-field', h('label', { for: 'formula-units', text: 'Units' }), units)));
    }

    function inputRow(letter) {
        const sid = state.inputs[letter];
        const meta = sid ? byId[sid] : null;
        const field = h('input.input.fx-pick-input', {
            type: 'text', autocomplete: 'off', spellcheck: 'false', placeholder: 'Search series…',
            'aria-label': `Series for ${letter}`, role: 'combobox', 'aria-expanded': 'false',
        });
        field.value = meta ? meta.name : (sid ? `${sid} (missing)` : '');
        const results = h('div.chart-search-results.fx-results', { hidden: true, role: 'listbox' });
        const pick = h('div.fx-pick', field, results);
        const showResults = () => {
            closePickers(pick);
            renderResults(field.value === (meta && meta.name) ? '' : field.value, letter, results);
            field.setAttribute('aria-expanded', 'true');
        };
        field.addEventListener('focus', () => { field.select(); showResults(); });
        field.addEventListener('input', showResults);
        field.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && !results.hidden) {
                e.stopPropagation();
                results.hidden = true;
                field.setAttribute('aria-expanded', 'false');
            } else if (e.key === 'Enter') {
                e.preventDefault();
                const first = results.querySelector('.search-result-item');
                if (first) first.click();
            }
        });
        field.addEventListener('blur', () => {
            setTimeout(() => {
                if (!pick.contains(document.activeElement) && state && state.inputs[letter] === sid) {
                    field.value = meta ? meta.name : (sid ? `${sid} (missing)` : '');
                }
            }, 150);
        });
        const remove = h('button.btn.btn-ghost.btn-icon.btn-sm.fx-remove-input', {
            type: 'button', title: `Remove ${letter}`, 'aria-label': `Remove input ${letter}`,
            disabled: usedLetters().length <= 1,
        }, icon('x'));
        remove.addEventListener('click', () => {
            delete state.inputs[letter];
            render();
            schedulePreview();
        });
        return h('div.fx-input', { dataset: { letter }, class: sid && !meta ? 'is-missing' : '' },
            h('span.fx-letter', { text: letter }),
            pick,
            h('span.fx-input-unit', { text: meta && meta.units ? meta.units : '' }),
            remove);
    }

    function renderResults(query, letter, box) {
        const words = query.toLowerCase().trim().split(/\s+/).filter(Boolean);
        let list = series;
        if (words.length) {
            list = list.filter(s => {
                const text = [s.name, s.category, ...(s.tags || []), s.units].join(' ').toLowerCase();
                return words.every(w => text.includes(w));
            });
        }
        list = list.slice().sort((a, b) => (a.category || '').localeCompare(b.category || '') || a.name.localeCompare(b.name));
        C.clear(box);
        if (!list.length) {
            box.appendChild(h('div.no-results', { text: 'No matching series' }));
        }
        list.slice(0, 200).forEach(s => {
            const chosen = state.inputs[letter] === s.id;
            const item = h('div.search-result-item', { role: 'option', 'aria-selected': chosen ? 'true' : 'false' },
                h('div.result-name', { text: s.name }),
                h('div.result-meta', h('span.result-category', { text: s.category || '' }), h('span.result-unit', { text: s.units || '' })));
            if (chosen) item.appendChild(icon('check', 'result-check'));
            item.addEventListener('mousedown', (e) => e.preventDefault()); // keep the field's focus until the click lands
            item.addEventListener('click', () => {
                state.inputs[letter] = s.id;
                closePickers();
                render();
                schedulePreview(0);
                // on to the next empty input, or the formula once they're all picked
                const empty = usedLetters().find(l => !state.inputs[l]);
                const target = empty ? $('formula-body').querySelector(`.fx-input[data-letter="${empty}"] .fx-pick-input`) : $('formula-expr');
                if (target) target.focus();
            });
            box.appendChild(item);
        });
        box.hidden = false;
    }

    function closePickers(except) {
        document.querySelectorAll('#formula-modal .fx-pick').forEach(p => {
            if (p === except) return;
            const r = p.querySelector('.fx-results');
            if (r) r.hidden = true;
            const f = p.querySelector('.fx-pick-input');
            if (f) f.setAttribute('aria-expanded', 'false');
        });
    }

    function applyTemplate(expr) {
        const needs = LETTERS.split('').filter(l => new RegExp(`\\b${l}\\b`).test(expr));
        needs.forEach(l => { if (!(l in state.inputs)) state.inputs[l] = null; });
        // a one-input template drops empty extra inputs
        usedLetters().forEach(l => { if (!needs.includes(l) && !state.inputs[l]) delete state.inputs[l]; });
        state.expr = expr;
        render();
        schedulePreview(0);
        const empty = usedLetters().find(l => !state.inputs[l]);
        const target = empty ? $('formula-body').querySelector(`.fx-input[data-letter="${empty}"] .fx-pick-input`) : $('formula-expr');
        if (target) target.focus();
    }

    function suggestedName() {
        const names = {};
        usedLetters().forEach(l => { const m = byId[state.inputs[l]]; if (m) names[l] = m.name; });
        const named = nameFor((state.expr || '').replace(/\s+/g, '').replace(/−/g, '-'), names);
        return (named || (state.expr ? `= ${pretty(state.expr)}` : '')).slice(0, 64);
    }

    // A name for the formulas the templates make, from the inputs' names;
    // derivatives of them too ("Rate of change of Inside − Outside").
    function nameFor(expr, names) {
        if (/^[A-H]$/.test(expr)) return names[expr] || '';
        if (names.A && names.B && expr === 'A-B') return `${names.A} − ${names.B}`;
        if (names.A && names.B && expr === 'A+B') return `${names.A} + ${names.B}`;
        if (names.A && names.B && expr === '(A+B)/2') return `Average of ${names.A} and ${names.B}`;
        if (names.A && names.B && expr === 'A/B') return `${names.A} ÷ ${names.B}`;
        if (names.A && expr === '(A-32)*5/9') return `${names.A} (°C)`;
        const ext = expr.match(/^(max|min)\(([A-H](?:,[A-H])+)\)$/);
        if (ext) {
            const list = ext[2].split(',').map(l => names[l]);
            if (list.every(Boolean)) {
                const joined = list.length === 2 ? list.join(' and ') : `${list.slice(0, -1).join(', ')} and ${list[list.length - 1]}`;
                return `${ext[1] === 'max' ? 'Highest' : 'Lowest'} of ${joined}`;
            }
        }
        let order = 0;
        let m;
        // deriv(x), deriv(x, n), deriv(x, n, minutes), nested: count the orders
        while ((m = expr.match(/^deriv\((.+?)(?:,([123]))?(?:,\d+(?:\.\d+)?)?\)$/))) {
            order += +(m[2] || 1);
            expr = m[1];
        }
        if (!order || order > 3) return '';
        const inner = nameFor(expr, names);
        return inner ? `${ORDINAL[order]} ${inner}` : '';
    }

    // ------------------------------------------------------------ preview
    function draft() {
        const inputs = {};
        usedLetters().forEach(l => { inputs[l] = state.inputs[l]; });
        return { name: (state.nameEdited && state.name.trim()) || suggestedName() || 'Formula', units: state.units.trim(), expr: state.expr, inputs };
    }

    function schedulePreview(delay = PREVIEW_DELAY_MS) {
        clearTimeout(previewTimer);
        previewTimer = setTimeout(runPreview, delay);
    }

    async function runPreview() {
        if (!state) return;
        const seq = ++previewSeq;
        const d = draft();
        const missing = usedLetters().filter(l => !state.inputs[l]);
        if (missing.length) {
            state.preview = { idle: `Pick a series for ${missing.join(' and ')}.` };
            state.error = null;
            renderPreview();
            updateNamePlaceholder();
            return;
        }
        state.preview = Object.assign({}, state.preview, { loading: true });
        renderPreview();
        try {
            const res = await C.postJSON('/api/timeseries/derived/preview', { expr: d.expr, inputs: d.inputs, hours: 24 }, 30000);
            if (seq !== previewSeq || !state) return;
            state.error = null;
            state.preview = res;
            state.hint = res.units_hint || '';
            if (!state.unitsEdited) state.units = state.hint;
        } catch (e) {
            if (seq !== previewSeq || !state) return;
            state.error = e.message;
            state.preview = { failed: true };
        }
        renderPreview();
        updateNamePlaceholder();
    }

    function updateNamePlaceholder() {
        const name = $('formula-name');
        if (name) name.placeholder = suggestedName() || 'Name on charts';
        const units = $('formula-units');
        if (units) {
            units.placeholder = state.hint || 'none';
            if (!state.unitsEdited && units.value !== state.units) units.value = state.units;
        }
    }

    function renderPreview() {
        const box = $('formula-preview');
        const err = $('formula-error');
        if (!box || !state) return;
        if (err) {
            err.hidden = !state.error;
            err.textContent = state.error || '';
        }
        const expr = $('formula-expr');
        if (expr) expr.classList.toggle('is-invalid', !!state.error);
        const p = state.preview || {};
        box.classList.toggle('is-loading', !!p.loading);
        C.clear(box);
        if (p.idle) {
            box.appendChild(h('div.fx-preview-empty', { text: p.idle }));
            return;
        }
        if (p.failed) {
            box.appendChild(h('div.fx-preview-empty', { text: 'Fix the formula to see it here.' }));
            return;
        }
        if (!p.points) {
            box.appendChild(h('div.fx-preview-empty', { text: 'Working it out…' }));
            return;
        }
        if (!p.points.length) {
            box.appendChild(h('div.fx-preview-empty', { text: 'No time in the last 24 hours when every input has a reading.' }));
            return;
        }
        const units = (state.units || '').trim();
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('class', 'sparkline fx-spark');
        C.sparkline(svg, p.points.map(pt => pt.value), { height: 48 });
        const ago = p.latest ? C.formatAgo(p.latest.timestamp * 1000) : '';
        box.append(
            h('div.fx-now',
                h('span.fx-now-val.tnum', { text: fmt(p.latest && p.latest.value) }),
                units ? h('span.fx-now-unit', { text: units }) : null,
                h('span.fx-now-when', { text: ago })),
            svg,
            h('div.fx-range.tnum',
                h('span', { text: `Low ${fmt(p.min)}` }),
                h('span', { text: `High ${fmt(p.max)}` }),
                h('span.subtle', { text: `${p.count.toLocaleString()} points` })));
    }

    // ------------------------------------------------------------ save / delete
    async function save() {
        if (!state || state.saving) return;
        const d = draft();
        const btn = $('formula-save');
        state.saving = true;
        btn.disabled = true;
        try {
            const res = state.id
                ? await C.fetchJSON(`/api/timeseries/derived/${encodeURIComponent(state.id)}`, {
                    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(d) }, 15000)
                : await C.postJSON('/api/timeseries/derived', d, 15000);
            const chartId = state.chartId;
            C.toast(`${state.id ? 'Saved' : 'Created'} “${res.series.name}”`, 'success');
            finish({ series: res.series, chartId });
        } catch (e) {
            if (!state) return;
            state.error = e.message;
            renderPreview();
            const field = e.body && e.body.field;
            const target = field === 'name' ? $('formula-name') : field === 'units' ? $('formula-units') : field === 'inputs' ? null : $('formula-expr');
            if (target) target.focus();
        } finally {
            if (state) state.saving = false;
            btn.disabled = false;
        }
    }

    async function remove() {
        if (!state || !state.id) return;
        const id = state.id;
        const name = (byId[id] && byId[id].name) || id;
        const ok = await C.confirm({ title: `Delete “${name}”?`, body: 'Charts and alerts that show it will say it’s missing. Its inputs and their data stay.', confirmLabel: 'Delete', tone: 'bad' });
        if (!ok) return;
        try {
            await C.fetchJSON(`/api/timeseries/derived/${encodeURIComponent(id)}`, { method: 'DELETE' }, 15000);
            C.toast(`Deleted “${name}”`, 'success');
            finish({ deleted: id });
        } catch (e) {
            C.toast(`Couldn’t delete it: ${e.message}`, 'error');
        }
    }

    window.Formulas = { open, isFormula, pretty };
})();
