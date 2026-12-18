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
 * the stack keeps its DOM and scroll position, so Back is instant. Back is
 * the labelled button in the head ("‹ Albums"), a crumb under the title, or
 * the browser's own Back (each level is a history entry: a trackpad swipe, a
 * mouse's back button, ⌘[, Android's back), which past the top level closes
 * the dialog.
 *
 * A letter page (the A-Z sections of Artists, Albums, Songs...) puts its
 * letters in a bar above the list, as filters: All (everything A-Z, a letter
 * at a time as the reader scrolls) or one letter. Choosing one isn't a level,
 * so the bar never needs a way back.
 *
 * The search field on the player tile (attachQuick) suggests as you type,
 * from the dashboard's index of the library (/suggest, utils/media_index.py),
 * and opens this browser at what was picked: open(dev, {at: {q, item,
 * highlight}}) puts the full results for q under the item, so Back from it
 * is the search.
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
    let stack = [];          // [{key, q?, kind?, title, item?, page?, el?, bar?, scroll?, failed?}]
    let ahead = [];          // levels the browser's Back left, for its Forward (top last)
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
    /** Words as the server's index sees them (media_index.normalize): no
     * accents, no punctuation, lower case. */
    const words = (s) => String(s || '').normalize('NFKD').replace(/\p{M}/gu, '').toLowerCase()
        .split(/[^\p{L}\p{N}]+/u).filter(Boolean);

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

    /**
     * A round × at the right end inside a search field. It clears the field
     * and dispatches `input`, so the field's own handlers do the rest (the
     * tile's list closes, the dialog goes back from its results), and the
     * focus stays in the field. CSS shows it only while there's text
     * (:placeholder-shown), so a value set from code needs nothing.
     */
    function clearable(input) {
        let wrap = input.parentElement;
        if (!wrap || !wrap.classList.contains('lib-field')) {
            wrap = h('span.lib-field');
            input.replaceWith(wrap);
            wrap.appendChild(input);
        }
        if (wrap.querySelector('.lib-clear')) return;
        wrap.appendChild(h('button.lib-clear', {
            type: 'button', tabindex: '-1', 'aria-label': 'Clear search', title: 'Clear',
            // keep the focus (and a phone's keyboard) in the field
            onpointerdown: (e) => e.preventDefault(),
            onclick: () => {
                input.value = '';
                input.dispatchEvent(new Event('input', { bubbles: true }));
                input.focus({ preventScroll: true });
            },
        }, icon('x')));
    }

    // ---------------------------------------------------------------- DOM
    function bind() {
        if (els) return;
        const $ = (id) => document.getElementById(id);
        els = {
            modal: $('libraryModal'),
            content: $('libraryModal').querySelector('.modal-content'),
            back: $('library-back'),
            backLabel: $('library-back-label'),
            azbar: $('library-azbar'),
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
        els.back.addEventListener('click', () => back());
        clearable(els.input);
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
            } else if (e.key === 'Backspace' && !e.metaKey && !e.ctrlKey && !e.altKey && stack.length > 1
                && !e.target.closest('input, textarea, select, [contenteditable]')) {
                e.preventDefault();
                back();
            }
        });
        els.modal.addEventListener('modal:close', () => {
            clearTimeout(searchTimer);
            closeSheet(true);
            // Closed some other way than the browser's Back: take its levels off history
            if (histDepth) {
                try { travel(0); } catch (e) { histDepth = 0; }
            }
        });
        window.addEventListener('popstate', onPopState);
        els.nowPlay.addEventListener('click', () => { if (opts.togglePlay) opts.togglePlay(); });
    }

    function reset(dev) {
        device = dev;
        stack = [];
        ahead = [];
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
        const parent = depth > 1 ? stack[depth - 2] : null;
        els.back.hidden = !parent;
        els.icon.hidden = !!parent;
        if (parent) {
            // Named for where it goes: "‹ Albums"
            if (els.backLabel) els.backLabel.textContent = parent.title;
            els.back.setAttribute('aria-label', `Back to ${parent.title}`);
            els.back.title = `Back to ${parent.title}`;
        }
        els.title.textContent = cur ? cur.title : (source ? source.text : 'Library');
        C.clear(els.subtitle);
        if (depth > 2) {
            // The way here (Back names the last step), each a way straight back to it
            const first = Math.max(0, depth - 3);
            stack.slice(first, -1).forEach((e, i) => {
                if (i) els.subtitle.append(' › ');
                els.subtitle.appendChild(h('button.lib-crumb', {
                    type: 'button', text: e.title, title: `Back to ${e.title}`, onclick: () => upTo(first + i + 1),
                }));
            });
        } else {
            els.subtitle.textContent = device ? C.humanizeName(device.display_name || device.id) : '';
        }
        // A letter page's bar (renderIndex): dialog chrome, so it never scrolls away
        const bar = cur && cur.el && cur.bar ? cur.bar : null;
        if (!els.azbar) {
            // a page from before the bar existed (its HTML outlived a server update)
        } else if (els.azbar.firstChild !== bar) {
            C.clear(els.azbar);
            if (bar) els.azbar.appendChild(bar);
        }
        if (els.azbar) els.azbar.hidden = !bar;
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
        if (!topPage.error) setSources(topPage);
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

    function setSources(topPage) {
        const home = (device.library && device.library.home) || null;
        // Sources are the top menu's folders (inputs like Optical / Phono are play items: left out)
        sources = items(topPage).filter(i => i.browse && !i.play).map(i => ({ key: i.browse, text: i.text }));
        sources.sort((a, b) => (b.key === home) - (a.key === home));
    }

    /** The source chips, when the browser was opened somewhere other than its home page. */
    async function loadSources() {
        const dev = device;
        let topPage;
        try {
            topPage = await get(null);
        } catch (err) {
            return;   // no chips; the page itself still works
        }
        if (device !== dev) return;
        setSources(topPage);
        const src = stack[0] && sources.find(s => s.key === stack[0].key);
        if (src) {
            source = src;
            stack[0].title = src.text;
        }
        renderSources();
        renderChrome();
    }

    /**
     * Open at a place (the tile's search field): {q, item, highlight, searchKey}.
     * The stack becomes home › results for q › item, so Back from the item is
     * the full search and Back again the library. Pages not shown yet load
     * when Back reaches them.
     */
    function goTo(at) {
        closeSheet(true);
        clearTimeout(searchTimer);
        const home = (device.library && device.library.home) || null;
        let root = stack[0];
        if (!root || root.kind || root.key !== home) {
            source = sources.find(s => s.key === home) || { key: home, text: 'Library' };
            root = { key: home, title: source.text };
            if (!sources.length) loadSources();
        } else {
            source = sources.find(s => s.key === home) || source;
        }
        stack = [root];
        const key = at.searchKey || searchKey();
        if (at.q && key) stack.push({ kind: 'search', key, q: at.q, title: quoted(at.q) });
        els.input.value = at.q || '';
        if (at.item && at.item.browse) {
            stack.push({ key: at.item.browse, title: at.item.text, item: at.item, highlight: at.highlight || null });
        }
        ahead = [];
        renderSources();
        if (top().el) {
            mount(top().el, 0);
            renderChrome();
        } else {
            load(top());
        }
        syncHistory();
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
        ahead = [];
        renderSources();
        load(top());
        syncHistory();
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
        if (entry.highlight) reveal(entry);
    }

    /** Mark the song that was picked in the tile's search, and scroll to it. */
    function reveal(entry) {
        const want = words(entry.highlight).join(' ');
        entry.highlight = null;
        // An album lists "1. So What": the number goes
        const bare = (t) => words(t).join(' ').replace(/^\d+ /, '');
        const found = Array.from(entry.el.querySelectorAll('.lib-row'))
            .find(r => bare((r.querySelector('.lib-title') || {}).textContent) === want);
        if (!found) return;
        found.classList.add('is-found');
        const box = els.body.getBoundingClientRect();
        const at = found.getBoundingClientRect();
        els.body.scrollTop += at.top - box.top - (box.height - at.height) / 2;
    }

    function push(entry) {
        const cur = top();
        if (cur) cur.scroll = els.body.scrollTop;
        closeSheet(true);
        stack.push(entry);
        ahead = [];
        load(entry);
        syncHistory();
    }

    /** A level already in the stack: its page as it was left, or loaded. */
    function show(entry) {
        if (entry.el) {
            mount(entry.el, entry.scroll);
            renderChrome();
        } else {
            load(entry);
        }
    }

    /** Pop to level d (1 = the source's own page); what's popped is kept for Forward. */
    function popTo(d) {
        if (d < 1 || d >= stack.length) return;
        closeSheet(true);
        top().scroll = els.body.scrollTop;
        while (stack.length > d) ahead.push(stack.pop());
        seq++;   // drop a load still in flight
        show(top());
    }

    /** Back to level d: the page at once, and history follows. */
    function upTo(d) {
        if (d < 1 || d >= stack.length) return;
        popTo(d);
        syncHistory();
    }

    function back() {
        upTo(stack.length - 1);
    }

    // ------------------------------------------------- the browser's Back
    // Each level is a history entry ({cockpitLibrary: level}), pushed while
    // the dialog is open, so the browser's own Back goes up a level, and Back
    // at the top level closes the dialog; Forward returns to a level Back
    // left. The entries carry only a level, so what's at a level can change
    // under them (a new search, another source). The dialog's own Back moves
    // the page at once and then history. history.go() is async, so its
    // popstate is expected (and skipped), and history isn't touched again
    // until it lands: a pushState meanwhile would land relative to where
    // history was, not where it's going. So one go() in flight at a time.
    // window.history, always: dashboard.js has a global `history` of its own
    // (the stat sparklines), which shadows it for every script on the page.
    const HIST = 'cockpitLibrary';
    const EXPECT_MS = 1000;  // a go() that never landed doesn't hold history up for good
    let histDepth = 0;       // levels in history while open (once a go() in flight lands)
    let expect = [];         // where our own go()s land (0: below the dialog's levels)
    let expectAt = 0;
    const level = () => Math.max(1, stack.length);
    // A reload while the dialog was open lands on one of its levels: the page
    // starts with the dialog closed, so that entry is the page's own now.
    try {
        if (window.history.state && window.history.state[HIST]) window.history.replaceState(null, '');
    } catch (e) { /* no history */ }

    function travel(to) {
        expect.push(to);
        expectAt = performance.now();
        window.history.go(to - histDepth);
        histDepth = to;
    }

    function syncHistory() {
        if (!els || !C.isModalOpen('libraryModal')) return;
        if (expect.length) {
            if (performance.now() - expectAt < EXPECT_MS) return;   // onPopState syncs once it lands
            expect = [];
        }
        const want = level();
        try {
            while (histDepth < want) {
                histDepth++;
                window.history.pushState({ [HIST]: histDepth }, '');
            }
            if (histDepth > want) travel(want);
        } catch (e) {
            /* no history here (a sandbox): the dialog's own Back still works */
        }
    }

    function onPopState(e) {
        const d = (e.state && e.state[HIST]) || 0;
        if (expect.length) {
            if (expect.shift() === d) {
                if (!expect.length) syncHistory();   // whatever changed while it was in flight
                return;
            }
            expect = [];   // not ours after all: the user went on
        }
        if (!els || !C.isModalOpen('libraryModal')) return;
        if (!d) {
            // Back past the top level
            histDepth = 0;
            C.closeModal('libraryModal');
            return;
        }
        histDepth = d;
        if (d < stack.length) {
            popTo(d);
        } else if (d > level()) {
            // Forward: the levels Back left
            if (ahead.length) {
                closeSheet(true);
                top().scroll = els.body.scrollTop;
                while (stack.length < d && ahead.length) stack.push(ahead.pop());
                seq++;
                show(top());
            }
            if (level() < d) travel(level());   // nothing (more) to go forward to: stay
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
        ahead = [];
        load(top());
        syncHistory();
    }

    // ------------------------------------------------------------- render
    function renderPage(entry) {
        const page = entry.page || {};
        const root = h('div.lib-page');
        entry.bar = null;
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
        const letters = sections.length === 1 && !page.next
            && layoutFor(sections[0].type || page.type, sections[0].items) === 'letters'
            ? sections[0].items.filter(i => i.browse) : [];
        if (letters.length > 1) {
            renderIndex(entry, sections[0].items, root);
            return root;
        }
        sections.forEach(sec => root.appendChild(renderSection(entry, sec, page)));
        if (page.next) root.appendChild(renderMore(entry));
        return root;
    }

    /**
     * A page of A-Z sections (the Library's Artists, Albums, Songs,
     * Composers): its letters go in a bar above the list (entry.bar: dialog
     * chrome, renderChrome mounts it, so it never scrolls away), as filters
     * for what's under it: All (everything A-Z, renderAZ) or one letter.
     * Choosing one isn't a level: Back still goes up from the page, and the
     * bar is always there to choose another. Each filter keeps its list and
     * scroll while the page lives; choosing the one shown goes to its top.
     */
    function renderIndex(entry, all, root) {
        const ALL = '';
        const letters = all.filter(i => i.browse);
        const panels = new Map();   // filter -> {el, scroll}
        let cur = null;
        const choose = (key) => {
            if (key === cur) {
                els.body.scrollTo({ top: 0, behavior: 'smooth' });
                return;
            }
            const was = panels.get(cur);
            if (was) {
                was.scroll = els.body.scrollTop;
                was.el.hidden = true;
            }
            let p = panels.get(key);
            if (!p) {
                p = { el: key === ALL ? renderAZ(letters) : renderAZ(letters.filter(l => l.browse === key), false), scroll: 0 };
                panels.set(key, p);
                root.appendChild(p.el);
            }
            p.el.hidden = false;
            cur = key;
            bar.querySelectorAll('.lib-letter').forEach(b => b.setAttribute('aria-pressed', String(b.dataset.key === key)));
            if (root.isConnected) els.body.scrollTop = p.scroll;
        };
        const button = (key, it) => h('button.lib-letter', {
            type: 'button',
            class: key === ALL ? 'lib-letter-all' : '',
            dataset: { key },
            disabled: key === null,
            'aria-pressed': 'false',
            'aria-label': key === ALL ? 'All, A to Z' : (it.text2 ? `${it.text}: ${it.text2}` : it.text),
            title: key === ALL ? 'Everything, A to Z' : (it.text2 ? `${it.text} · ${it.text2}` : it.text),
            onclick: () => choose(key),
        }, h('span', { text: key === ALL ? 'All' : it.text }), it && it.text2 ? h('small', { text: it.text2 }) : null);
        const bar = h('div.lib-letters', { role: 'toolbar', 'aria-label': 'Show' },
            button(ALL, null), all.map(it => button(it.browse || null, it)));
        entry.bar = bar;
        choose(ALL);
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

    /**
     * The list under a letter bar: each letter's own page(s), in order, the
     * first at once and the rest as the reader nears the end, with a heading per letter that
     * sticks while its items scroll by (`heads`; one letter needs none). The
     * player's pages, so its sort order; nothing is fetched until it's about
     * to be seen.
     */
    function renderAZ(letters, heads = true) {
        const body = h('div.lib-az-body');
        const btn = h('button.btn.btn-sm', { type: 'button' }, 'Load more');
        const wrap = h('div.lib-more', btn);
        const el = h('section.lib-section.lib-az', body, wrap);
        let li = 0;          // next letter to start
        let next = null;     // the current letter's next page
        let cur = null;      // {list, make}
        let busy = false;
        let io = null;
        const finished = () => !next && li >= letters.length;
        const startLetter = (l, page) => {
            const list = items(page);
            const layout = layoutFor(page.type, list) === 'grid' ? 'grid' : 'list';
            const thumbs = layout === 'list' && list.some(i => i.image) && new Set(list.map(i => i.image)).size > 1;
            const box = layout === 'grid' ? h('div.lib-grid') : h('div.lib-list');
            if (heads) body.append(h('div.lib-az-head', { text: l.text }));
            body.append(box);
            return { box, make: (it) => (layout === 'grid' ? tile(it) : row(it, thumbs)) };
        };
        const more = async () => {
            if (busy || finished()) return;
            busy = true;
            btn.textContent = 'Loading…';
            const l = next ? null : letters[li];
            let page;
            try {
                page = await get(next || l.browse);
            } catch (err) {
                btn.textContent = 'Couldn’t load more: try again';
                busy = false;
                return;
            }
            if (l) {
                li++;
                cur = startLetter(l, page);
            }
            items(page).forEach(it => cur.box.appendChild(cur.make(it)));
            next = page.next || null;
            busy = false;
            if (finished()) {
                if (io) io.disconnect();
                wrap.remove();
                return;
            }
            btn.textContent = 'Load more';
            if (io) { io.unobserve(wrap); io.observe(wrap); }   // still in view: keep going
        };
        btn.addEventListener('click', more);
        if ('IntersectionObserver' in window) {
            io = new IntersectionObserver((ents) => {
                if (ents.some(e => e.isIntersecting) && wrap.isConnected) more();
            }, { root: els.body, rootMargin: '0px 0px 1200px 0px' });
            io.observe(wrap);
        }
        more();   // the first page is what the filter shows: at once
        return el;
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
     * options: {togglePlay(), onStatus(status), status, playing, focusSearch,
     *           at: {q, item, highlight, searchKey} (goTo)}
     */
    function open(dev, options = {}) {
        bind();
        opts = options;
        if (!device || device.id !== dev.id) reset(dev);
        else device = dev;
        if (options.status !== undefined) status(dev.id, options.status, options.playing);
        else renderNow();
        C.openModal('libraryModal');
        if (options.at) goTo(options.at);
        else if (!stack.length) start();
        else renderChrome();
        syncHistory();
        if (options.focusSearch) setTimeout(() => { if (!els.input.disabled) els.input.focus(); }, 60);
    }

    // ------------------------------------------------- quick search (tile)
    // The search field on the player tile. Suggestions come from the
    // dashboard's index of the library (GET /suggest, utils/media_index.py,
    // sub-millisecond on the server). The server is asked only once typing
    // pauses for QUICK_DEBOUNCE_MS; meanwhile every keystroke narrows what's
    // already on screen with the same rule the server uses (O(shown)), and
    // answers are kept per query (LRU), so Backspace or retyping asks nothing.
    const QUICK_DEBOUNCE_MS = 200;
    const QUICK_CACHE = 60;
    const QUICK_PRIME_MS = 5 * 60 * 1000;
    const QUICK_SUB = { artist: 'Artist', composer: 'Composer' };

    /** Every query word starts one of the item's words (the index's rule). */
    function matchesAll(it, qw) {
        const all = words(it.text).concat(words(it.text2));
        return qw.every(q => all.some(w => w.startsWith(q)));
    }

    /** The title, with the start of each word a query word matched in bold. */
    function marked(text, qw) {
        const out = [];
        const re = /[\p{L}\p{N}]+/gu;
        let last = 0;
        let m;
        while ((m = re.exec(text))) {
            const w = words(m[0])[0] || '';
            const q = qw.filter(x => w.startsWith(x)).sort((a, b) => b.length - a.length)[0];
            if (!q) continue;
            out.push(text.slice(last, m.index), h('b', { text: m[0].slice(0, q.length) }));
            last = m.index + Math.min(q.length, m[0].length);
        }
        out.push(text.slice(last));
        return out.filter(Boolean);
    }

    /**
     * Wire a tile's search field. cfg: {deviceId, anchor (the element the
     * list hangs under), open(at | null), onStatus(status)}.
     */
    function attachQuick(input, cfg) {
        const listId = `${input.id || 'lib-quick'}-list`;
        const panel = h('div.lib-suggest', { id: listId, role: 'listbox', 'aria-label': 'Suggestions', hidden: true });
        const cache = new Map();          // normalized query -> answer
        let timer = null;
        let asked = 0;                    // bumps per request; late answers are dropped
        let primedAt = 0;
        let shown = null;                 // {key, data}: what the list was built from
        let searchKeyHint = null;
        let options = [];                 // [{el, pick}]
        let active = -1;
        let listening = false;
        let handedOff = false;            // the browser was opened from here: the focus it gives back mustn't reopen the list

        clearable(input);
        input.setAttribute('role', 'combobox');
        input.setAttribute('aria-autocomplete', 'list');
        input.setAttribute('aria-expanded', 'false');
        input.setAttribute('aria-controls', listId);
        const url = (q) => `/api/device/${encodeURIComponent(cfg.deviceId)}/suggest${q ? `?q=${encodeURIComponent(q)}` : ''}`;
        const typed = () => input.value.trim();
        const keyOf = (q) => words(q).join(' ');

        function remember(key, data) {
            cache.delete(key);
            cache.set(key, data);
            if (cache.size > QUICK_CACHE) cache.delete(cache.keys().next().value);
        }

        function narrow(data, qw) {
            return Object.assign({}, data, {
                sections: (data.sections || []).map(sec => Object.assign({}, sec, { items: sec.items.filter(it => matchesAll(it, qw)) })),
            });
        }

        // ---- the list
        function place() {
            if (panel.hidden) return;
            const anchor = (cfg.anchor || input).getBoundingClientRect();
            if (anchor.bottom < 0 || anchor.top > window.innerHeight) { close(); return; }
            const vv = window.visualViewport;
            const viewH = vv ? vv.height + vv.offsetTop : window.innerHeight;
            const width = Math.min(Math.max(anchor.width, 340), window.innerWidth - 16);
            const left = Math.min(Math.max(8, anchor.left), window.innerWidth - width - 8);
            const topPx = anchor.bottom + 6;
            panel.style.left = `${Math.round(left)}px`;
            panel.style.top = `${Math.round(topPx)}px`;
            panel.style.width = `${Math.round(width)}px`;
            panel.style.maxHeight = `${Math.max(140, Math.round(viewH - topPx - 12))}px`;
        }
        const onOutside = (e) => {
            if (!panel.contains(e.target) && !(cfg.anchor || input).contains(e.target)) close();
        };
        function listen(on) {
            if (on === listening) return;
            listening = on;
            const m = on ? 'addEventListener' : 'removeEventListener';
            window[m]('scroll', place, { capture: true, passive: true });
            window[m]('resize', place);
            if (window.visualViewport) {
                window.visualViewport[m]('resize', place);
                window.visualViewport[m]('scroll', place);
            }
            document[m]('pointerdown', onOutside, true);
        }
        function openList() {
            if (!panel.isConnected) document.body.appendChild(panel);
            panel.hidden = false;
            input.setAttribute('aria-expanded', 'true');
            listen(true);
            place();
        }
        function close() {
            if (panel.hidden) return;
            panel.hidden = true;
            input.setAttribute('aria-expanded', 'false');
            input.removeAttribute('aria-activedescendant');
            active = -1;
            listen(false);
        }

        function setActive(i) {
            if (active >= 0 && options[active]) options[active].el.classList.remove('is-active');
            active = i;
            const o = options[active];
            if (!o) { input.removeAttribute('aria-activedescendant'); return; }
            o.el.classList.add('is-active');
            input.setAttribute('aria-activedescendant', o.el.id);
            const pr = panel.getBoundingClientRect();
            const r = o.el.getBoundingClientRect();
            if (r.top < pr.top) panel.scrollTop -= pr.top - r.top + 4;
            else if (r.bottom > pr.bottom) panel.scrollTop += r.bottom - pr.bottom + 4;
        }

        function option(content, pick, extra) {
            const el = h('div.lib-sug-row', { id: `${listId}-${options.length}`, role: 'option' }, content, extra);
            const n = options.length;
            el.addEventListener('pointerdown', (e) => e.preventDefault());   // keep focus (and the keyboard) in the field
            el.addEventListener('click', (e) => { if (!e.target.closest('.lib-sug-play')) pick(); });
            el.addEventListener('pointermove', () => { if (active !== n) setActive(n); });
            options.push({ el, pick });
            return el;
        }

        function render(q, data, pending) {
            const qw = words(q);
            C.clear(panel);
            options = [];
            active = -1;
            input.removeAttribute('aria-activedescendant');
            if (data.search_key) searchKeyHint = data.search_key;
            (data.sections || []).forEach(sec => {
                if (!sec.items.length) return;
                panel.appendChild(h('div.lib-sug-head', { role: 'presentation', text: sec.title || '' }));
                sec.items.forEach(it => {
                    const sub = QUICK_SUB[it.type] || it.text2 || '';
                    panel.appendChild(option([
                        cover(it, 'lib-thumb lib-sug-thumb', 36),
                        h('span.lib-text', h('span.lib-title', ...marked(it.text, qw)), sub ? h('span.lib-sub', { text: sub }) : null),
                    ], () => pick(it), it.play ? h('button.btn.btn-ghost.btn-icon.lib-sug-play', {
                        type: 'button', tabindex: '-1', 'aria-label': `Play ${it.text}`, title: 'Play',
                        onpointerdown: (e) => e.preventDefault(),
                        onclick: (e) => playNow(it, e.currentTarget.closest('.lib-sug-row')),
                    }, icon('play')) : null));
                });
            });
            if (!options.length) {
                panel.appendChild(h('div.lib-sug-empty', {
                    text: pending ? 'Searching…'
                        : (data.building && data.source !== 'index' ? 'Indexing the library…' : 'No matches in the library'),
                }));
            }
            panel.appendChild(option([
                h('span.lib-sug-icon', icon('search')),
                h('span.lib-text', h('span.lib-title', { text: `Search for ${quoted(q)}` }),
                    h('span.lib-sub', { text: 'All results, in the library browser' })),
            ], searchAll)).classList.add('is-all');
            panel.classList.toggle('is-pending', !!pending);
            panel.scrollTop = 0;
        }

        // ---- what a pick does
        /** Into the browser. The list goes, and stays gone when the dialog
         * closes and gives the focus back; typing or a click in the field
         * brings it back. */
        function handOff(at) {
            clearTimeout(timer);
            asked++;   // an answer still on its way is for a list no one's looking at
            close();
            handedOff = true;
            cfg.open(at);
        }
        function pick(it) {
            const at = { q: typed(), searchKey: searchKeyHint };
            if (it.browse) handOff(Object.assign(at, { item: it }));
            else if (it.album && it.album.browse) handOff(Object.assign(at, { item: it.album, highlight: it.text }));
            else handOff(Object.assign(at, { q: it.text }));   // a song the index can't place: search for it
        }
        function searchAll() {
            const q = typed();
            handOff(q ? { q, searchKey: searchKeyHint } : null);
        }
        /** The list as it was for what's typed, if there's one. */
        function reopen() {
            if (!typed() || !shown || shown.key !== keyOf(typed())) return;
            render(typed(), shown.data);
            openList();
        }
        async function playNow(it, busyEl) {
            if (busyEl) busyEl.classList.add('is-busy');
            try {
                const r = await C.postJSON(`/api/device/${encodeURIComponent(cfg.deviceId)}/play`, { token: it.play }, 30000);
                if (r && r.success) {
                    if (r.status && cfg.onStatus) cfg.onStatus(r.status);
                    C.toast(doneMessage('play', it.text, 'Play'), 'success', 2600);
                } else {
                    C.toast((r && r.error) || 'The player didn’t play it', 'error');
                }
            } catch (err) {
                C.toast(err.message || 'The player didn’t play it', 'error');
            } finally {
                if (busyEl) busyEl.classList.remove('is-busy');
            }
        }

        // ---- asking the server (low-pass: once typing pauses)
        async function ask(q, key) {
            const my = ++asked;
            let data;
            try {
                data = await C.fetchJSON(url(q), {}, 15000);
            } catch (err) {
                if (my !== asked || keyOf(typed()) !== key) return;
                C.clear(panel).appendChild(h('div.lib-sug-empty', { text: err.message || 'The player didn’t answer' }));
                options = [];
                return;
            }
            if (data.source === 'index') remember(key, data);   // the player's own answers (no index yet) aren't kept
            if (my !== asked || keyOf(typed()) !== key || document.activeElement !== input) return;
            shown = { key, data };
            render(typed(), data);
            openList();
        }

        input.addEventListener('input', () => {
            clearTimeout(timer);
            handedOff = false;
            const q = typed();
            const key = keyOf(q);
            if (!key) {
                shown = null;
                close();
                return;
            }
            const hit = cache.get(key);
            if (hit) {
                remember(key, hit);
                shown = { key, data: hit };
                render(q, hit);
                openList();
                return;
            }
            // At once: what's on screen, narrowed. The server after a pause.
            render(q, shown ? narrow(shown.data, words(q)) : { sections: [] }, true);
            openList();
            timer = setTimeout(() => ask(q, key), QUICK_DEBOUNCE_MS);
        });

        input.addEventListener('keydown', (e) => {
            if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
                e.preventDefault();
                if (panel.hidden) {
                    if (!typed()) return;
                    openList();
                }
                const n = options.length;
                if (!n) return;
                setActive(e.key === 'ArrowDown' ? (active + 1) % n : (active <= 0 ? n - 1 : active - 1));
            } else if (e.key === 'Enter') {
                e.preventDefault();
                if (!panel.hidden && options[active]) options[active].pick();
                else searchAll();
            } else if (e.key === 'Escape') {
                if (!panel.hidden) {
                    e.preventDefault();
                    e.stopPropagation();
                    close();
                } else if (input.value) {
                    e.preventDefault();
                    input.value = '';
                    input.dispatchEvent(new Event('input'));
                }
            } else if (e.key === 'Tab') {
                close();
            }
        });

        input.addEventListener('focus', () => {
            // Make sure the index is built (or being built) before the first query needs it
            if (Date.now() - primedAt > QUICK_PRIME_MS) {
                primedAt = Date.now();
                C.fetchJSON(url(''), {}, 15000).then(d => { if (d && d.search_key) searchKeyHint = d.search_key; }).catch(() => {});
            }
            if (handedOff) {
                handedOff = false;   // the browser closing: the focus comes back, the list doesn't
                return;
            }
            reopen();
        });
        input.addEventListener('pointerdown', () => {
            // A click in the field: its list again (the focus may already be here)
            handedOff = false;
            if (document.activeElement === input && panel.hidden) reopen();
        });
        input.addEventListener('focusout', (e) => {
            // Keyboard focus left for something else (a tap outside is onOutside)
            if (e.relatedTarget && !panel.contains(e.relatedTarget)) close();
        });

        return {
            text: typed,
            searchKey: () => searchKeyHint,
            close,
        };
    }

    window.MediaLibrary = {
        open,
        status,
        attachQuick,
        isOpen: () => C.isModalOpen('libraryModal'),
    };
})();
