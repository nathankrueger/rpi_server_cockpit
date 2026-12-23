/**
 * Chart readout (window.ChartReadout): the crosshair, a dot on each series and
 * a small value card shown when you point at a Plotly chart (Charts page,
 * Monitor's markets chart). It replaces Plotly's own hover label, which on a
 * phone was as big as the chart and, once a tap raised it, never went away:
 * a touch has no mouseout, so nothing ever told Plotly to take it down.
 *
 * Mouse: follows the pointer over the plot area, gone when it leaves or a
 * zoom drag starts. Touch (pointer events, so the browser can still scroll):
 *   - tap: shows the values there; tap the same spot again to dismiss
 *   - drag sideways, or press and hold then drag: scrubs
 *   - swipe up/down: scrolls the page, as anywhere else
 *   - lifting the finger leaves it up for LINGER_MS, then it fades; a tap
 *     elsewhere, a scroll or Escape dismisses it sooner.
 * On a touch-first device the page draws its charts with `dragmode: false`
 * (ChartReadout.touchFirst): Plotly's own touch handling cancels touchstart
 * in zoom mode, which made a swipe that started on a chart unable to scroll
 * the page.
 *
 * The page calls attach(gd, opts) after every draw (idempotent). It reads
 * Plotly's calcdata and axes (`_fullLayout.xaxis.p2c/c2p`, `_offset`,
 * `_length`): internals, but stable within the vendored 2.x bundle.
 *   opts.formatX({x, index, input, spanMs}) -> {title, sub}
 *   opts.formatValue(y, input) -> {text, unit, tone: 'up'|'down'|undefined}
 *   opts.colorOf(y, input) -> '#rrggbb' for the value's dot and swatch, or null (the line's color)
 * `input` is the trace object the page passed to Plotly (gd.data[i]). A trace
 * with `meta: {readout: false}` (a band's edges, a fitted line) isn't read out;
 * one with `meta: {readout: 'near'}` (a forecast) is listed only where it has a
 * point, instead of as "—".
 */
