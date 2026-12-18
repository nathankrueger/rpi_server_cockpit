/**
 * Layout — persisted, user-arrangeable widget grids.
 *
 * Every page lays its cards out in a `.widget-grid` (a 12-column CSS grid, see
 * app.css). Layout.attach() makes one grid (or any list of items) arrangeable:
 *
 *   - REORDER: drag an item's `.drag-handle` (the shared Sortable driver in
 *     static/sortable.js: lift / slide / snap, touch-safe, keyboard arrows).
 *   - RESIZE:  drag the `.resize-grip` in an item's bottom-right corner. The
 *     width snaps to grid columns (span 2..12 of 12) and the height to whole
 *     rows of ROW_H px, so cards set to the same number of rows always line up
 *     exactly; a purely horizontal drag keeps the height automatic.
 *     Double-click the grip (or press Backspace on it) to go back to the
 *     default size; arrow keys on the focused grip resize by one column / row.
 *
 * Order and sizes persist in localStorage under
 *   cockpit.layout.<class>.<page>.<key>  =  {order: [ids], sizes: {id: {w, h}}}
 *
 * <class> is the device class (Cockpit.deviceClass(): 'compact' for phones,
 * 'full' otherwise), so a phone and a desktop each keep their own layout.
 * A compact device with no layout of its own for a grid uses the full one;
 * its first change forks a compact copy.
 * so the Settings / edit-bar "Reset layout" can clear a page by prefix.
 *
 * Widths are stored in 12-column units. Narrow containers fall back via CSS
 * container queries: --w-md (computed here) below 1020px, and below 600px
 * (a phone) full width, or the page's own phone default (service tiles pair
 * up), so a layout arranged on a desktop still reads well on a phone.
 * Resizing a phone-width grid picks half or full width: saved as `ws` (6 or
 * 12) beside w/h, applied as data-ws + --w-sm, and only below 600px.
 *
 * Nested arrangeables (e.g. reorderable rows inside a reorderable group card,
 * or sensor tiles inside the sensors widget) work because the innermost
 * Sortable claims the pointerdown first (see `__sortableClaimed` in
 * sortable.js), so an outer grid never also starts a drag.
 *
 *   const grid = Layout.attach(container, {
 *       key: 'services',                     // unique per page
 *       itemSelector: '.widget',             // direct children
 *       getId: el => el.dataset.widgetId,
 *       defaultSize: (id, el) => ({w: 4}),   // optional, default from data-w
 *       reorder: true, resize: true,
 *       minW: 2, minH: 80,
 *       onResize: el => {},                  // live + final (e.g. Plotly resize)
 *       onReorder: ids => {},
 *   });
 *   grid.apply();        // after (re)rendering items: restore order + sizes
 */
