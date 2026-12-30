/**
 * Remote machines that are watched (machines/ on the server): a card per
 * machine under Devices with its CPU, memory and GPU, and its services below,
 * each with the same switch / restart / details as this server's own.
 *
 * Part of the dashboard page: shares dashboard.js's helpers (entityControls,
 * setEntityState, ...) and is only called from there. A machine that isn't
 * watched keeps its plain tile or row.
 *
 * Status arrives as `machine_status` {id: {state, message, stats, services}},
 * one machine at a time, every few seconds. The server only asks the machines
 * while somebody is looking, so a page that's on screen says so (lookAtMachines).
 */
const machineInfo = {};             // machine id -> its last status
const machineServiceOps = {};       // "machine/service" -> {action, settled: time the server said done}
const machineOffSince = {};         // machine id -> when it was first said to be off
const machineTraffic = {};          // machine id -> its network rates of the last minutes {down, up: Series, at}

const OP_TEXT = { start: 'Starting…', stop: 'Stopping…', restart: 'Restarting…' };

function watchedMachines() {
    return remoteMachinesConfig.filter(m => m.watch);
}

/** "machine/service" → {key, machine, svc}, or null */
function machineService(key) {
    const [mid, sid] = String(key).split('/');
    const machine = remoteMachinesConfig.find(m => m.id === mid);
    const svc = machine && machine.watch && machine.watch.services.find(s => s.id === sid);
    return svc ? { key, machine, svc } : null;
}

function machineServiceStatus(key) {
    const [mid, sid] = key.split('/');
    const info = machineInfo[mid];
    return (info && info.services && info.services[sid]) || null;
}

const msDomId = (key) => `ms-${key.replace('/', '-')}`;

/** Also a look: it has the server connect to them. */
async function fetchMachineStatus() {
    if (!remoteMachinesConfig.length) return;
    try {
        handleMachineStatus(await C.fetchJSON('/api/remote_machines/status'));
    } catch (error) {
        console.error('Error fetching machine status:', error);
    }
}

/** "Somebody's looking", for the next 50 s (utils/onlookers.py). */
function lookAtMachines() {
    if (remoteMachinesConfig.length && document.visibilityState === 'visible' && socket.connected) socket.emit('look_at_machines');
}
setInterval(lookAtMachines, 20000);

function handleMachineStatus(statuses) {
    Object.keys(statuses || {}).forEach(mid => {
        const next = statuses[mid], last = machineInfo[mid];
        // Back after a while: what it last said stays, dimmed, until it answers
        machineInfo[mid] = next.state === 'connecting' && last && last.stats ? Object.assign({}, last, { state: next.state, message: next.message }) : next;
        noteMachineTraffic(mid, next.stats);
        updateMachineCard(mid);
        updateMachineStatusLine(mid);
    });
}

function noteMachineTraffic(mid, stats) {
    const net = stats && stats.net;
    if (!net || typeof net.down_mbps !== 'number') return;
    let t = machineTraffic[mid];
    if (t && stats.at === t.at) return;                 // the same sample again
    if (!t || stats.at - t.at > 20) t = machineTraffic[mid] = { down: new C.Series(60), up: new C.Series(60) };
    t.down.push(net.down_mbps);
    t.up.push(net.up_mbps);
    t.at = stats.at;
}

// ================================================================ the card

/**
 * The machines used to be rows of one group card. On a dashboard whose order
 * was saved then, their own cards take its place rather than the end.
 */
function placeMachineCards() {
    const cards = watchedMachines().map(m => `rm:${m.id}`);
    if (!cards.length) return;
    ['full', 'compact'].forEach(cls => {
        const key = `cockpit.layout.${cls}.dashboard.devices`;
        let state;
        try { state = JSON.parse(C.store.get(key)); } catch (e) { return; }
        if (!state || !Array.isArray(state.order) || cards.some(id => state.order.includes(id))) return;
        const at = state.order.findIndex(id => id.startsWith('rmgroup:'));
        if (at < 0) return;
        state.order.splice(at, 0, ...cards);
        C.store.set(key, JSON.stringify(state));
    });
}

/**
 * One of the card's two parts (its usage, its services): a line to click and
 * what it folds away. Folded, the line sums it up. Persisted per machine.
 */
