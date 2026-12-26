/**
 * Speed test page (/iperf): pick two machines and an adapter on each, run
 * iperf3 between them, watch it live.
 *
 * The server owns the test (iperf/runner.py): one at a time, the same for
 * everyone looking. It sends the whole state on every change (`iperf_run`), and
 * the machines as they're looked at (`iperf_nodes`); this page only draws them.
 * "up" is always client → server, "down" server → client.
 */
(function () {
    'use strict';
    const C = window.Cockpit;
    const { h, icon, morph } = C;
    const $ = (id) => document.getElementById(id);

    const SETUP_KEY = 'cockpit.iperf.setup';
    const SVG_NS = 'http://www.w3.org/2000/svg';
    const CC_NAMES = { bbr: 'BBR', cubic: 'CUBIC', reno: 'Reno' };
    const ccName = (cc) => (cc ? CC_NAMES[cc] || cc : '—');

    let nodes = [];
    let looking = true;
    let run = null;             // the server's current or last test
    let history = [];
    let shownId = null;         // a past test picked from the list
    let lastWord = 0;           // when the server last said anything
    const heard = { nodes: 0, run: 0 };     // how many events of each kind have come
    let setup = Object.assign({ client: 'local', server: null, clientAdapter: null, serverAdapter: null,
        direction: 'both', seconds: 10, streams: 1, congestion: null }, savedSetup());

    function savedSetup() {
        try { return JSON.parse(C.store.get(SETUP_KEY)) || {}; } catch (e) { return {}; }
    }

    // ------------------------------------------------------------ the pair
    const node = (id) => nodes.find(n => n.id === id) || null;
    const active = () => !!run && (run.state === 'starting' || run.state === 'running');
    const reaches = (a, server, b) => a.reaches.includes(`${server.id}/${b.name}`);

    /** Every [client adapter, server adapter] that's on one network, best first. */
    function pairs() {
        const c = node(setup.client), s = node(setup.server);
        if (!c || !s || c === s || c.state !== 'ready' || s.state !== 'ready') return [];
        return c.adapters.flatMap(a => s.adapters.filter(b => reaches(a, s, b)).map(b => [a, b]));
    }

    /** The pair a test would use: what was picked if it fits, `keep`'s side first. */
    function pair(keep = 'client') {
        const all = pairs();
        const fits = ([a, b], c, s) => (!c || a.name === setup.clientAdapter) && (!s || b.name === setup.serverAdapter);
        return all.find(p => fits(p, true, true)) || all.find(p => fits(p, keep === 'client', keep === 'server')) || all[0] || null;
    }

    function pickDefaults() {
        const ready = nodes.filter(n => n.state === 'ready');
        if (!node(setup.client)) setup.client = 'local';
        if (!node(setup.server) || setup.server === setup.client) {
            const other = ready.find(n => n.id !== setup.client) || nodes.find(n => n.id !== setup.client);
            setup.server = other ? other.id : null;
        }
    }

    function change(patch) {
        Object.assign(setup, patch);
        shownId = null;
        C.store.set(SETUP_KEY, JSON.stringify(setup));
        render();
    }

    /** The test on show: a running one, one picked from the list, else the last between these two. */
    function shown() {
        if (active()) return run;
        const same = (r) => r.client.id === setup.client && r.server.id === setup.server;
        if (shownId) {
            const r = history.find(x => x.id === shownId);
            if (r) return r;
        }
        if (run && same(run)) return run;
        return history.find(same) || null;
    }

    // -------------------------------------------------------------- numbers
    function speed(mbps) {
        if (mbps === null || mbps === undefined) return { n: '—', unit: 'Mbps' };
        if (mbps >= 1000) return { n: (mbps / 1000).toFixed(2), unit: 'Gbps' };
        return { n: mbps >= 100 ? String(Math.round(mbps)) : mbps.toFixed(1), unit: 'Mbps' };
    }
    const speedText = (mbps) => { const s = speed(mbps); return `${s.n} ${s.unit}`; };
    const ms = (v) => (v === null || v === undefined ? '—' : `${v >= 10 ? Math.round(v) : v.toFixed(1)} ms`);
    const ends = (r, dir) => (dir === 'up' ? [r.client, r.server] : [r.server, r.client]);
    const dirText = (r, dir) => ends(r, dir).map(e => e.name).join(' → ');

    // ------------------------------------------------------------- the dial
    // Two arcs over 270°: client → server outside, server → client inside.
    const DIAL = { cx: 150, cy: 150, from: 135, sweep: 270, up: 134, down: 120 };
    const SCALES = [[10, 2], [25, 5], [50, 10], [100, 20], [250, 50], [500, 100], [1000, 200], [2500, 500],
        [5000, 1000], [10000, 2000], [25000, 5000], [50000, 10000], [100000, 20000]];
    let scale = null;           // {max, step}
    let scaleFor = null;        // the test it was chosen for: it only grows within one

    function svg(tag, attrs, text) {
        const el = document.createElementNS(SVG_NS, tag);
        Object.keys(attrs).forEach(k => el.setAttribute(k, attrs[k]));
        if (text !== undefined) el.textContent = text;
        return el;
    }
    const polar = (r, deg) => [DIAL.cx + r * Math.cos(deg * Math.PI / 180), DIAL.cy + r * Math.sin(deg * Math.PI / 180)].map(v => v.toFixed(2));

    function arc(r, cls) {
        const [x1, y1] = polar(r, DIAL.from), [x2, y2] = polar(r, DIAL.from + DIAL.sweep);
        return svg('path', { d: `M${x1} ${y1}A${r} ${r} 0 1 1 ${x2} ${y2}`, class: cls, pathLength: 100 });
    }

    function buildDial() {
        $('iperf-dial-svg').append(
            arc(DIAL.up, 'dial-track is-up'), arc(DIAL.down, 'dial-track is-down'),
            arc(DIAL.up, 'dial-fill is-up'), arc(DIAL.down, 'dial-fill is-down'),
            svg('g', { class: 'dial-ticks' }),
            (() => {
                const g = svg('g', { class: 'dial-needle' });
                g.append(svg('path', { d: `M${DIAL.cx} ${DIAL.cy - 4}L${DIAL.cx + 106} ${DIAL.cy - 0.8}V${DIAL.cy + 0.8}L${DIAL.cx} ${DIAL.cy + 4}Z` }));
                return g;
            })(),
            svg('circle', { class: 'dial-hub', cx: DIAL.cx, cy: DIAL.cy, r: 9 }));
    }

    function setScale(r) {
        const peak = r ? Math.max(0, ...r.phases.flatMap(p => [...p.samples, p.mbps || 0])) : 0;
        const id = r ? r.id : null;
        // before the first number: where these two ended up last time
        const last = !peak && r && history.find(x => x.client.id === r.client.id && x.server.id === r.server.id);
        const need = peak * 1.05 || (last ? Math.max(...last.phases.map(p => p.mbps || 0)) * 1.05 : 0) || 250;
        let [max, step] = SCALES.find(([m]) => m >= need) || SCALES[SCALES.length - 1];
        if (scaleFor === id && scale && active() && scale.max > max) return;
        scaleFor = id;
        if (scale && scale.max === max) return;
        scale = { max, step };
        const gbps = max >= 2500;
        const ticks = [];
        for (let v = 0; v <= max + 1e-9; v += step / 2) {
            const deg = DIAL.from + DIAL.sweep * v / max;
            const major = Math.abs(v / step - Math.round(v / step)) < 1e-6;
            const [x1, y1] = polar(111, deg), [x2, y2] = polar(major ? 103 : 107, deg);
            ticks.push(svg('line', { x1, y1, x2, y2, class: major ? 'is-major' : '' }));
            if (major) {
                // the ends' labels step aside: the needle rests on 0
                const [x, y] = polar(89, deg + (v === 0 ? -9 : v > max - step / 4 ? 9 : 0));
                ticks.push(svg('text', { x, y, dy: '0.35em' }, gbps ? +(v / 1000).toFixed(1) : v));
            }
        }
        document.querySelector('.dial-ticks').replaceChildren(...ticks);
        $('iperf-dial').dataset.unit = gbps ? 'Gbps' : 'Mbps';
    }

    function renderDial(r) {
        setScale(r);
        const dial = $('iperf-dial');
        const part = (v) => Math.max(0, Math.min(1, (v || 0) / scale.max));
        const now = (p) => (p.mbps !== null && p.state === 'done' ? p.mbps : p.samples[p.samples.length - 1] || 0);
        const phases = r ? r.phases : [];
        const cur = phases.filter(p => p.state !== 'waiting').pop() || null;
        const value = cur ? now(cur) : 0;
        ['up', 'down'].forEach(dir => {
            const p = phases.find(x => x.dir === dir);
            dial.style.setProperty(`--${dir}`, String(part(p ? now(p) : 0)));
            dial.classList.toggle(`no-${dir}`, !!r ? !p : setup.direction !== 'both' && setup.direction !== dir);
        });
        dial.style.setProperty('--needle', `${DIAL.from + DIAL.sweep * part(value)}deg`);
        dial.dataset.dir = cur ? cur.dir : '';
        dial.classList.toggle('is-live', !!r && r.state === 'running');
        const s = cur ? speed(value) : { n: '0', unit: 'Mbps' };
        setText('iperf-number', s.n);
        setText('iperf-unit', s.unit);
        $('iperf-dial-svg').setAttribute('aria-label', cur ? `${speedText(value)}, ${dirText(r, cur.dir)}` : 'No test yet');

        let caption = ' ';
        if (r && r.state === 'starting') caption = `${r.message}…`;
        else if (r && r.state === 'running' && cur) caption = dirText(r, cur.dir);
        else if (r && r.state === 'done' && cur) caption = `${dirText(r, cur.dir)}, average`;
        else if (r && r.state === 'cancelled') caption = 'Stopped';
        else if (r && r.state === 'failed') caption = r.error;
        setText('iperf-caption', caption);
        $('iperf-caption').classList.toggle('is-bad', !!r && r.state === 'failed');
        const arena = document.querySelector('.iperf-arena');
        arena.dataset.flow = r && r.state === 'running' && cur ? cur.dir : '';
    }

    function setText(id, text) {
        const el = $(id);
        if (el.textContent !== String(text)) el.textContent = text;
    }

    // --------------------------------------------------------- the machines
    const STATE_WORDS = { offline: 'offline', login: 'needs a login', no_iperf: 'no iperf3', error: 'can’t test', checking: 'looking…' };

    function renderPickers() {
        ['client', 'server'].forEach(side => {
            const el = $(`iperf-${side}`);
            morph(el, nodes.map(n => h('option', { value: n.id, disabled: n.state === 'offline' },
                n.name + (n.state === 'ready' ? '' : ` · ${STATE_WORDS[n.state] || n.state}`))));
            const id = active() ? run[side].id : setup[side];
            if (el.value !== id) el.value = id || '';
            el.disabled = active();
        });
        $('iperf-swap').disabled = active();
        const ready = nodes.filter(n => n.state === 'ready').length;
        setText('iperf-count', looking && ready < 2 ? 'Looking for machines…' : `${ready} of ${nodes.length} machines ready`);
        $('iperf-look').classList.toggle('spinning', looking);
        $('iperf-look').disabled = looking || active();
    }

    const ADAPTER_ICON = { wifi: 'wifi', ethernet: 'network', tailscale: 'shield', virtual: 'layers' };

    function adapterFacts(a) {
        const w = a.wifi;
        if (w) {
            return [w.gen, w.band, w.width && `${w.width} MHz`, w.signal !== null && `${w.signal} dBm`.replace('-', '−'),
                w.tx && `${w.tx} Mbps link`, a.usb].filter(Boolean).join(' · ');
        }
        if (a.kind === 'tailscale') return 'Encrypted, over whatever connects them';
        return [a.speed && `${a.speed >= 1000 ? `${a.speed / 1000} Gbps` : `${a.speed} Mbps`} link`, a.usb].filter(Boolean).join(' · ') || a.addr;
    }

    function endPanel(side) {
        const n = node(active() ? run[side].id : setup[side]);
        if (!n) return [h('div.iperf-end-note', nodes.length < 2 && !looking ? 'No other machine to test with yet.' : 'Pick a machine.')];
        const head = h('div.iperf-end-head',
            h('span', { class: `dot ${{ ready: 'ok', checking: 'warn pulse', offline: '', login: 'warn' }[n.state] ?? 'bad'}` }),
            h('span.iperf-end-model',
                h('b.iperf-end-name', `${side === 'client' ? 'Client' : 'Server'}: ${n.name}`),      // phones: the picker is out of sight
                [n.source === 'local' && 'This machine', n.model, n.os && (n.wsl ? 'WSL' : n.os)].filter(Boolean).join(' · ') || (n.source === 'tailnet' ? 'On Tailscale' : 'Remote machine')));
        if (n.state !== 'ready') return [head, ...trouble(n)];

        const at = side === 'client' ? 0 : 1;
        const p = active() ? null : pair();
        const other = node(setup[side === 'client' ? 'server' : 'client']);
        // nothing to rule an adapter out by until the other machine is known
        const known = other && other !== n && other.state === 'ready';
        const usable = new Set(known ? pairs().map(x => x[at].name) : n.adapters.map(a => a.name));
        const picked = n.adapters.find(a => a.name === setup[`${side}Adapter`]) || n.adapters[0];
        const mine = active() ? run[side].adapter.name : p ? p[at].name : !known && picked ? picked.name : null;
        const rows = n.adapters.map(a => {
            const off = active() ? a.name !== mine : !usable.has(a.name);
            return h('button.iperf-adapter', { type: 'button', role: 'radio', 'aria-checked': String(a.name === mine),
                disabled: off || active(), dataset: { key: `${n.id}/${a.name}`, adapter: a.name },
                class: active() && a.name === mine ? 'is-used' : null,
                title: off && !active() ? `Not on a network ${other.name} is on` : null },
                h('span.row-icon', icon(ADAPTER_ICON[a.kind])),
                h('span.iperf-adapter-main',
                    h('span.iperf-adapter-name', a.label, h('span.mono', a.name)),
                    a.product ? h('span.iperf-adapter-sub', a.product) : null,
                    h('span.iperf-adapter-sub', adapterFacts(a))));
        });
        const used = n.adapters.find(a => a.name === mine);
        return [head,
            h('div.iperf-adapters', { role: 'radiogroup', 'aria-label': `${n.name}: network adapter` }, rows),
            h('dl.kv',
                h('dt', { title: 'How TCP decides how fast to send. It works on the sending side.' }, 'Congestion control'),
                h('dd', h('span.chip.accent', { title: `Allowed here: ${(n.cc_allowed || []).map(ccName).join(', ') || 'unknown'}` }, ccName(n.cc))),
                h('dt', { title: 'The packet scheduler on the adapter. WiFi drivers often do their own (noqueue).' }, 'Queue discipline'),
                h('dd.mono', (used && used.qdisc) || n.qdisc || '—'),
                h('dt', 'Address'), h('dd.mono', used ? used.addr : '—'),
                h('dt', 'iperf3'), h('dd.mono', n.iperf || '—'))];
    }

    function trouble(n) {
        if (n.state === 'checking') return [h('div.iperf-end-note', 'Looking at its network…')];
        if (n.state === 'offline') return [h('div.iperf-end-note', 'Offline.')];
        if (n.state !== 'login') return [h('div.iperf-end-note', n.message || 'It can’t run a test.')];
        return [h('div.iperf-end-note', n.message),
            h('form.iperf-login', { dataset: { key: n.id, node: n.id }, autocomplete: 'off' },
                h('div.field.is-user', h('label', { for: `iperf-user-${n.id}` }, 'SSH user'),
                    h('input.input', { id: `iperf-user-${n.id}`, name: 'user', value: n.login.user, autocapitalize: 'none', spellcheck: 'false' })),
                h('div.field.is-port', h('label', { for: `iperf-port-${n.id}` }, 'Port'),
                    h('input.input', { id: `iperf-port-${n.id}`, name: 'port', value: n.login.port, inputmode: 'numeric' })),
                h('button.btn.btn-primary', { type: 'submit' }, 'Sign in')),
            h('div.iperf-end-note.is-quiet', { dataset: { key: `${n.id}-help` } },
                `The dashboard signs in with an SSH key, not a password. If ${n.name} doesn’t have its key yet, run this once on ${node('local').name}:`,
                h('code.iperf-copy-id', copyId(n, n.login.user, n.login.port)))];
    }

    const copyId = (n, user, port) => `ssh-copy-id ${Number(port) !== 22 ? `-p ${port} ` : ''}${user}@${n.login.host}`;

    // --------------------------------------------------------- options + go
    function ccChoices() {
        const c = node(setup.client), s = node(setup.server);
        const senders = [setup.direction !== 'down' && c, setup.direction !== 'up' && s].filter(n => n && n.cc_allowed);
        if (!senders.length) return [];
        return ['bbr', 'cubic', 'reno', ...senders[0].cc_allowed.filter(x => !CC_NAMES[x])]
            .filter(cc => senders.every(n => n.cc_allowed.includes(cc)));
    }

    function renderOptions() {
        const choices = ccChoices();
        if (setup.congestion && choices.length && !choices.includes(setup.congestion)) setup.congestion = null;
        morph($('iperf-congestion'), [h('button', { type: 'button', dataset: { value: '' }, title: 'What each machine is set to' }, 'As set'),
            ...choices.map(cc => h('button', { type: 'button', dataset: { value: cc } }, ccName(cc)))]);
        document.querySelectorAll('.iperf-options [data-option]').forEach(group => {
            const value = String((active() ? run.options : setup)[group.dataset.option] || '');
            group.querySelectorAll('button').forEach(b => {
                b.setAttribute('aria-pressed', String(b.dataset.value === value));
                b.disabled = active();
            });
        });
    }

    function whyNot() {
        const c = node(setup.client), s = node(setup.server);
        if (!c || !s) return looking ? 'Looking for machines…' : 'Pick two machines.';
        if (c === s) return 'Pick two different machines.';
        const bad = [c, s].find(n => n.state !== 'ready');
        if (bad) return bad.state === 'login' ? `Sign in to ${bad.name} first.` : `${bad.name}: ${STATE_WORDS[bad.state] || bad.state}`;
        if (!pair()) return s.behind_nat ? `${s.name} can only be the client: swap the two.` : 'These two share no network.';
        return '';
    }

    function renderGo() {
        const go = $('iperf-go');
        const why = active() ? '' : whyNot();
        go.disabled = !active() && !!why;
        go.classList.toggle('btn-primary', !active());
        go.querySelector('use').setAttribute('href', active() ? '#i-stop' : '#i-play');
        go.querySelector('span').textContent = active() ? 'Stop' : 'Start';
        setText('iperf-why', why || ' ');
    }

    // ------------------------------------------------------------ the result
    function renderResult(r) {
        setText('iperf-result-title', r ? `${r.client.name} and ${r.server.name}` : 'Result');
        if (!at) setText('iperf-at', r && !active() ? C.formatAgo(r.started_at * 1000) : '');
        const dirs = r ? r.phases.map(p => p.dir) : setup.direction === 'both' ? ['up', 'down'] : [setup.direction];
        const tiles = dirs.map(dir => {
            const p = r && r.phases.find(x => x.dir === dir);
            const live = p && p.mbps === null && p.samples.length ? p.samples[p.samples.length - 1] : p ? p.mbps : null;
            const s = speed(live);
            const names = r ? dirText(r, dir) : dir === 'up' ? 'Client → server' : 'Server → client';
            return h('div.iperf-tile', { dataset: { key: dir, dir } },
                h('div.iperf-tile-label', { title: names }, h('i.iperf-swatch'), h('span', names)),
                h('div.stat-number', s.n, h('span.unit', s.unit)),
                h('div.iperf-tile-sub', p && p.mbps !== null
                    ? [ccName(p.congestion), p.retransmits !== null && `${p.retransmits} resent`, p.ping_loaded !== null && `${ms(p.ping_loaded)} under load`].filter(Boolean).join(' · ')
                    : p ? ccName(p.congestion) : ' '));
        });
        tiles.push(h('div.iperf-tile', { dataset: { key: 'ping' } },
            h('div.iperf-tile-label', h('span', 'Round trip, idle')),
            h('div.stat-number', r && r.ping_idle !== null ? (r.ping_idle >= 10 ? Math.round(r.ping_idle) : r.ping_idle.toFixed(1)) : '—', h('span.unit', 'ms')),
            h('div.iperf-tile-sub', r ? [r.options.streams > 1 && `${r.options.streams} streams`, `${r.options.seconds} s${r.phases.length > 1 ? ' each way' : ''}`].filter(Boolean).join(' · ') : ' ')));
        morph($('iperf-tiles'), tiles);
        renderChart(r, dirs);

        const notes = [];
        if (r && r.shared_air) notes.push('Both are on the same WiFi access point, so everything goes over the air twice: expect about half of what either could do alone.');
        const via = r && r.tailscale;
        if (via) {
            notes.push(via.type === 'lan' ? 'Tailscale connected them directly over the LAN.'
                : via.type === 'direct' ? 'Tailscale connected them directly across the internet.'
                    : `Tailscale relayed this through its “${via.relay}” server, which is slower than a direct connection.`);
        }
        morph($('iperf-notes'), notes.map(t => h('p', t)));
    }

    /** A bar per half second (or second), a block per direction on one scale. */
    function renderChart(r, dirs) {
        const chart = $('iperf-chart');
        const peak = r ? Math.max(0, ...r.phases.flatMap(p => p.samples)) : 0;
        const [max, step] = peak ? niceAxis(peak) : [100, 50];
        const grid = [];
        for (let v = 0; v <= max + 1e-9; v += step) {
            grid.push(h('div.iperf-grid', { style: { bottom: `${100 * v / max}%` } }, h('span', peak ? axisText(v, max) : '')));
        }
        const blocks = dirs.map(dir => {
            const p = r && r.phases.find(x => x.dir === dir);
            const slots = r ? Math.round(r.options.seconds / r.interval) : setup.seconds <= 10 ? setup.seconds * 2 : setup.seconds;
            const every = r ? r.interval : setup.seconds <= 10 ? 0.5 : 1;
            const bars = Array.from({ length: slots }, (_, i) => {
                const v = p && p.samples[i];
                return h('i', { style: { height: v === undefined || v === null ? '0' : `${(100 * v / max).toFixed(2)}%` },
                    dataset: v === undefined || v === null ? {} : { t: ((i + 1) * every).toFixed(every < 1 ? 1 : 0), v } });
            });
            return h('div.iperf-block', { dataset: { key: dir, dir } },
                h('div.iperf-bars', bars, h('div.iperf-avg', { style: { bottom: `${p && p.mbps ? 100 * p.mbps / max : 0}%` }, class: p && p.mbps ? null : 'is-empty' })),
                h('div.iperf-axis', h('span', '0 s'), h('span', `${slots * every} s`)));
        });
        morph(chart, [h('div.iperf-plot', { 'data-key': 'plot' }, h('div.iperf-grids', grid), h('div.iperf-blocks', blocks))]);
        chart.classList.toggle('is-empty', !peak);
    }

    function niceAxis(peak) {
        const raw = peak / 3, mag = 10 ** Math.floor(Math.log10(raw));
        const step = [1, 2, 2.5, 5, 10].map(m => m * mag).find(s => s >= raw);
        return [step * Math.ceil(peak / step), step];
    }
    const axisText = (v, max) => (max >= 1000 ? `${+(v / 1000).toFixed(2)}${v ? ' Gbps' : ''}` : `${+v.toFixed(1)}${v ? ' Mbps' : ''}`);

    // the value under the pointer or finger, in the card's head: no box over the bars
    let at = null;
    function readBar(e) {
        const bars = Array.from(document.querySelectorAll('#iperf-chart i[data-v]'));
        const near = bars.map(b => [Math.abs((b.getBoundingClientRect().left + b.getBoundingClientRect().right) / 2 - e.clientX), b])
            .sort((a, b) => a[0] - b[0])[0];
        const bar = near && near[0] < 24 ? near[1] : null;
        if (at === bar) return;
        if (at) at.classList.remove('is-at');
        at = bar;
        if (at) {
            at.classList.add('is-at');
            setText('iperf-at', `${at.dataset.t} s · ${speedText(Number(at.dataset.v))}`);
        } else renderResult(shown());
    }

    // ------------------------------------------------------------ past tests
    const adapterShort = (a) => (a.kind === 'tailscale' ? 'Tailscale' : a.label.replace(' adapter', ''));

    function renderHistory() {
        $('iperf-clear').hidden = !history.length;
        const list = $('iperf-history');
        if (!history.length) {
            morph(list, h('div.empty', { 'data-key': 'empty' }, icon('gauge'), h('div', 'Finished tests are kept here.')));
            return;
        }
        const max = Math.max(...history.flatMap(r => r.phases.map(p => p.mbps || 0)), 1);
        const now = shown();
        morph(list, history.map(r => h('button.iperf-past', { type: 'button', dataset: { key: r.id, run: r.id }, 'aria-pressed': String(!!now && now.id === r.id) },
            h('span.iperf-past-main',
                h('span.iperf-past-title', `${r.client.name} → ${r.server.name}`),
                h('span.iperf-past-sub', [...new Set([adapterShort(r.client.adapter), adapterShort(r.server.adapter)])].join(' → '),
                    ` · ${[...new Set(r.phases.map(p => ccName(p.congestion)))].join(' / ')}`,
                    r.options.streams > 1 ? ` · ${r.options.streams} streams` : ''),
                h('span.iperf-past-sub', C.formatAgo(r.started_at * 1000))),
            h('span.iperf-past-bars', r.phases.map(p => h('span.iperf-past-bar', { dataset: { dir: p.dir }, title: dirText(r, p.dir) },
                h('span.iperf-past-track', h('i', { style: { width: `${(100 * (p.mbps || 0) / max).toFixed(1)}%` } })),
                h('span.iperf-past-value', speedText(p.mbps))))))));
    }

    // ---------------------------------------------------------------- wiring
    function render() {
        pickDefaults();
        const r = shown();
        renderPickers();
        morph($('iperf-client-end'), endPanel('client'));
        morph($('iperf-server-end'), endPanel('server'));
        renderOptions();
        renderGo();
        renderDial(r);
        renderResult(r);
        renderHistory();
    }

    function takeNodes(state) {
        lastWord = Date.now();
        nodes = state.nodes || [];
        looking = !!state.looking;
        render();
    }

    function takeRun(next) {
        lastWord = Date.now();
        const was = run;
        run = next;
        if (next && (!was || was.id !== next.id)) {
            shownId = null;
            // someone else's test, or this page reloaded into one: show its two ends
            if (active() && (next.client.id !== setup.client || next.server.id !== setup.server)) {
                Object.assign(setup, { client: next.client.id, server: next.server.id, clientAdapter: next.client.adapter.name, serverAdapter: next.server.adapter.name });
            }
        }
        if (next && next.state === 'done' && !history.some(r => r.id === next.id)) history = [next, ...history].slice(0, 50);
        if (was && was.id === (next && next.id) && active() && was.state === next.state) {
            renderDial(next);           // a new number: only what shows numbers
            renderResult(next);
        } else render();
    }

    async function load() {
        const before = { ...heard };
        const s = await C.fetchJSON('/api/iperf');
        // an event that came while this was on its way is newer than it
        if (heard.nodes === before.nodes) {
            nodes = s.nodes || [];
            looking = !!s.looking;
        }
        history = s.history || [];
        takeRun(heard.run === before.run ? s.run : run);
        render();
    }

    async function look(force) {
        looking = true;
        renderPickers();
        try { takeNodes(await C.postJSON('/api/iperf/look', { force })); } catch (e) { looking = false; renderPickers(); C.toast(e.message); }
    }

    async function go() {
        if (active()) {
            $('iperf-go').disabled = true;
            try { await C.postJSON('/api/iperf/cancel', {}); } catch (e) { C.toast(e.message); }
            return;
        }
        const p = pair();
        if (!p) return;
        $('iperf-go').disabled = true;
        try {
            const next = await C.postJSON('/api/iperf/run', { client: setup.client, server: setup.server, client_adapter: p[0].name, server_adapter: p[1].name,
                direction: setup.direction, seconds: setup.seconds, streams: setup.streams, congestion: setup.congestion });
            if (!run || run.id !== next.id) takeRun(next);      // the socket may have been quicker
        } catch (e) {
            C.toast(e.message);
            render();
        }
    }

    function wire() {
        ['client', 'server'].forEach(side => {
            const other = side === 'client' ? 'server' : 'client';
            $(`iperf-${side}`).addEventListener('change', (e) => {
                const id = e.target.value;
                // picking the machine on the other side swaps them
                if (id === setup[other]) swap();
                else change({ [side]: id, [`${side}Adapter`]: null });
            });
            $(`iperf-${side}-end`).addEventListener('click', (e) => {
                const b = e.target.closest('[data-adapter]');
                if (!b || b.disabled) return;
                setup[`${side}Adapter`] = b.dataset.adapter;
                const p = pair(side);
                change(p ? { clientAdapter: p[0].name, serverAdapter: p[1].name } : {});
            });
            $(`iperf-${side}-end`).addEventListener('input', (e) => {
                const form = e.target.closest('.iperf-login');
                const n = form && node(form.dataset.node);
                if (n) form.parentElement.querySelector('.iperf-copy-id').textContent = copyId(n, form.elements.user.value.trim() || '…', form.elements.port.value || 22);
            });
            $(`iperf-${side}-end`).addEventListener('submit', async (e) => {
                e.preventDefault();
                const form = e.target;
                try {
                    takeNodes(await C.fetchJSON(`/api/iperf/nodes/${encodeURIComponent(form.dataset.node)}/login`, {
                        method: 'PUT', headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify({ user: form.elements.user.value, port: form.elements.port.value }) }));
                } catch (err) { C.toast(err.message); }
            });
        });
        $('iperf-swap').addEventListener('click', swap);
        $('iperf-look').addEventListener('click', () => look(true));
        $('iperf-go').addEventListener('click', go);
        document.querySelector('.iperf-options').addEventListener('click', (e) => {
            const b = e.target.closest('button[data-value]');
            if (!b || b.disabled) return;
            const key = b.parentElement.dataset.option, v = b.dataset.value;
            change({ [key]: key === 'seconds' || key === 'streams' ? Number(v) : v || null });
        });
        $('iperf-history').addEventListener('click', (e) => {
            const b = e.target.closest('[data-run]');
            const r = b && history.find(x => x.id === b.dataset.run);
            if (!r || active()) return;
            change({ client: r.client.id, server: r.server.id, clientAdapter: r.client.adapter.name, serverAdapter: r.server.adapter.name, ...r.options });
            shownId = r.id;
            render();
        });
        $('iperf-clear').addEventListener('click', async () => {
            if (!await C.confirm({ title: 'Clear past tests?', body: 'Their results are deleted for everyone who uses this dashboard.', confirmLabel: 'Clear' })) return;
            try { history = (await C.fetchJSON('/api/iperf/history', { method: 'DELETE' })).history; render(); } catch (e) { C.toast(e.message); }
        });
        const chart = $('iperf-chart');
        chart.addEventListener('pointermove', readBar);
        chart.addEventListener('pointerdown', readBar);
        chart.addEventListener('pointerleave', () => { if (at) { at.classList.remove('is-at'); at = null; renderResult(shown()); } });
    }

    function swap() {
        change({ client: setup.server, server: setup.client, clientAdapter: setup.serverAdapter, serverAdapter: setup.clientAdapter });
    }

    function connect() {
        const socket = io({ transports: ['polling', 'websocket'], upgrade: true, reconnection: true,
            reconnectionDelay: 1000, reconnectionDelayMax: 10000, reconnectionAttempts: Infinity });
        let first = true;
        socket.on('connect', () => { C.setConnection('live'); if (!first) load().catch(() => {}); first = false; });
        socket.on('disconnect', () => C.setConnection('connecting', 'Reconnecting…'));
        socket.on('connect_error', () => C.setConnection('offline', 'Server unreachable'));
        socket.on('iperf_nodes', (state) => { heard.nodes++; takeNodes(state); });
        socket.on('iperf_run', (next) => { heard.run++; takeRun(next); });
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState !== 'visible') return;
            if (socket.disconnected) socket.connect();
            load().catch(() => {});
        });
        // a socket can go quiet without closing: while something should be happening, ask
        setInterval(() => { if ((active() || looking) && Date.now() - lastWord > 2500) load().catch(() => {}); }, 1500);
    }

    async function init() {
        buildDial();
        wire();
        C.setConnection('connecting');
        try { await load(); } catch (e) { C.toast(`Couldn’t load: ${e.message}`); }
        connect();
        look(false);
    }

    C.ready.then(init);
})();
