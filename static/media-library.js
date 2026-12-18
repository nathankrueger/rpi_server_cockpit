/**
 * Media library browser (window.MediaLibrary): browse and search a player's
 * library from its dashboard tile (the search button in the tile's head, or
 * "Search … library" in the command palette).
 *
 * Everything comes from the player's own browse tree, through
 * /api/device/<id>/browse (utils/media_browse.py has the page shape): the
 * Library (the SMB share the player indexes) is home, and the player's other
 * sources (TIDAL, radio, ...) are chips under the search field. Search uses
 * the current source's search key and shows each kind (Artists, Albums,
 * Songs, ...) with "See all". Tapping a folder opens it; tapping a track plays
 * it and the rest of its list; ⋯ opens the item's own menu (Play now,
 * Shuffle, Add next, Add last, Favourite). Play links are opaque tokens the
 * server signed (POST /play {token}), so the browser never builds a player URL.
 *
 * The dialog keeps its place between openings (same player): each page in
 * the stack keeps its DOM and scroll position, so Back is instant.
 */
(function () {
    'use strict';
    const C = window.Cockpit;
    const { h, icon } = C;

    const SEARCH_DEBOUNCE_MS = 400;
    const SEARCH_MIN_CHARS = 2;
    // Thumbnail widths asked of the player (device pixels): few sizes, so the
    // browser cache sees the same URLs.
    const THUMB_WIDTHS = [64, 96, 128, 192, 256, 384, 512];

    let els = null;
    let device = null;
    let opts = {};
    let stack = [];          // [{key, q?, kind?, title, item?, page?, el?, scroll?, failed?}]
    let sources = [];        // [{key, text}]
    let source = null;
    let seq = 0;             // bumps on every navigation; late answers are dropped
    let searchTimer = null;
    let sheet = null;
    const now = { status: null, playing: false };

    // ------------------------------------------------------------- helpers
    const top = () => stack[stack.length - 1];
    const api = (path) => `/api/device/${encodeURIComponent(device.id)}${path}`;
    const items = (page) => (page && page.sections || []).reduce((all, s) => all.concat(s.items), []);
    const quoted = (s) => `“${s}”`;

    function get(key, q) {
        const params = new URLSearchParams();
        if (key) params.set('key', key);
        if (q) params.set('q', q);
        const qs = params.toString();
        return C.fetchJSON(api('/browse') + (qs ? `?${qs}` : ''), {}, 25000);
    }

    function formatDuration(secs) {
        const s = Math.max(0, Math.round(secs || 0));
        const hr = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        if (hr) return `${hr}:${String(m).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`;
        return `${m}:${String(s % 60).padStart(2, '0')}`;
    }

    function formatLength(secs) {
        const m = Math.round((secs || 0) / 60);
        return (m >= 60 ? `${Math.floor(m / 60)} h ${m % 60} min` : `${m} min`).replace(/ /g, '\u00a0');
    }

    function artSrc(url, cssPx) {
        const want = cssPx * (window.devicePixelRatio || 1);
        const w = THUMB_WIDTHS.find(b => b >= want) || THUMB_WIDTHS[THUMB_WIDTHS.length - 1];
        return `${url}&w=${w}`;
    }

    const PLACEHOLDER = { artist: 'user', album: 'disc', track: 'music', audio: 'radio', playlist: 'list', genre: 'layers' };
    const KIND = { album: 'Album', artist: 'Artist', playlist: 'Playlist', genre: 'Genre', composer: 'Composer' };

    /** Cover art with a placeholder underneath (shown until / unless the image loads). */
    function cover(it, cls, cssPx) {
        const img = it.image ? h('img', { alt: '', loading: 'lazy', decoding: 'async', src: artSrc(it.image, cssPx) }) : null;
        if (img) {
            img.addEventListener('load', () => img.classList.add('is-loaded'));
            img.addEventListener('error', () => img.remove());
        }
        return h('span', { class: `${cls}${it.type === 'artist' ? ' is-round' : ''}` },
            h('span.lib-cover-ph', icon(PLACEHOLDER[it.type] || 'music')), img);
    }

    // ---------------------------------------------------------------- DOM
    function bind() {
        if (els) return;
        const $ = (id) => document.getElementById(id);
        els = {
            modal: $('libraryModal'),
            content: $('libraryModal').querySelector('.modal-content'),
            back: $('library-back'),
            icon: $('library-icon'),
            title: $('library-title'),
            subtitle: $('library-subtitle'),
            form: $('library-search-form'),
            input: $('library-search'),
            go: $('library-search-go'),
            sources: $('library-sources'),
            body: $('library-body'),
            nowArt: $('library-now-art'),
            nowTitle: $('library-now-title'),
            nowSub: $('library-now-sub'),
            nowPlay: $('library-now-play'),
        };
        els.back.addEventListener('click', back);
        els.form.addEventListener('submit', (e) => {
            e.preventDefault();
            runSearch(els.input.value);
        });
        els.input.addEventListener('input', () => {
            clearTimeout(searchTimer);
            const q = els.input.value.trim();
            if (!q) {
                if (top() && top().kind === 'search') back();
                return;
            }
            if (q.length >= SEARCH_MIN_CHARS) searchTimer = setTimeout(() => runSearch(q), SEARCH_DEBOUNCE_MS);
        });
        els.input.addEventListener('keydown', (e) => {
            // Escape clears a query before it closes the dialog
            if (e.key === 'Escape' && els.input.value) {
                e.preventDefault();
                e.stopPropagation();
                els.input.value = '';
                els.input.dispatchEvent(new Event('input'));
            }
        });
        els.modal.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && sheet) {
                e.preventDefault();
                e.stopPropagation();
                closeSheet();
            }
        });
        els.modal.addEventListener('modal:close', () => {
            clearTimeout(searchTimer);
            closeSheet(true);
        });
        els.nowPlay.addEventListener('click', () => { if (opts.togglePlay) opts.togglePlay(); });
    }

    function reset(dev) {
        device = dev;
        stack = [];
        sources = [];
        source = null;
        seq++;
        now.status = null;
        now.playing = false;
        els.input.value = '';
        C.clear(els.body);
        renderSources();
        renderChrome();
    }

    function renderChrome() {
        const cur = top();
        const depth = stack.length;
        els.back.hidden = depth <= 1;
        els.icon.hidden = depth > 1;
        els.title.textContent = cur ? cur.title : (source ? source.text : 'Library');
        els.subtitle.textContent = depth > 1
            ? stack.slice(Math.max(0, depth - 3), -1).map(e => e.title).join(' › ')
            : (device ? C.humanizeName(device.display_name || device.id) : '');
        const key = searchKey();
        const name = source ? source.text : 'the library';
        els.input.disabled = !key && depth > 0 && !!(stack[0] && stack[0].page);
        els.go.disabled = els.input.disabled;
        els.input.placeholder = els.input.disabled ? `${name} has no search` : `Search ${name}`;
        // The field shows a query only while a search is in the stack
        if (!stack.some(e => e.kind === 'search') && document.activeElement !== els.input) els.input.value = '';
    }

    function renderSources() {
        C.clear(els.sources);
        els.sources.hidden = sources.length < 2;
        sources.forEach(s => els.sources.appendChild(h('button.lib-source', {
            type: 'button',
            'aria-pressed': String(!!source && source.key === s.key),
            dataset: { key: s.key },
            onclick: () => switchSource(s.key),
        }, s.text)));
    }

    function searchKey() {
        for (let i = stack.length - 1; i >= 0; i--) {
            const page = stack[i].page;
            if (page && page.search_key) return page.search_key;
        }
        return null;
    }

    function mount(el, scroll) {
        C.clear(els.body).appendChild(el);
        els.body.scrollTop = scroll || 0;
    }

    function loadingEl(rows = 8) {
        return h('div.lib-loading', { 'aria-busy': 'true', 'aria-label': 'Loading' },
            Array.from({ length: rows }, () => h('div.lib-skel-row',
                h('span.skeleton.lib-skel-thumb'),
                h('span.lib-skel-text', h('span.skeleton'), h('span.skeleton.is-short')))));
    }

    function errorEl(err, retry) {
        return h('div.empty.lib-error',
            icon('alert-triangle'),
            h('div.empty-title', { text: 'Couldn’t load this page' }),
            h('div', { text: (err && err.message) || 'The player didn’t answer' }),
            h('button.btn.btn-sm', { type: 'button', onclick: retry }, icon('refresh'), 'Try again'));
    }

    // ---------------------------------------------------------- navigation
    async function start() {
        const my = ++seq;
        mount(loadingEl());
        const home = (device.library && device.library.home) || null;
        const [topPage, homePage] = await Promise.all([
            get(null).catch(e => ({ error: e })),
            home ? get(home).catch(e => ({ error: e })) : Promise.resolve(null),
        ]);
        if (my !== seq) return;
        if (!topPage.error) {
            // Sources are the top menu's folders (inputs like Optical / Phono are play items: left out)
            sources = items(topPage).filter(i => i.browse && !i.play).map(i => ({ key: i.browse, text: i.text }));
            sources.sort((a, b) => (b.key === home) - (a.key === home));
        }
        const root = home && homePage && !homePage.error ? { key: home, page: homePage }
            : (!home && !topPage.error ? { key: null, page: topPage } : null);
        if (!root) {
            mount(errorEl((homePage && homePage.error) || topPage.error, start));
            renderSources();
            return;
        }
        source = sources.find(s => s.key === root.key)
            || { key: root.key, text: (root.page.service) || 'Library' };
        const entry = { key: root.key, title: source.text, page: root.page };
        stack = [entry];
        entry.el = renderPage(entry);
        mount(entry.el);
        renderSources();
        renderChrome();
    }

    function switchSource(key) {
        const src = sources.find(s => s.key === key);
        if (!src) return;
        if (source && source.key === key && stack.length === 1 && stack[0].page) return;
        closeSheet(true);
        clearTimeout(searchTimer);
        els.input.value = '';
        source = src;
        stack = [{ key, title: src.text }];
        renderSources();
        load(top());
    }

    async function load(entry) {
        const my = ++seq;
        entry.failed = false;
        renderChrome();
        mount(loadingEl());
        try {
            entry.page = await get(entry.key, entry.q);
        } catch (err) {
            if (my !== seq) return;
            entry.failed = true;
            entry.el = null;
            mount(errorEl(err, () => load(entry)));
            return;
        }
        if (my !== seq) return;
        entry.el = renderPage(entry);
        mount(entry.el);
        renderChrome();
    }

    function push(entry) {
        const cur = top();
        if (cur) cur.scroll = els.body.scrollTop;
        closeSheet(true);
        stack.push(entry);
        load(entry);
    }

    function back() {
        if (stack.length <= 1) return;
        closeSheet(true);
        stack.pop();
        seq++;   // drop a load still in flight
        const cur = top();
        if (cur.el) {
            mount(cur.el, cur.scroll);
            renderChrome();
        } else {
            load(cur);
        }
    }

    function openItem(it) {
        push({ key: it.browse, title: it.text, item: it });
    }

    function runSearch(raw) {
        clearTimeout(searchTimer);
        const q = String(raw || '').trim();
        const key = searchKey();
        if (!q || !key) return;
        const cur = top();
        if (cur && cur.kind === 'search') {
            if (cur.q === q && cur.key === key && !cur.failed) return;
            stack.pop();   // a new query replaces the results, it doesn't stack up
        } else if (cur) {
            cur.scroll = els.body.scrollTop;
        }
        closeSheet(true);
        stack.push({ kind: 'search', key, q, title: quoted(q) });
        load(top());
    }

    // ------------------------------------------------------------- render
    function renderPage(entry) {
        const page = entry.page || {};
        const root = h('div.lib-page');
        const hero = renderHero(entry);
        if (hero) root.appendChild(hero);
        const sections = (page.sections || []).filter(s => s.items && s.items.length);
        if (!sections.length) {
            root.appendChild(entry.kind === 'search'
                ? h('div.empty', icon('search'), h('div.empty-title', { text: `No matches for ${quoted(entry.q)}` }),
                    h('div', { text: `Nothing in ${source ? source.text : 'the library'} matches that.` }))
                : h('div.empty', icon('music'), h('div.empty-title', { text: 'Nothing here' }),
                    h('div', { text: 'The player listed nothing for this page.' })));
            return root;
        }
        sections.forEach(sec => root.appendChild(renderSection(entry, sec, page)));
        if (page.next) root.appendChild(renderMore(entry));
        return root;
    }

    function renderHero(entry) {
        const it = entry.item;
        const page = entry.page || {};
        if (!it) return null;
        const playToken = page.play || it.play;
        if (!playToken && !it.menu && !it.image) return null;
        const tracks = items(page).filter(i => i.type === 'track');
        const total = tracks.reduce((n, t) => n + (t.duration || 0), 0);
        const count = it.tracks || (page.next ? null : tracks.length) || null;
        const meta = [it.text2, count ? `${count} track${count === 1 ? '' : 's'}` : null,
            total && !page.next ? formatLength(total) : null].filter(Boolean).join(' · ');
        return h('div.lib-hero',
            cover(it, 'lib-hero-cover', 140),
            h('div.lib-hero-info',
                KIND[it.type] ? h('div.lib-hero-kind', { text: KIND[it.type] }) : null,
                h('div.lib-hero-title', { text: it.text, title: it.text }),
                meta ? h('div.lib-hero-sub', { text: meta }) : null,
                h('div.lib-hero-actions',
                    playToken ? h('button.btn.btn-primary', {
                        type: 'button', onclick: (e) => play(playToken, it.text, 'play', e.currentTarget),
                    }, icon('play'), 'Play') : null,
                    it.menu ? h('button.btn', {
                        type: 'button', 'aria-label': `More for ${it.text}`, onclick: (e) => openMenu(it, e.currentTarget),
                    }, icon('more'), 'More') : null)));
    }

    function layoutFor(type, list) {
        if (list.every(i => i.type === 'section')) return 'letters';
        const covers = list.filter(i => (i.type === 'album' || i.type === 'playlist') && i.image).length;
        if ((type === 'albums' || type === 'playlists' || covers > list.length / 2) && covers >= list.length / 2) return 'grid';
        return 'list';
    }

    function renderSection(entry, sec, page) {
        const layout = layoutFor(sec.type || page.type, sec.items);
        const showThumbs = layout === 'list' && sec.items.some(i => i.image)
            && new Set(sec.items.map(i => i.image)).size > 1;   // an album's tracks all share its cover
        const body = layout === 'letters' ? h('div.lib-letters')
            : layout === 'grid' ? h('div.lib-grid') : h('div.lib-list');
        const make = (it) => (layout === 'letters' ? letter(it) : layout === 'grid' ? tile(it) : row(it, showThumbs));
        sec.items.forEach(it => body.appendChild(make(it)));
        // "Load more" appends to the last section with the same layout
        entry.append = (more) => more.forEach(it => body.appendChild(make(it)));
        const head = sec.title ? h('div.lib-section-head',
            h('span.lib-section-title', { text: sec.title }),
            sec.more ? h('button.btn.btn-ghost.btn-sm.lib-see-all', {
                type: 'button', onclick: () => push({ key: sec.more, title: sec.title }),
            }, 'See all', icon('chevron-right')) : null) : null;
        return h('section.lib-section', head, body);
    }

    function letter(it) {
        return h('button.lib-letter', {
            type: 'button', disabled: !it.browse, onclick: () => push({ key: it.browse, title: it.text }),
            'aria-label': it.text2 ? `${it.text}: ${it.text2}` : it.text,
        }, h('span', { text: it.text }), it.text2 ? h('small', { text: it.text2 }) : null);
    }

    function tile(it) {
        const el = h('div.lib-tile',
            h('button.lib-tile-main', {
                type: 'button', title: [it.text, it.text2].filter(Boolean).join(' — '),
                onclick: () => (it.browse ? openItem(it) : it.play && play(it.play, it.text, 'play', el)),
            },
            cover(it, 'lib-cover', 150),
            h('span.lib-tile-title', { text: it.text }),
            it.text2 ? h('span.lib-tile-sub', { text: it.text2 }) : null),
            it.play && it.browse ? h('button.lib-tile-play', {
                type: 'button', 'aria-label': `Play ${it.text}`, title: 'Play',
                onclick: () => play(it.play, it.text, 'play', el),
            }, icon('play')) : null);
        return el;
    }

    function row(it, showThumb) {
        let primary = null;
        if (it.browse) primary = () => openItem(it);
        else if (it.play) primary = () => play(it.play, it.text, 'play', el);
        const sub = it.text2 || (it.tracks ? `${it.tracks} tracks` : null);
        const el = h('div.lib-row', { class: it.browse ? 'is-folder' : (it.play ? 'is-playable' : '') },
            h('button.lib-row-main', { type: 'button', onclick: primary, disabled: !primary, title: it.text },
                showThumb ? cover(it, 'lib-thumb', 44) : null,
                h('span.lib-text', h('span.lib-title', { text: it.text }), sub ? h('span.lib-sub', { text: sub }) : null),
                it.duration && !it.browse ? h('span.lib-dur', { text: formatDuration(it.duration) }) : null),
            it.browse && it.play ? h('button.btn.btn-ghost.btn-icon.lib-row-btn', {
                type: 'button', 'aria-label': `Play ${it.text}`, title: 'Play',
                onclick: () => play(it.play, it.text, 'play', el),
            }, icon('play')) : null,
            it.menu ? h('button.btn.btn-ghost.btn-icon.lib-row-btn', {
                type: 'button', 'aria-label': `More for ${it.text}`, title: 'More',
                onclick: (e) => openMenu(it, e.currentTarget),
            }, icon('more')) : null,
            it.browse ? h('span.lib-chev', icon('chevron-right')) : null);
        return el;
    }

    function renderMore(entry) {
        const btn = h('button.btn.btn-sm', { type: 'button' }, 'Load more');
        const wrap = h('div.lib-more', btn);
        let busy = false;
        let io = null;
        const more = async () => {
            if (busy || !entry.page.next) return;
            busy = true;
            btn.textContent = 'Loading…';
            try {
                const next = await get(entry.page.next);
                // appended even if the reader moved on: the page keeps its DOM for Back
                entry.append(items(next));
                entry.page.next = next.next || null;
            } catch (err) {
                btn.textContent = 'Couldn’t load more: try again';
                busy = false;
                return;
            }
            busy = false;
            if (entry.page.next) {
                btn.textContent = 'Load more';
                // still in view (a short page): keep going
                if (io) { io.unobserve(wrap); io.observe(wrap); }
            } else {
                if (io) io.disconnect();
                wrap.remove();
            }
        };
        btn.addEventListener('click', more);
        if ('IntersectionObserver' in window) {
            io = new IntersectionObserver((ents) => {
                if (ents.some(e => e.isIntersecting) && wrap.isConnected) more();
            }, { root: els.body, rootMargin: '0px 0px 600px 0px' });
            io.observe(wrap);
        }
        return wrap;
    }

    // ------------------------------------------------------------ actions
    /** What a play / menu action did, for the toast. The action's own words
     * come first: an artist's "Play all" and "Add all songs to queue" are both
     * of type addAll-last. */
    function doneMessage(kind, label, actionText) {
        const k = String(kind || '');
        const t = String(actionText || '').toLowerCase();
        if (k === 'favourite-add') return `Added ${quoted(label)} to favourites`;
        if (k === 'favourite-delete') return `Removed ${quoted(label)} from favourites`;
        if (/^play\b/.test(t)) return `Playing ${quoted(label)}`;
        if (/shuffle/.test(t) || /shuffle/.test(k)) return `Shuffling ${quoted(label)}`;
        if (/next/.test(t) || /next/.test(k)) return `${quoted(label)} plays next`;
        if (/queue|last/.test(t) || /last/.test(k)) return `Added ${quoted(label)} to the queue`;
        if (actionText) return `${actionText}: ${quoted(label)}`;
        return `Playing ${quoted(label)}`;
    }

    async function play(token, label, kind, busyEl, actionText) {
        if (busyEl) busyEl.classList.add('is-busy');
        try {
            const r = await C.postJSON(api('/play'), { token }, 30000);
            if (r && r.success) {
                if (r.status && opts.onStatus) opts.onStatus(r.status);
                C.toast(doneMessage(kind, label, actionText), 'success', 2600);
            } else {
                C.toast((r && r.error) || 'The player didn’t play it', 'error');
            }
        } catch (err) {
            C.toast(err.message || 'The player didn’t play it', 'error');
        } finally {
            if (busyEl) busyEl.classList.remove('is-busy');
        }
    }

    const ACTION_ICONS = {
        'add-now': 'play', 'addAll-now': 'play', 'add-shuffle': 'shuffle', 'addAll-shuffle': 'shuffle',
        'add-next': 'list-start', 'addAll-next': 'list-start', 'add-last': 'list-plus', 'addAll-last': 'list-plus',
        'favourite-add': 'heart', 'favourite-delete': 'heart-off', playRadio: 'radio', link: 'chevron-right',
    };

    async function openMenu(it, anchor) {
        closeSheet(true);
        const list = h('div.lib-sheet-list', loadingEl(4));
        const panel = h('div.lib-sheet', { role: 'dialog', 'aria-label': `Actions for ${it.text}`, tabindex: '-1' },
            h('div.lib-sheet-head',
                it.image ? cover(it, 'lib-thumb', 44) : null,
                h('span.lib-text', h('span.lib-title', { text: it.text }), it.text2 ? h('span.lib-sub', { text: it.text2 }) : null),
                h('button.btn.btn-ghost.btn-icon', { type: 'button', 'aria-label': 'Close', onclick: () => closeSheet() }, icon('x'))),
            list);
        const scrim = h('div.lib-sheet-scrim', { onclick: () => closeSheet() });
        const mine = { panel, scrim, anchor };
        sheet = mine;
        els.content.append(scrim, panel);
        requestAnimationFrame(() => { scrim.classList.add('is-open'); panel.classList.add('is-open'); });
        let page;
        try {
            page = await get(it.menu);
        } catch (err) {
            if (sheet === mine) C.clear(list).appendChild(h('div.empty', icon('alert-triangle'), h('div', { text: err.message || 'The player didn’t answer' })));
            return;
        }
        if (sheet !== mine) return;
        // Play / queue first; the player lists Favourite at the top
        const actions = items(page).filter(a => a.action || a.play || a.browse)
            .sort((a, b) => /^favourite/.test(a.type || '') - /^favourite/.test(b.type || ''));
        C.clear(list);
        actions.forEach(a => list.appendChild(h('button.lib-sheet-item', {
            type: 'button',
            onclick: () => {
                closeSheet(true);
                if (a.action || a.play) play(a.action || a.play, it.text, a.type, null, a.text);
                else push({ key: a.browse, title: a.text });
            },
        }, icon(ACTION_ICONS[a.type] || (a.browse ? 'chevron-right' : 'play')), h('span', { text: a.text }))));
        if (!actions.length) list.appendChild(h('div.empty', h('div', { text: 'Nothing to do with this one' })));
        // Focus moves into the sheet (Tab reaches its actions), without a ring on the first one
        panel.focus({ preventScroll: true });
    }

    function closeSheet(instant) {
        if (!sheet) return;
        const { panel, scrim, anchor } = sheet;
        sheet = null;
        if (instant) {
            panel.remove();
            scrim.remove();
        } else {
            panel.classList.remove('is-open');
            scrim.classList.remove('is-open');
            setTimeout(() => { panel.remove(); scrim.remove(); }, 220);
            if (anchor && anchor.isConnected) anchor.focus({ preventScroll: true });
        }
    }

    // ---------------------------------------------------------- now playing
    function renderNow() {
        if (!els || !device) return;
        const s = now.status;
        const offline = !!s && s.online === false;
        const title = !s ? 'Nothing playing' : (offline ? 'Player offline' : (s.title || 'Nothing playing'));
        const sub = !s || offline ? '' : [s.artist, s.album].filter(Boolean).join(' — ');
        if (els.nowTitle.textContent !== title) els.nowTitle.textContent = title;
        if (els.nowSub.textContent !== sub) els.nowSub.textContent = sub;
        els.nowTitle.title = title;
        const art = els.nowArt;
        if (s && !offline && s.image) {
            const key = `${s.title || ''}|${s.album || ''}|${s.image}`;
            if (art.dataset.key !== key) {
                art.dataset.key = key;
                art.hidden = true;
                art.onload = () => { art.hidden = false; };
                art.onerror = () => { art.hidden = true; };
                art.src = `/api/device/${encodeURIComponent(device.id)}/art?ts=${encodeURIComponent(key)}`;
            }
        } else if (art.dataset.key) {
            art.dataset.key = '';
            art.removeAttribute('src');
            art.hidden = true;
        }
        const playing = !offline && now.playing;
        const btn = els.nowPlay;
        btn.disabled = !s || offline;
        btn.classList.toggle('is-play', !playing);
        btn.setAttribute('aria-label', playing ? 'Pause' : 'Play');
        const use = btn.querySelector('use');
        const want = `#i-${playing ? 'pause' : 'play'}`;
        if (use && use.getAttribute('href') !== want) use.setAttribute('href', want);
    }

    /**
     * Status from the tile (dashboard.js): `s` a device status (or null to
     * keep the last), `playing` the tile's play state (it holds an optimistic
     * play/pause for a few seconds, so it wins over `s.playing`).
     */
    function status(id, s, playing) {
        if (!device || id !== device.id) return;
        if (s) now.status = s;
        if (playing !== undefined) now.playing = !!playing;
        else if (s) now.playing = !!s.playing;
        renderNow();
    }

    /**
     * Open the browser for a device ({id, display_name, library: {home}}).
     * options: {togglePlay(), onStatus(status), status, playing, focusSearch}
     */
    function open(dev, options = {}) {
        bind();
        opts = options;
        if (!device || device.id !== dev.id) reset(dev);
        else device = dev;
        if (options.status !== undefined) status(dev.id, options.status, options.playing);
        else renderNow();
        C.openModal('libraryModal');
        if (!stack.length) start();
        else renderChrome();
        if (options.focusSearch) setTimeout(() => { if (!els.input.disabled) els.input.focus(); }, 60);
    }

    window.MediaLibrary = {
        open,
        status,
        isOpen: () => C.isModalOpen('libraryModal'),
    };
})();