function machinePart(m, key, title, content) {
    const folded = Layout.flag(`machine.${m.id}.${key}.collapsed`, false);
    const head = h('button.machine-part-head', { type: 'button', 'aria-label': `${title} of ${displayName(m)}` },
        icon('chevron-down', 'collapse-arrow'), h('span.machine-part-title', { text: title }),
        h('span.machine-part-sum', { id: `rm-${m.id}-${key}-sum` }));
    const part = h('div.machine-part', { dataset: { part: key } }, head, content);
    const apply = (on) => {
        part.classList.toggle('collapsed', on);
        head.setAttribute('aria-expanded', on ? 'false' : 'true');
    };
    apply(folded.get());
    head.addEventListener('click', () => {
        const on = !part.classList.contains('collapsed');
        folded.set(on);
        apply(on);
        noteFolded(part.closest('.machine-card'));
    });
    return part;
}

function noteFolded(card) {
    const parts = Array.from(card.querySelectorAll('.machine-part'));
    card.classList.toggle('has-folded', parts.some(p => p.classList.contains('collapsed')));
    card.classList.toggle('all-folded', parts.every(p => p.classList.contains('collapsed')));
}

function buildMachineCard(m) {
    const c = entityControls('rm', m);
    const card = makeWidget(`rm:${m.id}`, 4, 'machine-card', displayName(m));
    card.id = `rm-${m.id}-card`;
    const list = h('div.list.group-list');
    m.watch.services.forEach(svc => {
        const item = Object.assign({}, svc, { id: `${m.id}/${svc.id}`, link_url: ServiceLinks.resolveMachine(svc.link_url, m, window.location.hostname) });
        list.appendChild(buildEntityRow('ms', item, serviceIconName(svc)));
    });
    card.append(
        h('div.card-head',
            h('span.icon-chip', { id: `${c.domId}-chip` }, icon('pc')),
            h('div.row-main', c.title, h('span.entity-status', c.dot, c.sub)),
            h('div.card-actions', c.link, c.details, c.controls)),
        h('div.card-body',
            h('div.machine-note', { hidden: true }, icon('alert-triangle'), h('span')),
            machinePart(m, 'usage', 'Usage', h('div.machine-meters')),
            m.watch.services.length ? machinePart(m, 'services', 'Services', list) : null));
    noteFolded(card);
    return card;
}

function gb(bytes, digits) {
    return (bytes / 1024 ** 3).toFixed(digits);
}

/** "17.7 / 64 GB" */
function ofGb(used, total) {
    if (typeof used !== 'number') return null;
    const t = total / 1024 ** 3;
    return `${gb(used, 1)} / ${Math.abs(t - Math.round(t)) < 0.5 && t > 4 ? Math.round(t) : t.toFixed(1)} GB`;
}

const fahrenheit = (celsius) => `${Math.round(celsius * 9 / 5 + 32)} °F`;

/** What the meters say: [{key, label, percent, detail: [parts], title, sev}] */
function machineMeters(stats) {
    const rows = [];
    const load = stats.load && stats.load[0];
    const hasLoad = typeof load === 'number';
    const loadSev = hasLoad && stats.cores ? C.severity(load / stats.cores * 100, 100, 200) : 'ok';
    rows.push({
        key: 'cpu', label: 'CPU', percent: stats.cpu, sev: C.severity(stats.cpu || 0),
        detail: [
            hasLoad ? h('span', { class: loadSev === 'ok' ? '' : `is-${loadSev}`, text: `load ${load.toFixed(load < 10 ? 1 : 0)} / ${stats.cores}` }) : null,
            typeof stats.temp_c === 'number' ? fahrenheit(stats.temp_c) : null],
        title: [`${stats.cores} cores`,
            hasLoad ? `Load over 1, 5 and 15 minutes: ${stats.load.map(v => v.toFixed(2)).join(', ')}. Above ${stats.cores}, work is waiting for a core.` : '',
            stats.load_estimated ? 'Windows keeps no load average: this is worked out from its busy cores and waiting threads.' : ''],
    });
    if (stats.mem_total) {
        rows.push({ key: 'mem', label: 'RAM', percent: stats.mem_percent, sev: C.severity(stats.mem_percent || 0, 80, 92), detail: [ofGb(stats.mem_used, stats.mem_total)], title: ['Memory in use'] });
    }
    // A full GPU is a model at work, not a problem: no warning colors
    stats.gpus.forEach((g, i) => {
        const n = stats.gpus.length > 1 ? ` ${i + 1}` : '';
        rows.push({
            key: `gpu${i}`, label: `GPU${n}`, percent: g.util, detail: [
                typeof g.temp_c === 'number' ? fahrenheit(g.temp_c) : null,
                typeof g.watts === 'number' ? `${Math.round(g.watts)} W` : null], title: [g.name],
        });
        if (g.mem_total) {
            rows.push({ key: `vram${i}`, label: `VRAM${n}`, percent: typeof g.mem_used === 'number' ? 100 * g.mem_used / g.mem_total : null, detail: [ofGb(g.mem_used, g.mem_total)], title: [`${g.name}: graphics memory in use`] });
        }
    });
    return rows;
}