(function (root, factory) {
    const api = factory();
    if (typeof module === 'object' && module.exports) {
        module.exports = api;
    } else {
        root.Layout = api;
    }
})(typeof window !== 'undefined' ? window : globalThis, function () {
    'use strict';

    const COLS = 12;
    // Heights are whole rows of this many px (saved heights are snapped on load)
    const ROW_H = 40;

    // ------------------------------------------------------------ pure utils

    /**
     * Span picked by dragging in a narrow (phone) grid: half or full width,
     * whichever the item's new width is nearer to.
     */
    function narrowSpan(widthPx, gridWidthPx) {
        return widthPx < gridWidthPx * 0.75 ? 6 : 12;
    }

    /** Column span to use when the grid container is "medium" width. */
    function mediumSpan(w) {
        if (w <= 3) return 4;
        if (w <= 7) return 6;
        return 12;
    }

    function clamp(v, lo, hi) {
        return Math.max(lo, Math.min(hi, v));
    }

    /**
     * Span for a pointer-driven width: how many columns of `colW` (+gap) the
     * item's left edge to the pointer covers, rounded to the nearest column.
     */
    function spanForWidth(widthPx, colW, gap, minW, maxW) {
        const span = Math.round((widthPx + gap) / (colW + gap));
        return clamp(span, minW, maxW);
    }

    function snap(v, step) {
        return Math.round(v / step) * step;
    }

    /** A height in px snapped to whole rows, never below `minH` (rounded up to a row). */
    function snapHeight(px, minH) {
        const floor = Math.ceil((minH || ROW_H) / ROW_H) * ROW_H;
        return Math.max(floor, snap(px, ROW_H));
    }

    function currentClass() {
        const C = typeof window !== 'undefined' ? window.Cockpit : null;
        return C && typeof C.deviceClass === 'function' ? C.deviceClass() : 'full';
    }

    function storageKey(page, key, cls) {
        return `cockpit.layout.${cls || currentClass()}.${page}.${key}`;
    }

    /** Where a compact device reads from until it has its own copy. */
    function fallbackKey(page, key, cls) {
        return (cls || currentClass()) === 'compact' ? storageKey(page, key, 'full') : null;
    }

    // ------------------------------------------------------------ storage

    function load(k, fallback) {
        try {
            let raw = localStorage.getItem(k);
            if (raw === null && fallback) raw = localStorage.getItem(fallback);
            const v = raw ? JSON.parse(raw) : null;
            return v && typeof v === 'object' ? v : {};
        } catch (e) {
            return {};
        }
    }

    function save(k, state) {
        try { localStorage.setItem(k, JSON.stringify(state)); } catch (e) { /* ignore */ }
    }

    // ------------------------------------------------------------ DOM driver

    function attach(container, opts) {
        opts = opts || {};
        const doc = container.ownerDocument;
        const win = doc.defaultView;
        const page = opts.page || (doc.body && doc.body.dataset.page) || 'page';
        const gridKey = opts.key || container.id || 'grid';
        const key = storageKey(page, gridKey);
        const itemSelector = opts.itemSelector || '.widget';
        const getId = opts.getId || function (el) { return el.dataset.widgetId; };
        const minW = opts.minW || 2;
        const minH = opts.minH || 72;
        const reorder = opts.reorder !== false;
        const resize = opts.resize !== false;
        let state = load(key, fallbackKey(page, gridKey));
        if (!Array.isArray(state.order)) state.order = [];
        if (!state.sizes || typeof state.sizes !== 'object') state.sizes = {};

        function items() {
            return Array.prototype.filter.call(container.children, function (el) {
                return el.matches(itemSelector);
            });
        }

        function persist() {
            save(key, state);
        }

        function defaultSize(el) {
            const id = getId(el);
            const d = (opts.defaultSize && opts.defaultSize(id, el)) || {};
            const w = d.w || parseInt(el.dataset.w, 10) || 4;
            const hh = d.h || (el.dataset.defaultH ? parseInt(el.dataset.defaultH, 10) : null);
            return { w: w, h: hh || null, ws: null };
        }

        function sizeOf(el) {
            const saved = state.sizes[getId(el)];
            const def = defaultSize(el);
            return {
                w: saved && saved.w ? saved.w : def.w,
                h: saved && saved.h !== undefined ? saved.h : def.h,
                ws: saved && (saved.ws === 6 || saved.ws === 12) ? saved.ws : null,
            };
        }

        function announce() {
            try { doc.dispatchEvent(new CustomEvent('cockpit:layout-change')); } catch (e) { /* old browser */ }
        }

        function applySize(el, size) {
            const w = clamp(size.w || 4, 1, COLS);
            el.style.setProperty('--w', String(w));
            el.style.setProperty('--w-md', String(mediumSpan(w)));
            // phone width: only when chosen; otherwise the page's CSS decides
            if (size.ws === 6 || size.ws === 12) {
                el.style.setProperty('--w-sm', String(size.ws));
                el.dataset.ws = String(size.ws);
            } else {
                el.style.removeProperty('--w-sm');
                delete el.dataset.ws;
            }
            if (size.h) {
                const hh = snapHeight(size.h, minH);
                el.style.height = hh + 'px';
                el.dataset.h = String(hh);
            } else {
                el.style.height = '';
                delete el.dataset.h;
            }
            announce();
        }

        function ensureControls(el) {
            if (reorder && !el.querySelector(':scope > .drag-handle')) {
                const handle = doc.createElement('button');
                handle.type = 'button';
                handle.className = 'drag-handle';
                handle.title = 'Drag to move';
                handle.setAttribute('aria-label', 'Drag to move' + (el.dataset.label ? ' ' + el.dataset.label : ''));
                el.insertBefore(handle, el.firstChild);
            }
            if (resize && !el.querySelector(':scope > .resize-grip')) {
                const grip = doc.createElement('button');
                grip.type = 'button';
                grip.className = 'resize-grip';
                grip.title = 'Drag to resize · double-click to reset';
                grip.setAttribute('aria-label', 'Resize' + (el.dataset.label ? ' ' + el.dataset.label : ''));
                el.appendChild(grip);
            }
        }

        /** Restore saved order + sizes onto the current items. */
        function apply() {
            const list = items();
            if (reorder && state.order.length && win.Sortable) {
                const sorted = win.Sortable.utils.sortByOrder(list, state.order, getId);
                sorted.forEach(function (el, i) {
                    if (container.children[i] !== el) container.insertBefore(el, container.children[i] || null);
                });
            }
            list.forEach(function (el) {
                ensureControls(el);
                if (resize) applySize(el, sizeOf(el));
            });
        }

        // ---- reorder (Sortable)
        let sorter = null;
        if (reorder && win.Sortable) {
            sorter = win.Sortable.attach(container, {
                itemSelector: itemSelector,
                handleSelector: opts.handleSelector || '.drag-handle',
                getId: getId,
                onReorder: function (ids) {
                    state.order = ids;
                    persist();
                    if (opts.onReorder) opts.onReorder(ids);
                },
                onDragEnd: opts.onDragEnd,
            });
        }

        // ---- resize
        let rs = null; // active resize state

        function gridMetrics() {
            const cs = win.getComputedStyle(container);
            const gap = parseFloat(cs.columnGap) || 0;
            const tracks = (cs.gridTemplateColumns || '').split(' ').filter(Boolean);
            const cols = tracks.length || COLS;
            const width = container.clientWidth;
            const colW = (width - gap * (cols - 1)) / cols;
            const narrow = width <= 600;
            const medium = !narrow && width <= 1020;
            return { gap: gap, cols: cols, colW: colW, width: width, narrow: narrow, medium: medium };
        }

        function badge(el, text) {
            let b = el.querySelector(':scope > .size-badge');
            if (!b) {
                b = doc.createElement('span');
                b.className = 'size-badge';
                el.appendChild(b);
            }
            b.textContent = text;
        }

        function describe(size, metrics) {
            const cols = metrics && metrics.narrow ? (size.ws === 6 ? 'half' : 'full') : (size.w + '/' + COLS);
            if (!size.h) return cols + ' · auto height';
            const rows = snapHeight(size.h, minH) / ROW_H;
            return cols + ' · ' + rows + (rows === 1 ? ' row' : ' rows');
        }

        let rafPending = false;
        function notifyResize(el) {
            if (!opts.onResize || rafPending) return;
            rafPending = true;
            win.requestAnimationFrame(function () {
                rafPending = false;
                opts.onResize(el);
            });
        }

        function onGripDown(e) {
            const grip = e.target.closest && e.target.closest('.resize-grip');
            if (!grip || rs) return;
            const el = grip.parentElement;
            if (!el || el.parentElement !== container || !el.matches(itemSelector)) return;
            if (e.pointerType === 'mouse' && e.button !== 0) return;
            e.preventDefault();
            e.stopPropagation();
            const rect = el.getBoundingClientRect();
            const m = gridMetrics();
            const cur = sizeOf(el);
            // the phone width it shows now (the page's default when none was chosen)
            const shownWs = m.narrow ? narrowSpan(rect.width, m.width) : cur.ws;
            rs = {
                el: el,
                grip: grip,
                pointerId: e.pointerId,
                x: e.clientX,
                y: e.clientY,
                rect: rect,
                m: m,
                startW: cur.w,
                startH: cur.h,
                startWs: cur.ws,
                shownWs: shownWs,
                size: { w: cur.w, h: cur.h, ws: cur.ws },
                movedX: false,
                movedY: false,
            };
            try { grip.setPointerCapture(e.pointerId); } catch (_) { /* synthetic */ }
            el.classList.add('is-resizing');
            doc.body.classList.add('is-resizing');
            badge(el, describe({ w: cur.w, h: cur.h, ws: shownWs }, m));
            win.addEventListener('pointermove', onGripMove);
            win.addEventListener('pointerup', onGripUp);
            win.addEventListener('pointercancel', onGripCancel);
        }

        function onGripMove(e) {
            if (!rs || e.pointerId !== rs.pointerId) return;
            e.preventDefault();
            const dx = e.clientX - rs.x;
            const dy = e.clientY - rs.y;
            const m = rs.m;
            let w = rs.size.w;
            let ws = rs.startWs;
            if (Math.abs(dx) > 6) rs.movedX = true;
            if (m.narrow) {
                // a phone: half or full width (a vertical drag leaves it as it was)
                if (rs.movedX) ws = narrowSpan(rs.rect.width + dx, m.width);
            } else {
                const span = spanForWidth(rs.rect.width + dx, m.colW, m.gap, 1, m.cols);
                // At medium width spans are coarse (4/6/12); map back to 12-col units
                w = clamp(m.medium ? (span <= 4 ? 3 : span <= 6 ? 6 : 12) : span, minW, COLS);
            }
            if (Math.abs(dy) > 6) rs.movedY = true;
            let hh = rs.startH;
            if (rs.movedY) hh = Math.min(4000, snapHeight(rs.rect.height + dy, minH));
            rs.size = { w: w, h: hh, ws: ws };
            applySize(rs.el, rs.size);
            badge(rs.el, describe({ w: w, h: hh, ws: ws || rs.shownWs }, m));
            notifyResize(rs.el);
        }

        function endResize(commit) {
            if (!rs) return;
            const d = rs;
            rs = null;
            win.removeEventListener('pointermove', onGripMove);
            win.removeEventListener('pointerup', onGripUp);
            win.removeEventListener('pointercancel', onGripCancel);
            d.el.classList.remove('is-resizing');
            doc.body.classList.remove('is-resizing');
            const b = d.el.querySelector(':scope > .size-badge');
            if (b) b.remove();
            if (commit) {
                setSize(d.el, d.size);
            } else {
                applySize(d.el, { w: d.startW, h: d.startH, ws: d.startWs });
            }
            if (opts.onResize) opts.onResize(d.el);
        }

        function onGripUp(e) {
            if (rs && e.pointerId === rs.pointerId) endResize(true);
        }

        function onGripCancel(e) {
            if (rs && e.pointerId === rs.pointerId) endResize(false);
        }

        function setSize(el, size) {
            const id = getId(el);
            const ws = size.ws === 6 || size.ws === 12 ? size.ws : null;
            const hh = size.h ? snapHeight(size.h, minH) : null;
            const def = defaultSize(el);
            if (size.w === def.w && hh === (def.h || null) && !ws) {
                delete state.sizes[id];
            } else {
                state.sizes[id] = ws ? { w: size.w, h: hh, ws: ws } : { w: size.w, h: hh };
            }
            persist();
            applySize(el, sizeOf(el));
        }

        function resetSize(el) {
            delete state.sizes[getId(el)];
            persist();
            applySize(el, sizeOf(el));
            if (opts.onResize) opts.onResize(el);
        }

        function onGripDblClick(e) {
            const grip = e.target.closest && e.target.closest('.resize-grip');
            if (!grip || grip.parentElement.parentElement !== container) return;
            e.preventDefault();
            resetSize(grip.parentElement);
        }

        function onGripKey(e) {
            const grip = e.target.closest && e.target.closest('.resize-grip');
            if (!grip) return;
            const el = grip.parentElement;
            if (!el || el.parentElement !== container) return;
            const cur = sizeOf(el);
            const narrow = gridMetrics().narrow;
            let next = null;
            if (e.key === 'ArrowLeft') next = narrow ? { w: cur.w, h: cur.h, ws: 6 } : { w: clamp(cur.w - 1, minW, COLS), h: cur.h, ws: cur.ws };
            else if (e.key === 'ArrowRight') next = narrow ? { w: cur.w, h: cur.h, ws: 12 } : { w: clamp(cur.w + 1, minW, COLS), h: cur.h, ws: cur.ws };
            else if (e.key === 'ArrowUp') next = { w: cur.w, h: snapHeight(snapHeight(cur.h || el.getBoundingClientRect().height, minH) - ROW_H, minH), ws: cur.ws };
            else if (e.key === 'ArrowDown') next = { w: cur.w, h: Math.min(4000, snapHeight(cur.h || el.getBoundingClientRect().height, minH) + ROW_H), ws: cur.ws };
            else if (e.key === 'Backspace' || e.key === 'Delete') {
                e.preventDefault();
                resetSize(el);
                return;
            }
            if (next) {
                e.preventDefault();
                e.stopPropagation();
                setSize(el, next);
                if (opts.onResize) opts.onResize(el);
            }
        }

        if (resize) {
            container.addEventListener('pointerdown', onGripDown);
            container.addEventListener('dblclick', onGripDblClick);
            container.addEventListener('keydown', onGripKey);
        }

        apply();

        return {
            apply: apply,
            refresh: apply,
            isDragging: function () { return !!(sorter && sorter.isDragging()) || !!rs; },
            isResizing: function () { return !!rs; },
            order: function () { return items().map(getId); },
            sizeOf: function (el) { return sizeOf(el); },
            setSize: setSize,
            resetSize: resetSize,
            storageKey: key,
            sorter: sorter,
            destroy: function () {
                if (sorter) sorter.destroy();
                container.removeEventListener('pointerdown', onGripDown);
                container.removeEventListener('dblclick', onGripDblClick);
                container.removeEventListener('keydown', onGripKey);
            },
        };
    }

    /** Persisted boolean UI state (collapsed sections, ...) under the page's layout prefix. */
    function flag(name, fallback) {
        const page = (typeof document !== 'undefined' && document.body && document.body.dataset.page) || 'page';
        const k = storageKey(page, 'flag.' + name);
        const fb = fallbackKey(page, 'flag.' + name);
        return {
            get: function () {
                try {
                    let v = localStorage.getItem(k);
                    if (v === null && fb) v = localStorage.getItem(fb);
                    return v === null ? !!fallback : v === 'true';
                } catch (e) {
                    return !!fallback;
                }
            },
            set: function (v) {
                try { localStorage.setItem(k, v ? 'true' : 'false'); } catch (e) { /* ignore */ }
            },
        };
    }

    return {
        attach: attach,
        flag: flag,
        utils: {
            mediumSpan: mediumSpan,
            narrowSpan: narrowSpan,
            spanForWidth: spanForWidth,
            snap: snap,
            snapHeight: snapHeight,
            clamp: clamp,
            storageKey: storageKey,
            fallbackKey: fallbackKey,
        },
        COLS: COLS,
        ROW_H: ROW_H,
    };
});