(function () {
    'use strict';

    const LONG_PRESS_MS = 260;   // hold this long without moving and a drag scrubs in any direction
    const SLOP = 8;              // px a touch may wander and still count as a tap
    const LINGER_MS = 3500;      // a touch readout stays up this long after the finger lifts
    const GLIDE_MS = 220;        // a tap that moves a showing readout slides it there
    const MATCH_PX = 18;         // a series with no point this close to the crosshair shows "—"
    const TAP_TOGGLE_PX = 16;    // a tap this close to the showing crosshair dismisses it
    const EDGE = 2;              // the card keeps this far inside the chart (which has padding of its own)
    const COMPACT_W = 520;       // charts narrower than this get the compact card

    const coarse = window.matchMedia ? window.matchMedia('(pointer: coarse)') : null;
    const touchFirst = !!(coarse && coarse.matches);

    const states = new WeakMap();
    let active = null; // the state whose readout is up: one at a time, page-wide

    // ------------------------------------------------------------ formatting
    function formatTime(date, spanMs) {
        const o = spanMs > 2 * 86400e3
            ? { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }
            : { weekday: 'short', hour: 'numeric', minute: '2-digit' };
        if (spanMs < 30 * 60e3) o.second = '2-digit';
        return date.toLocaleString([], o);
    }

    function formatAgo(date) {
        const s = (Date.now() - date.getTime()) / 1000;
        if (s < -60) return '';
        if (s < 45) return 'now';
        if (s < 3600) return `${Math.max(1, Math.round(s / 60))}m ago`;
        if (s < 2 * 86400) return `${Math.floor(s / 3600)}h ago`;
        return `${Math.floor(s / 86400)}d ago`;
    }

    function defaultX(info) {
        const v = info.x;
        if (v instanceof Date && !isNaN(v)) return { title: formatTime(v, info.spanMs), sub: formatAgo(v) };
        return { title: v == null ? '' : String(v), sub: '' };
    }

    function defaultValue(y, input) {
        return { text: y.toFixed(2), unit: (input && input.meta && input.meta.units) || '' };
    }

    /**
     * Series names without the words every one of them shares, leading or
     * trailing ("Camper Interior Temperature", "Shop Temperature" -> "Camper
     * Interior", "Shop"): on a phone-sized card the shared words only push
     * the part that tells series apart into an ellipsis. Each keeps at least
     * one word, and nothing changes if a name would end up shorter than 3
     * characters ("Temp 1", "Temp 2" stay as they are).
     */
    function shortNames(names) {
        if (names.length < 2) return names;
        const words = names.map(n => String(n).trim().split(/\s+/));
        const min = Math.min(...words.map(w => w.length));
        const same = (i, fromEnd) => words.every(w =>
            w[fromEnd ? w.length - 1 - i : i].toLowerCase() === words[0][fromEnd ? words[0].length - 1 - i : i].toLowerCase());
        let head = 0;
        while (head < min - 1 && same(head, false)) head++;
        let tail = 0;
        while (tail < min - 1 - head && same(tail, true)) tail++;
        if (!head && !tail) return names;
        const short = words.map(w => w.slice(head, w.length - tail).join(' '));
        return short.every(n => n.length >= 3) ? short : names;
    }

    function softColor(color) {
        const m = /^#([0-9a-f]{6})$/i.exec(color || '');
        if (!m) return 'transparent';
        const n = parseInt(m[1], 16);
        return `rgba(${n >> 16}, ${(n >> 8) & 255}, ${n & 255}, 0.24)`;
    }

    // --------------------------------------------------------------- geometry
    function geometry(s) {
        const gd = s.gd;
        const fl = gd._fullLayout;
        const container = gd.querySelector('.svg-container');
        if (!fl || !gd.calcdata || !container) return null;
        const xa = fl.xaxis;
        const ya = fl.yaxis;
        if (!xa || !ya || !(xa._length > 0) || !(ya._length > 0) || !xa.p2c || !xa.c2p || !ya.c2p) return null;
        return {
            container, xa, ya,
            width: fl.width, height: fl.height,
            L: xa._offset, R: xa._offset + xa._length,
            T: ya._offset, B: ya._offset + ya._length,
        };
    }

    function localPoint(geo, e) {
        const r = geo.container.getBoundingClientRect();
        return { x: e.clientX - r.left, y: e.clientY - r.top };
    }

    function inPlot(geo, p) {
        return p.x >= geo.L - 2 && p.x <= geo.R + 2 && p.y >= geo.T - 2 && p.y <= geo.B + 2;
    }

    /** Index of the point in calcdata `cd` whose x is nearest `c` (x sorted ascending), or -1. */
    function nearest(cd, c) {
        let lo = 0;
        let hi = cd.length - 1;
        if (hi < 0) return -1;
        while (lo < hi) {
            const mid = (lo + hi) >> 1;
            if (cd[mid].x < c) lo = mid + 1;
            else hi = mid;
        }
        let best = -1;
        let bestD = Infinity;
        for (let j = Math.max(0, lo - 1); j <= Math.min(cd.length - 1, lo + 1); j++) {
            const x = cd[j].x;
            if (typeof x !== 'number' || typeof cd[j].y !== 'number') continue;
            const d = Math.abs(x - c);
            if (d < bestD) { bestD = d; best = j; }
        }
        return best;
    }

    /**
     * What the crosshair shows at local x `px`: it snaps to the nearest point
     * of any visible series; each series then reports its own point nearest
     * that one (or none, past MATCH_PX).
     */
    function pick(s, geo, px) {
        const { xa, ya } = geo;
        const c = xa.p2c(Math.min(Math.max(px, geo.L), geo.R) - geo.L);
        const series = [];
        let snap = null;
        (s.gd.calcdata || []).forEach(cd => {
            const trace = cd && cd[0] && cd[0].trace;
            if (!trace || trace.visible !== true || (trace.meta && trace.meta.readout === false)) return;
            const entry = { cd, trace, input: (s.gd.data || [])[trace.index] || trace };
            series.push(entry);
            const j = nearest(cd, c);
            if (j < 0) return;
            const x = geo.L + xa.c2p(cd[j].x);
            const d = Math.abs(x - px);
            if (!snap || d < snap.d) snap = { entry, j, x, d };
        });
        if (!snap) return null;
        const snapC = snap.entry.cd[snap.j].x;
        const rows = series.map(entry => {
            const j = entry === snap.entry ? snap.j : nearest(entry.cd, snapC);
            const x = j < 0 ? NaN : geo.L + xa.c2p(entry.cd[j].x);
            const hit = j >= 0 && Math.abs(x - snap.x) <= MATCH_PX;
            const y = hit ? entry.cd[j].y : null;
            return {
                name: entry.trace.name || '',
                color: (entry.trace.line && entry.trace.line.color) || '#888888',
                input: entry.input,
                y,
                x,
                py: hit ? geo.T + ya.c2p(y) : null,
            };
        }).filter(r => r.y != null || !(r.input.meta && r.input.meta.readout === 'near'));
        const input = snap.entry.input;
        return {
            x: snap.x,
            rows,
            info: {
                x: input && input.x ? input.x[snap.j] : snapC,
                index: snap.j,
                input,
                spanMs: Math.abs(xa.p2c(xa._length) - xa.p2c(0)),
            },
        };
    }

    // ------------------------------------------------------------------- DOM
    function el(tag, cls) {
        const node = document.createElement(tag);
        if (cls) node.className = cls;
        return node;
    }

    function setText(node, text) {
        if (node.textContent !== text) node.textContent = text;
    }

    // The layer is the chart div's own child laid over Plotly's figure, not
    // inside it: Plotly's stylesheet resets padding, margin and font-family on
    // every div under .plotly.
    function ensureLayer(s) {
        if (s.layer && s.layer.parentNode === s.gd) return;
        const layer = el('div', 'chart-readout');
        layer.setAttribute('aria-hidden', 'true');
        s.line = layer.appendChild(el('div', 'chart-readout-line'));
        s.dotsEl = layer.appendChild(el('div', 'chart-readout-dots'));
        s.card = layer.appendChild(el('div', 'chart-readout-card'));
        const head = s.card.appendChild(el('div', 'chart-readout-head'));
        s.timeEl = head.appendChild(el('span', 'chart-readout-time'));
        s.subEl = head.appendChild(el('span', 'chart-readout-sub'));
        s.rowsEl = s.card.appendChild(el('div', 'chart-readout-rows'));
        s.rowSig = null;
        s.layerBox = '';
        s.layer = layer;
        s.gd.appendChild(layer);
    }

    /** Rebuild the card's rows and the dots only when the series (names, colors) change. */
    function syncRows(s, rows, compact) {
        const sig = (compact ? 'c' : '') + rows.map(r => `${r.name}\u0000${r.color}`).join('\u0001');
        if (sig === s.rowSig) return;
        s.rowSig = sig;
        const names = compact ? shortNames(rows.map(r => r.name)) : rows.map(r => r.name);
        s.rowsEl.textContent = '';
        s.dotsEl.textContent = '';
        s.rowEls = rows.map((r, i) => {
            const row = el('div', 'chart-readout-row');
            const swatch = row.appendChild(el('span', 'chart-readout-swatch'));
            const name = row.appendChild(el('span', 'chart-readout-name'));
            const val = row.appendChild(el('span', 'chart-readout-val'));
            const num = val.appendChild(document.createTextNode(''));
            const unit = val.appendChild(el('span', 'chart-readout-unit'));
            name.textContent = names[i];
            swatch.style.setProperty('--c', r.color);
            swatch.style.setProperty('--c-soft', softColor(r.color));
            s.rowsEl.appendChild(row);
            const dot = s.dotsEl.appendChild(el('span', 'chart-readout-dot'));
            dot.style.setProperty('--c', r.color);
            dot.style.setProperty('--c-soft', softColor(r.color));
            return { row, val, num, unit, dot, swatch, tint: r.color };
        });
        s.card.classList.toggle('is-single', rows.length === 1);
    }

    function snapPx(v) {
        const dpr = window.devicePixelRatio || 1;
        return Math.round(v * dpr) / dpr;
    }

    function rectsOverlap(a, b) {
        return a.l < b.r && a.r > b.l && a.t < b.b && a.b > b.t;
    }

    /**
     * Where the card goes: beside the crosshair (keeping the side it was on
     * until that side no longer fits, so it doesn't flip back and forth),
     * level with the pointer for a mouse and along the top for a finger
     * (which hides what's under it). If it can't sit beside the crosshair, it
     * goes in the top or bottom corner away from the crosshair, whichever
     * covers none of the dots.
     */
    function placeCard(s, geo, hit, p, cw, ch) {
        const gap = s.mode === 'touch' ? 22 : 16;
        const W = geo.room || geo.width;
        const maxL = W - EDGE - cw;
        const dots = hit.rows.filter(r => r.py != null).map(r => ({ l: r.x - 7, r: r.x + 7, t: r.py - 7, b: r.py + 7 }));
        const topY = geo.T + 4;
        const botY = geo.B - ch - 4;
        const y = s.mode === 'touch' ? topY : Math.min(Math.max(p.y - ch / 2, geo.T), Math.max(geo.T, geo.B - ch));
        const beside = side => {
            const l = side === 'right' ? hit.x + gap : hit.x - gap - cw;
            return l >= EDGE && l <= maxL ? { l, t: y, side } : null;
        };
        const clear = c => c && !dots.some(d => rectsOverlap(d, { l: c.l, r: c.l + cw, t: c.t, b: c.t + ch }));
        const other = s.side === 'right' ? 'left' : 'right';
        const farL = hit.x > W / 2 ? EDGE : Math.max(EDGE, maxL);
        const corners = s.mode === 'touch' || p.y > (geo.T + geo.B) / 2
            ? [{ l: farL, t: topY }, { l: farL, t: botY }]
            : [{ l: farL, t: botY }, { l: farL, t: topY }];
        const candidates = [beside(s.side), beside(other)].concat(corners);
        const spot = candidates.find(clear) || candidates.find(Boolean);
        if (spot.side) s.side = spot.side;
        return { l: Math.round(Math.min(Math.max(spot.l, EDGE), Math.max(EDGE, maxL))), t: Math.round(Math.max(EDGE / 2, spot.t)) };
    }

    // --------------------------------------------------------- show and hide
    function show(s, p, opts) {
        opts = opts || {};
        const geo = geometry(s);
        const hit = geo && pick(s, geo, p.x);
        if (!hit) { hide(s); return; }
        // where Plotly's figure sits in the chart div (its padding, if any)
        const gr = s.gd.getBoundingClientRect();
        const cr = geo.container.getBoundingClientRect();
        const box = `${cr.left - gr.left - s.gd.clientLeft}px,${cr.top - gr.top - s.gd.clientTop}px,${geo.width}px,${geo.height}px`;
        if (active && active !== s) hide(active);
        active = s;
        ensureLayer(s);
        if (box !== s.layerBox) {
            const [l, t, w, h] = box.split(',');
            Object.assign(s.layer.style, { left: l, top: t, width: w, height: h });
            s.layerBox = box;
        }
        const glide = !!opts.glide && s.visible;
        s.lastPoint = p;
        s.lastX = hit.x;

        const o = s.opts;
        const compact = geo.width < COMPACT_W;
        syncRows(s, hit.rows, compact);
        const head = (o.formatX || defaultX)(hit.info) || {};
        setText(s.timeEl, head.title || '');
        setText(s.subEl, head.sub || '');
        hit.rows.forEach((r, i) => {
            const els = s.rowEls[i];
            const missing = r.y == null;
            const v = missing ? { text: '—', unit: '' } : ((o.formatValue || defaultValue)(r.y, r.input) || {});
            if (els.num.nodeValue !== v.text) els.num.nodeValue = v.text;
            setText(els.unit, v.unit || '');
            els.row.classList.toggle('is-missing', missing);
            // a line colored by its value (Charts): the dot and swatch take the color at this value
            const tint = (!missing && o.colorOf && o.colorOf(r.y, r.input)) || r.color;
            if (els.tint !== tint) {
                els.tint = tint;
                [els.dot, els.swatch].forEach(el => {
                    el.style.setProperty('--c', tint);
                    el.style.setProperty('--c-soft', softColor(tint));
                });
            }
            if ((els.val.dataset.tone || '') !== (v.tone || '')) {
                if (v.tone) els.val.dataset.tone = v.tone; else delete els.val.dataset.tone;
            }
        });

        const layer = s.layer;
        layer.classList.toggle('is-compact', compact);
        layer.classList.toggle('is-touch', s.mode === 'touch');
        if (glide) {
            layer.classList.add('is-glide');
            clearTimeout(s.glideTimer);
            s.glideTimer = setTimeout(() => layer.classList.remove('is-glide'), GLIDE_MS);
        }

        s.line.style.translate = `${snapPx(hit.x)}px ${geo.T}px`;
        s.line.style.height = `${geo.B - geo.T}px`;
        hit.rows.forEach((r, i) => {
            const dot = s.rowEls[i].dot;
            const shown = r.py != null && r.py >= geo.T - 1 && r.py <= geo.B + 1;
            dot.hidden = !shown;
            if (shown) dot.style.translate = `${r.x}px ${r.py}px`;
        });

        // The card's size depends on the text just written: one measurement
        // of a small, layout-contained box. offset* round to whole pixels
        // (a 136.4px card reads 136, and placed flush with the edge it stuck
        // out 0.4px); +1 covers that. Not getBoundingClientRect: it includes
        // the card's scale while it animates in.
        const cw = s.card.offsetWidth + 1;
        const ch = s.card.offsetHeight + 1;
        // Room for it: the figure, but only as far as the chart div shows it
        // (a figure drawn wider than its div, e.g. before a resize lands, is
        // clipped there, and a card placed in the clipped strip was cut off).
        geo.room = Math.max(0, Math.min(geo.width, gr.right - cr.left));
        const spot = placeCard(s, geo, hit, p, cw, ch);
        const prev = s.cardSpot;
        if (s.visible && !glide && prev && (Math.abs(prev.l - spot.l) > cw / 2 || Math.abs(prev.t - spot.t) > ch / 2)) {
            // the card changed sides (or corners): slide it over rather than jump
            s.card.classList.add('is-moving');
            clearTimeout(s.moveTimer);
            s.moveTimer = setTimeout(() => s.card && s.card.classList.remove('is-moving'), GLIDE_MS);
        }
        s.cardSpot = spot;
        s.card.style.translate = `${spot.l}px ${spot.t}px`;
        s.card.style.transformOrigin = `${hit.x >= spot.l + cw / 2 ? 'right' : 'left'} ${spot.t > geo.T + 8 ? 'bottom' : 'top'}`;

        // A finger's readout runs along the top, where the modebar is: hide that meanwhile.
        s.gd.classList.toggle('is-touch-reading', s.mode === 'touch');
        if (!s.visible) {
            s.visible = true;
            layer.classList.add('is-shown');
        }
    }

    function hide(s) {
        if (!s) return;
        clearTimeout(s.lingerTimer);
        if (active === s) active = null;
        if (!s.visible) return;
        s.visible = false;
        s.lastPoint = null;
        if (s.layer) s.layer.classList.remove('is-shown');
        s.gd.classList.remove('is-touch-reading');
    }

    function linger(s) {
        clearTimeout(s.lingerTimer);
        s.lingerTimer = setTimeout(() => hide(s), LINGER_MS);
    }

    // After any redraw (a Live tick, a zoom, a resize, a legend toggle) a
    // showing readout re-reads its values at the same spot.
    function refresh(s) {
        if (!s.visible || !s.lastPoint) return;
        const geo = geometry(s);
        if (!geo || !inPlot(geo, s.lastPoint)) { hide(s); return; }
        show(s, s.lastPoint);
    }

    // ---------------------------------------------------------------- input
    function dragmodeOn(s) {
        const fl = s.gd._fullLayout;
        return !!(fl && fl.dragmode);
    }

    function endTouch(s) {
        if (s.touch) clearTimeout(s.touch.timer);
        s.touch = null;
    }

    function onDown(s, e) {
        if (e.pointerType === 'mouse') { hide(s); return; } // a zoom drag starts; the next move brings it back
        if (!e.isPrimary) { endTouch(s); hide(s); return; } // a second finger: a pinch, the browser's
        const geo = geometry(s);
        if (!geo) return;
        const p = localPoint(geo, e);
        if (!inPlot(geo, p)) return;
        clearTimeout(s.lingerTimer);
        s.mode = 'touch';
        const t = {
            id: e.pointerId, x0: e.clientX, y0: e.clientY, p,
            moved: false, scrubbing: false,
            canScrub: !dragmodeOn(s),          // a zoom/pan tool picked from the modebar owns drags
            toggles: s.visible && s.lastX != null && Math.abs(p.x - s.lastX) <= TAP_TOGGLE_PX,
            timer: 0,
        };
        s.touch = t;
        if (t.canScrub) {
            t.timer = setTimeout(() => {
                if (s.touch !== t || t.moved) return;
                t.scrubbing = true;
                show(s, t.p, { glide: true });
            }, LONG_PRESS_MS);
        }
    }

    function onMove(s, e) {
        if (e.pointerType === 'mouse') {
            if (e.buttons) return;
            const geo = geometry(s);
            if (!geo) return;
            const p = localPoint(geo, e);
            if (inPlot(geo, p)) { s.mode = 'mouse'; show(s, p); } else hide(s);
            return;
        }
        const t = s.touch;
        if (!t || e.pointerId !== t.id) return;
        const geo = geometry(s);
        if (!geo) return;
        t.p = localPoint(geo, e);
        if (!t.scrubbing) {
            const dx = e.clientX - t.x0;
            const dy = e.clientY - t.y0;
            if (Math.hypot(dx, dy) < SLOP) return;
            t.moved = true;
            clearTimeout(t.timer);
            // mostly vertical: a scroll, which the browser takes (pointercancel follows)
            if (!t.canScrub || Math.abs(dx) < Math.abs(dy)) return;
            t.scrubbing = true;
        }
        show(s, t.p);
    }

    function onUp(s, e) {
        if (e.pointerType === 'mouse') return;
        const t = s.touch;
        if (!t || e.pointerId !== t.id) return;
        endTouch(s);
        if (!t.moved && !t.scrubbing) {
            // a tap: show the values there, or dismiss when tapping the crosshair again
            if (t.toggles) { hide(s); return; }
            const geo = geometry(s);
            show(s, geo ? localPoint(geo, e) : t.p, { glide: true });
        }
        if (s.visible) linger(s);
    }

    function onCancel(s, e) {
        if (e.pointerType === 'mouse') { hide(s); return; }
        const t = s.touch;
        if (!t || e.pointerId !== t.id) return;
        endTouch(s);
        hide(s); // the browser took the gesture: a scroll or a pinch
    }

    function bind(s) {
        const gd = s.gd;
        gd.classList.add('has-readout');
        gd.addEventListener('pointerdown', e => onDown(s, e));
        gd.addEventListener('pointermove', e => onMove(s, e));
        gd.addEventListener('pointerup', e => onUp(s, e));
        gd.addEventListener('pointercancel', e => onCancel(s, e));
        gd.addEventListener('pointerleave', e => { if (e.pointerType === 'mouse') hide(s); });
        // Once a drag is a scrub, the page stays put under it.
        gd.addEventListener('touchmove', e => {
            if (s.touch && s.touch.scrubbing && e.cancelable) e.preventDefault();
        }, { passive: false });
        gd.addEventListener('contextmenu', e => { if (s.touch) e.preventDefault(); });
    }

    let globalsBound = false;
    function bindGlobals() {
        if (globalsBound) return;
        globalsBound = true;
        document.addEventListener('pointerdown', e => {
            if (active && !active.gd.contains(e.target)) hide(active);
        }, true);
        window.addEventListener('scroll', () => {
            if (active && !(active.touch && active.touch.scrubbing)) hide(active);
        }, { capture: true, passive: true });
        window.addEventListener('resize', () => hide(active));
        window.addEventListener('blur', () => hide(active));
        document.addEventListener('visibilitychange', () => { if (document.hidden) hide(active); });
        document.addEventListener('keydown', e => { if (e.key === 'Escape') hide(active); });
    }

    /** Give a Plotly chart the readout; call after every draw (newPlot / react). */
    function attach(gd, opts) {
        if (!gd) return;
        let s = states.get(gd);
        if (!s) {
            s = { gd, opts: {}, visible: false, side: 'right', mode: 'mouse', touch: null, layer: null, ev: null };
            states.set(gd, s);
            bind(s);
            bindGlobals();
        }
        s.opts = opts || {};
        // Plotly.purge drops a chart's emitter; listen on whichever one it has now.
        if (gd._ev && s.ev !== gd._ev && typeof gd.on === 'function') {
            s.ev = gd._ev;
            gd.on('plotly_afterplot', () => refresh(s));
        }
        refresh(s);
    }

    window.ChartReadout = {
        touchFirst,
        attach,
        hide: gd => hide(gd ? states.get(gd) : active),
        formatTime,
        formatAgo,
        shortNames,
        _state: gd => states.get(gd), // tests
    };
})();