function meterRow(row) {
    const known = typeof row.percent === 'number';
    const percent = known ? Math.max(0, Math.min(100, row.percent)) : 0;
    const detail = [];
    row.detail.filter(Boolean).forEach(d => detail.push(...(detail.length ? [' · ', d] : [d])));
    return h('div.machine-meter', { dataset: { key: row.key }, title: row.title.filter(Boolean).join('\n') },
        h('span.machine-meter-label', { text: row.label }),
        h('div.meter', h('div', { class: `meter-fill ${row.sev && row.sev !== 'ok' ? row.sev : ''}`, style: { width: `${percent.toFixed(1)}%` } })),
        h('span.machine-meter-value', { text: known ? `${Math.round(row.percent)}%` : '—' }),
        h('span.machine-meter-detail', ...detail));
}

/** Its network: the last minutes as two lines, and the rates now. */
function trafficRow(mid, net) {
    const t = machineTraffic[mid] || { down: { values: [] }, up: { values: [] } };
    const peak = Math.max(1, ...t.down.values, ...t.up.values);
    const spark = (values, cls) => {
        const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
        svg.setAttribute('class', `sparkline ${cls}`);
        C.sparkline(svg, values, { min: 0, max: peak, capacity: 60, height: 16 });
        return svg;
    };
    const rate = (dir, v) => [icon(`arrow-${dir}`, `arrow-${dir}`),
        h('b', { text: typeof v === 'number' ? v.toFixed(v >= 100 ? 0 : v >= 10 ? 1 : 2) : '—' })];
    return h('div.machine-meter', { dataset: { key: 'net' }, title: `Download and upload over ${net.adapter}, the last 3 minutes (peak ${peak.toFixed(peak >= 10 ? 0 : 1)} Mbps)` },
        h('span.machine-meter-label', { text: 'Net' }),
        h('div.machine-traffic', spark(t.down.values, 'spark-down'), spark(t.up.values, 'spark-up')),
        h('span.machine-rates', ...rate('down', net.down_mbps), ...rate('up', net.up_mbps), ' Mbps'));
}

function updateMachineCard(mid) {
    const card = document.getElementById(`rm-${mid}-card`);
    if (!card) return;
    const info = machineInfo[mid] || { state: 'connecting', services: {} };
    // Off: the card is only its name and power switch. Not at the first missed
    // answer, or it would fold and unfold a few seconds later.
    const known = machineStatus[mid] !== undefined;
    const off = Date.now() - machineOffSince[mid] > 4000 || (known && !machineStatus[mid] && !card.dataset.seen);
    if (known) card.dataset.seen = '1';
    card.classList.toggle('is-off', off);
    card.classList.toggle('is-waiting', info.state === 'connecting');

    const meters = card.querySelector('.machine-meters');
    if (info.stats) {
        const net = info.stats.net;
        C.morph(meters, [...machineMeters(info.stats).map(meterRow), net ? trafficRow(mid, net) : null].filter(Boolean));
    } else {
        C.morph(meters, ['CPU', 'RAM'].map((label, i) => meterRow({ key: ['cpu', 'mem'][i], label, percent: null, detail: [], title: [] })));
    }
    const note = card.querySelector('.machine-note');
    note.hidden = !info.message;
    if (info.message) setNodeText(note.lastChild, info.message);

    const m = remoteMachinesConfig.find(x => x.id === mid);
    m.watch.services.forEach(svc => updateMachineService(`${mid}/${svc.id}`, svc, info));
    updateMachineSums(m, info);
}

/**
 * What the folded parts say: a small bar each for CPU and RAM (and the GPU, on
 * a card wide enough), a pip per service. On a thin card only the words are
 * left (dashboard.css, by the card's own width).
 */
