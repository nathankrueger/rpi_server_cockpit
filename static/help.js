/* The help pages' charts: small line charts drawn at the size they're shown,
   from the data the server worked out (#help-data, timeseries/predict_help.py),
   with a crosshair and the numbers under it in the line below. Colors are
   classes in help.css, so they follow the theme by themselves. */
(() => {
    'use strict';
    const $ = id => document.getElementById(id);
    const NS = 'http://www.w3.org/2000/svg';
    const data = JSON.parse($('help-data').textContent);
    const PAD = { l: 30, r: 6, t: 18, b: 20 };
    const HINT = 'Point at the chart, or tap it, for the numbers at that hour.';
    const day = h => Math.floor(h / 24) + 1;
    const clock = h => new Date(2000, 0, 1, ((h % 24) + 24) % 24).toLocaleTimeString([], { hour: 'numeric' });
    const deg = v => `${v.toFixed(1)}\u00a0°F`;

    function el(tag, attrs, parent, text) {
        const e = document.createElementNS(NS, tag);
        for (const k in attrs) e.setAttribute(k, attrs[k]);
        if (text !== undefined) e.textContent = text;
        if (parent) parent.appendChild(e);
        return e;
    }

    /** Draws spec() into box, again at every new size. spec: {x: [from, to],
     *  y: [lo, hi], step, ticks: [[x, label]], layers: [...]}. Returns
     *  {draw, cross(x|null)}. */
    function chart(box, spec, onPoint) {
        let sx, crossAt = null, cross, xs;

        function draw() {
            const w = box.clientWidth, h = box.clientHeight;
            if (!w || !h) return;
            const s = spec();
            xs = s.x;
            sx = x => PAD.l + (x - s.x[0]) / (s.x[1] - s.x[0]) * (w - PAD.l - PAD.r);
            const sy = v => PAD.t + (s.y[1] - v) / (s.y[1] - s.y[0]) * (h - PAD.t - PAD.b);
            const svg = el('svg', { viewBox: `0 0 ${w} ${h}`, role: 'img', 'aria-label': box.getAttribute('aria-label') || s.label || '' });
            const line = (vals, x0 = 0, every = 1) => {
                let d = '', pen = 'M';
                vals.forEach((v, i) => {
                    if (v === null || v === undefined) { pen = 'M'; return; }
                    d += `${pen}${sx(x0 + i * every).toFixed(1)} ${sy(v).toFixed(1)}`;
                    pen = 'L';
                });
                return d;
            };
            for (let v = Math.ceil(s.y[0] / s.step) * s.step; v <= s.y[1]; v += s.step) {
                el('line', { class: 'grid', x1: PAD.l, x2: w - PAD.r, y1: sy(v), y2: sy(v) }, svg);
                el('text', { x: PAD.l - 6, y: sy(v) + 4, 'text-anchor': 'end' }, svg, `${v}°`);
            }
            for (const [x, label] of s.ticks) {
                const at = sx(x);
                el('text', { x: at, y: h - 4, 'text-anchor': at < PAD.l + 12 ? 'start' : at > w - 30 ? 'end' : 'middle' }, svg, label);
            }
            for (const l of s.layers) {
                if (l.shade) {
                    const [a, b] = [sx(l.shade[0]), sx(l.shade[1])];
                    const wide = Math.max(b - a, 6);
                    el('rect', { class: 'shade', x: (a + b - wide) / 2, width: wide, y: PAD.t, height: h - PAD.t - PAD.b }, svg);
                    if (l.tag) el('text', { class: 'tag', x: (a + b) / 2, y: 12, 'text-anchor': 'middle' }, svg, l.tag);
                } else if (l.limit !== undefined) {
                    el('rect', { class: 'limit', x: PAD.l, width: w - PAD.l - PAD.r, y: sy(l.limit), height: sy(-l.limit) - sy(l.limit) }, svg);
                } else if (l.band) {
                    const up = l.band.map(p => `${sx(p[0]).toFixed(1)} ${sy(p[2]).toFixed(1)}`);
                    const down = l.band.map(p => `${sx(p[0]).toFixed(1)} ${sy(p[1]).toFixed(1)}`).reverse();
                    el('path', { class: 'band', d: `M${up.concat(down).join('L')}Z` }, svg);
                } else if (l.level !== undefined) {
                    el('line', { class: 'alert', x1: PAD.l, x2: w - PAD.r, y1: sy(l.level), y2: sy(l.level) }, svg);
                    el('text', { class: 'tag', x: PAD.l + 4, y: sy(l.level) + 14 }, svg, l.tag);
                } else if (l.mark !== undefined) {
                    el('line', { class: 'mark', x1: sx(l.mark), x2: sx(l.mark), y1: PAD.t, y2: h - PAD.b }, svg);
                    el('text', { class: 'tag', x: sx(l.mark) + (l.left ? -5 : 5), y: l.row ? PAD.t + 14 : 12, 'text-anchor': l.left ? 'end' : 'start' }, svg, l.tag);
                } else if (l.dots) {
                    l.dots.forEach(([x, v]) => el('circle', { class: 'dot', cx: sx(x), cy: sy(v), r: 2.6 }, svg));
                } else {
                    el('path', { class: `l ${l.cls}`, d: line(l.line, l.x0, l.every) }, svg);
                }
            }
            cross = el('line', { class: 'cross', y1: PAD.t, y2: h - PAD.b }, svg);
            box.replaceChildren(svg);
            place(crossAt);
        }

        function place(x) {
            crossAt = x;
            if (!cross) return;
            cross.style.visibility = x === null ? 'hidden' : 'visible';
            if (x !== null) { cross.setAttribute('x1', sx(x)); cross.setAttribute('x2', sx(x)); }
        }

        if (onPoint) {
            const at = e => {
                const r = box.getBoundingClientRect();
                const x = xs[0] + (e.clientX - r.left - PAD.l) / (r.width - PAD.l - PAD.r) * (xs[1] - xs[0]);
                onPoint(Math.round(Math.min(xs[1], Math.max(xs[0], x))));
            };
            box.addEventListener('pointermove', at);
            box.addEventListener('pointerdown', at);
            box.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse') onPoint(null); });
        }
        new ResizeObserver(draw).observe(box);
        draw();
        return { draw, cross: place };
    }

    /** The charts of one figure: they share the crosshair and the line under them. */
    function figure(names, specs, says, text) {
        const out = says && $(says);
        const all = [];
        const point = x => {
            all.forEach(c => c.cross(x));
            out.classList.toggle('is-hint', x === null);
            out.textContent = x === null ? HINT : text(x);
        };
        names.forEach((n, i) => all.push(chart(document.querySelector(`[data-chart="${n}"]`), specs[i], out && text ? point : null)));
        if (out && text) point(null);
        return all;
    }

    const days = (n, every) => Array.from({ length: Math.floor(n / every) + 1 }, (_, i) => [i * every * 24, i ? `day ${i * every}` : 'start']);

    /* ---- weather kept, the open door left out ---- */
    {
        const f = data.filter;
        const n = f.read.length;
        const out = new Set(f.left_out);
        const shades = tags => [{ shade: f.snap, tag: tags && 'Cold snap: kept' }, { shade: f.door, tag: tags && 'Door open: left out' }];
        figure(['filter', 'filter-miss'], [
            () => ({
                label: 'The room, the outside and what the weather explains over three weeks',
                x: [0, n], y: [-5, 50], step: 20, ticks: days(21, 7),
                layers: [...shades(true), { line: f.outside, cls: 'outside' },
                    { line: f.read.map((v, i) => out.has(i) ? null : v), cls: 'room' },
                    { line: f.model, cls: 'model' },
                    { dots: f.left_out.map(i => [i, f.read[i]]) }],
            }),
            () => ({
                label: 'How far each hour is from what the weather explains',
                x: [0, n], y: [-7, 3], step: 2, ticks: days(21, 7),
                layers: [...shades(false), { limit: f.limit }, { line: f.diff, cls: 'miss' }, { dots: f.left_out.map(i => [i, f.diff[i]]) }],
            }),
        ], 'filter-says', x => {
            const i = Math.min(x, n - 1);
            return `Day ${day(i)}, ${clock(i)}: outside ${deg(f.outside[i])}, the room ${deg(f.read[i])}, ` +
                `${deg(Math.abs(f.diff[i]))} off (the limit is ${deg(f.limit)}): ${out.has(i) ? 'left out' : 'kept'}`;
        });
    }

    /* ---- a heater turned up ---- */
    {
        const c = data.change;
        const n = c.read.length;
        const all = c.read.concat(c.model);
        const y = [Math.floor(Math.min(...all) / 5) * 5, Math.ceil(Math.max(...all) / 5) * 5];
        figure(['change'], [() => ({
            label: 'The room over a month, with a heater turned up on day 12',
            x: [0, n], y, step: 5, ticks: days(30, 10),
            layers: [{ shade: [c.cut, n] }, { mark: c.turned, tag: 'Heater turned up', left: true }, { mark: c.cut, tag: 'Learns from here' },
                { line: c.model, cls: 'model' }, { line: c.read, cls: 'room' }],
        })], 'change-says', x => {
            const i = Math.min(x, n - 1);
            return `Day ${day(i)}, ${clock(i)}: the room ${deg(c.read[i])}, as learned ${deg(c.model[i])}, ${deg(Math.abs(c.read[i] - c.model[i]))} apart` +
                (i < c.cut ? ' (not learned from)' : '');
        });
    }

    /* ---- 51 runs, the range, an alert ---- */
    {
        const s = data.sure;
        const back = s.read.length, n = s.centre.length;
        const every = s.runs.flat().concat(s.read, s.alert);
        const y = [Math.floor(Math.min(...every) / 5) * 5, Math.ceil(Math.max(...every) / 5) * 5];
        figure(['sure'], [() => ({
            label: 'The prediction, its 51 runs and likely range against an alert',
            x: [-back, n], y, step: 5, ticks: [[0, 'now'], [120, 'day 5'], [240, 'day 10'], [360, 'day 15']],
            layers: [{ band: [[0, s.read[back - 1], s.read[back - 1]], ...s.band] }, ...s.runs.map(r => ({ line: r, x0: 1, every: s.runs_every, cls: 'runs' })),
                { level: s.alert, tag: `Alert below ${s.alert} °F` }, { mark: 0, tag: '' },
                { line: s.read, x0: 1 - back, cls: 'room' }, { line: [s.read[back - 1], ...s.centre], cls: 'ahead' }],
        })], 'sure-says', x => {
            if (x <= 0) return `${-x} hours ago: the room read ${deg(s.read[Math.max(0, back - 1 + x)])}`;
            const b = s.band.reduce((a, p) => Math.abs(p[0] - x) < Math.abs(a[0] - x) ? p : a);
            const at = s.runs.map(r => r[Math.min(r.length - 1, Math.round((x - 1) / s.runs_every))]);
            return `${x < 48 ? `${x} hours` : `${(x / 24).toFixed(1)} days`} ahead: ${deg(s.centre[x - 1])}, likely ${b[1].toFixed(1)} to ${deg(b[2])}; ` +
                `${at.filter(v => v < s.alert).length} of 51 runs below the alert then`;
        });
    }

    /* ---- a room to play with: the same equations as timeseries/thermal.py response() ---- */
    {
        const outside = data.try;
        const shown = 240, from = outside.length - shown;
        const tau = $('try-tau'), gain = $('try-gain'), heat = $('try-heat');
        const buttons = [...$('try-presets').querySelectorAll('button')];
        const hours = () => Math.pow(96, tau.value / 100);
        const room = () => {
            const a = Math.exp(-1 / hours());
            let s = outside[0];
            return outside.map(x => { s = a * s + (1 - a) * x; return s * gain.value / 100 + +heat.value; }).slice(from);
        };
        const [c] = figure(['try'], [() => {
            const y = room(), all = y.concat(outside.slice(from));
            return {
                label: 'The outside over ten days, and a room that follows it',
                x: [0, shown], y: [Math.floor(Math.min(...all, 0) / 20) * 20, Math.ceil(Math.max(...all, 60) / 20) * 20], step: 20, ticks: days(10, 5),
                layers: [{ line: outside.slice(from), cls: 'outside' }, { line: y, cls: 'room' }],
            };
        }]);
        const show = () => {
            const t = hours(), w = 2 * Math.PI / 24;
            const daily = gain.value / Math.sqrt(1 + (w * t) ** 2), late = Math.atan(w * t) / w;
            const span = h => h < 48 ? `${Math.round(h)} hour${Math.round(h) === 1 ? '' : 's'}` : `${Math.round(h / 24)} days`;
            $('try-tau-out').textContent = `τ = ${t < 10 ? t.toFixed(1) : Math.round(t)} h`;
            $('try-gain-out').textContent = `${gain.value}%`;
            $('try-heat-out').textContent = `${heat.value} °F`;
            $('try-says').textContent = `A day’s swing outside arrives at ${daily < 10 ? daily.toFixed(1) : Math.round(daily)}% of its size, ${late.toFixed(1)} hours late. ` +
                `A change that lasts gets ${gain.value}% through, nearly all of it within ${span(3 * t)}.`;
            [tau, gain, heat].forEach(i => i.style.setProperty('--fill', `${(i.value - i.min) / (i.max - i.min) * 100}%`));
            buttons.forEach(b => b.setAttribute('aria-pressed', String(b.dataset.at === [tau.value, gain.value, heat.value].join())));
            c.draw();
        };
        buttons.forEach(b => {
            const at = [Math.round(100 * Math.log(b.dataset.tau) / Math.log(96)), b.dataset.gain, b.dataset.heat];
            b.dataset.at = at.join();
            b.addEventListener('click', () => { [tau.value, gain.value, heat.value] = at; show(); });
        });
        [tau, gain, heat].forEach(i => i.addEventListener('input', show));
        buttons[1].click();
    }

    /* ---- where the reader is, in the list of sections ---- */
    {
        const links = [...document.querySelectorAll('.help-toc a')];
        const sections = links.map(a => document.querySelector(a.getAttribute('href')));
        const mark = () => {
            const end = window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4;
            let k = 0;
            sections.forEach((s, i) => { if (s.getBoundingClientRect().top < window.innerHeight * 0.35) k = i; });
            if (end) k = links.length - 1;
            links.forEach((a, i) => { if (i === k) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current'); });
        };
        window.addEventListener('scroll', mark, { passive: true });
        window.addEventListener('resize', mark);
        mark();
    }
})();