function updateMachineSums(m, info) {
    const rows = info.stats ? machineMeters(info.stats) : ['CPU', 'RAM'].map(label => ({ key: label, label, percent: null }));
    C.morph(document.getElementById(`rm-${m.id}-usage-sum`), rows.map((row, i) => {
        const known = typeof row.percent === 'number';
        const sev = row.sev && row.sev !== 'ok' ? row.sev : '';
        return h('span.machine-sum-item', { dataset: { key: row.key }, class: i > 1 ? 'is-extra' : '' }, h('span', { text: row.label }),
            h('span.meter', h('span', { class: `meter-fill ${sev}`, style: { width: `${known ? Math.max(0, Math.min(100, row.percent)).toFixed(1) : 0}%` } })),
            h('b', { class: sev ? `is-${sev}` : '', text: known ? `${Math.round(row.percent)}%` : '—' }));
    }));
    const sum = document.getElementById(`rm-${m.id}-services-sum`);
    if (!sum) return;
    const known = m.watch.services.filter(svc => info.services && info.services[svc.id]);
    const wrong = known.filter(svc => ['warn', 'bad'].includes(machineServiceState(svc, info.services[svc.id])));
    const text = known.length ? `${known.filter(svc => info.services[svc.id].running).length} of ${m.watch.services.length} active`
        : info.state === 'connecting' ? 'Checking…' : 'Unknown';
    C.morph(sum, [
        h('span.machine-pips', ...m.watch.services.map(svc => {
            const st = info.services && info.services[svc.id];
            return h('span', { class: `machine-pip ${machineServiceState(svc, st)}`, title: `${displayName(svc)}: ${machineServiceText(svc, st, info)}` });
        })),
        h('span.machine-sum-item', { text }),
        wrong.length ? h('b.machine-sum-item.is-warn', { text: `${wrong.length} problem${wrong.length === 1 ? '' : 's'}` }) : null].filter(Boolean));
    sum.title = wrong.map(svc => `${displayName(svc)}: ${machineServiceText(svc, info.services[svc.id], info)}`).join('\n');
}

/** The machine's own line: "Up 4h 3m · 82.7 W" */
function updateMachineStatusLine(mid) {
    if (!pendingRemoteMachineOps[mid] && lastStatus && lastStatus[`rm_${mid}`]) updateRemoteMachineUI(mid, lastStatus[`rm_${mid}`]);
}

/** Called with every service_status, which says whether the machine answers at all. */
function noteMachineOnline(mid, online) {
    if (online) delete machineOffSince[mid];
    else machineOffSince[mid] = machineOffSince[mid] || Date.now();
    updateMachineCard(mid);
}

// ============================================================ its services

function machineServiceText(svc, st, info) {
    const mid = info && info.state;
    if (!st) return mid === 'off' ? 'Machine is off' : mid === 'connecting' || !mid ? 'Checking…' : 'Unknown';
    if (st.missing) return 'Not found on this machine';
    const up = uptimeText(st.since);
    if (st.starting) return `Starting…${up ? ` ${up}` : ''}`;
    if (!st.running) return st.state === 'failed' ? `Failed${st.result ? ` (${st.result})` : ''}` : 'Stopped';
    return [st.health ? healthText(st.health) : up ? `Up ${up}` : 'Running', C.formatBytes(st.memory_bytes),
        st.restarts ? `↻ ${st.restarts}` : ''].filter(Boolean).join(' · ');
}

/** Its dot: 'ok', 'warn', 'bad', or 'idle' (grey) */
function machineServiceState(svc, st) {
    if (!st) return 'idle';
    if (st.missing || st.health) return 'warn';
    if (st.starting) return 'idle';
    if (st.running) return 'ok';
    return st.state === 'failed' || !svc.on_demand ? 'bad' : 'idle';
}

function updateMachineService(key, svc, info) {
    const domId = msDomId(key);
    const sub = document.getElementById(`${domId}-status`);
    if (!sub) return;
    const st = info.services && info.services[svc.id];
    const op = machineServiceOps[key];
    if (op) {
        // Its own text stays until the server is done and a sample agrees (or none comes)
        const agrees = st && st.running === (op.action !== 'stop');
        if (!op.settled || (!agrees && Date.now() - op.settled < 6000)) return;
        delete machineServiceOps[key];
    }
    const running = !!(st && st.running);
    const text = machineServiceText(svc, st, info);
    const state = machineServiceState(svc, st);
    setEntityState(domId, state, text);
    sub.classList.toggle('is-warn', state === 'warn');
    sub.title = [text, st && st.since ? `Running since ${new Date(st.since * 1000).toLocaleString()}` : '',
        st && st.restarts ? `Restarted automatically ${st.restarts} time${st.restarts === 1 ? '' : 's'} since it was last started` : '',
        `${svc.service_name} (${svc.kind.replace('-', ' ')})`].filter(Boolean).join('\n');
    const toggle = document.getElementById(`${domId}-toggle`);
    if (toggle) {
        setSwitch(toggle, running);
        toggle.classList.toggle('pending', !!(st && st.starting));
        toggle.classList.toggle('disabled', !st || st.missing);
        document.getElementById(`${domId}-restart`).disabled = !running;
        document.getElementById(`${domId}-restart`).classList.remove('spinning');
    }
    if (detailsContext && detailsContext.kind === 'ms' && detailsContext.id === key) updateDetailsSubtitle();
}

async function controlMachineService(key, action) {
    const found = machineService(key);
    const st = machineServiceStatus(key);
    if (!found || !st || st.missing || machineServiceOps[key]) return;
    const { machine, svc } = found;
    const what = `${displayName(svc)} on ${displayName(machine)}`;
    if (action === 'stop' && confirmStopsEnabled()) {
        const ok = await C.confirm({
            title: `Stop ${what}?`,
            body: /tailscale/i.test(`${svc.id} ${svc.service_name}`)
                ? 'Until you start it again, the machine can only be reached on its own network, and pages it serves over Tailscale stop working.'
                : 'It stays stopped until you start it again.',
            confirmLabel: 'Stop service',
        });
        if (!ok) return;
    }
    const domId = msDomId(key);
    const toggle = document.getElementById(`${domId}-toggle`);
    const restart = document.getElementById(`${domId}-restart`);
    const op = machineServiceOps[key] = { action, settled: 0 };
    toggle.classList.add('pending', 'disabled');
    restart.disabled = true;
    restart.classList.toggle('spinning', action === 'restart');
    setText(`${domId}-status`, OP_TEXT[action]);
    try {
        const result = await C.postJSON(`/api/remote_machine/${machine.id}/service/${svc.id}`, { action }, 90000);
        if (!result || !result.success) throw new Error((result && result.error) || 'request failed');
        op.settled = Date.now();
        // The sample it asked for comes over the socket; ask too, in case that's asleep
        setTimeout(fetchMachineStatus, 1500);
        setTimeout(fetchMachineStatus, 6500);
        if (action === 'restart') C.toast(`${what} restarted`, 'success', 2500);
    } catch (error) {
        delete machineServiceOps[key];
        C.toast(`Couldn't ${action} ${what}: ${error.message}`, 'error', 9000);
        updateMachineCard(machine.id);
        fetchMachineStatus();
    }
}

function toggleMachineService(key) {
    const toggle = document.getElementById(`${msDomId(key)}-toggle`);
    if (!toggle || toggle.classList.contains('disabled')) return;
    controlMachineService(key, toggle.classList.contains('active') ? 'stop' : 'start');
}

function machineServiceCommands() {
    const cmds = [];
    watchedMachines().forEach(m => m.watch.services.forEach(svc => {
        const key = `${m.id}/${svc.id}`;
        const st = machineServiceStatus(key);
        const what = `${displayName(svc)} on ${displayName(m)}`;
        const subtitle = machineServiceText(svc, st, machineInfo[m.id]);
        if (st && !st.missing && svc.control) {
            cmds.push({ group: 'Machines', icon: st.running ? 'power' : 'play', danger: st.running, title: `${st.running ? 'Stop' : 'Start'} ${what}`,
                subtitle, keywords: svc.service_name, run: () => controlMachineService(key, st.running ? 'stop' : 'start') });
            if (st.running) cmds.push({ group: 'Machines', icon: 'rotate-ccw', title: `Restart ${what}`, keywords: svc.service_name, run: () => controlMachineService(key, 'restart') });
        }
        const href = ServiceLinks.resolveMachine(svc.link_url, m, window.location.hostname);
        if (st && st.running && href) cmds.push({ group: 'Machines', icon: 'external', title: `Open ${what}`, subtitle: href, run: () => window.open(href, '_blank', 'noopener') });
        cmds.push({ group: 'Machines', icon: 'info', title: `${what}: details`, keywords: 'status logs', run: () => openDetails('ms', key) });
    }));
    return cmds;
}
