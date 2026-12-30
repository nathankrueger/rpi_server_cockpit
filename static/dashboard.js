/**
 * Dashboard page (/) — services, devices, automations and live system stats.
 *
 * Rendering: each section ("Services", "Devices", "Automations", "System")
 * holds a widget grid (static/layout.js). A config item without a `group` is a
 * standalone tile; a group with 2+ items is one card with a row per item; a
 * group with a single item renders as a standalone tile labelled with the
 * group name. Every tile/card can be reordered and resized, rows inside a
 * group can be reordered (in Customize mode), and sections can be reordered
 * and collapsed. All of it persists per browser.
 *
 * Live data arrives over socket.io (`service_status`, `system_stats`,
 * `device_status`, `machine_status`, `automation_update`, `remote_machine_progress`); on tab
 * focus the page also re-pulls state over HTTP because a backgrounded tab's
 * socket can go zombie (see CLAUDE.md "Stale-tab recovery").
 */

const C = window.Cockpit;
const { h, icon } = C;

// --- Retry / resilience constants ---
// When a fetch() call fails with a network error (e.g. stale keep-alive connection,
// momentary eventlet hiccup), we don't immediately show an error. Instead we wait
// briefly, then check the server's actual state before giving up. This eliminates
// false "Load failed" toasts on transient network failures while keeping the delay
// invisible to the user in the normal (successful) case.
const RUN_AUTOMATION_RETRY_DELAY_MS = 2000;   // Delay before status-check after a failed run request
const CANCEL_AUTOMATION_RETRY_DELAY_MS = 1000; // Delay before status-check after a failed cancel request

const HISTORY_LIMIT = 30; // per-automation argument history kept in localStorage

// ============================================================ state
let servicesConfig = [];
let remoteMachinesConfig = [];
let devicesConfig = [];
const automationConfigs = {};
const automationStates = {};          // name -> last state from the server
const automationClientOutput = {};    // name -> accumulated output text
const automationClearedState = {};    // name -> true after Clear while running
let currentExpandedAutomation = null; // name shown in the output modal

const pendingServiceOps = {};         // serviceId -> 'start' | 'stop'
const pendingRemoteMachineOps = {};   // machineId -> 'start' | 'stop'
const serviceStatus = {};             // id -> running bool (for summaries)
const serviceDegraded = {};           // id -> health {summary, since, ...} while running but unhealthy
const machineStatus = {};
let internetUp = null;
let lastStats = null;
let lastStatus = null;                // last service_status payload (re-applied after a re-render)

const grids = {};                     // section id -> Layout controller

const history = {
    cpu: new C.Series(60),
    ram: new C.Series(60),
    down: new C.Series(60),
    up: new C.Series(60),
};

function confirmStopsEnabled() {
    return C.store.get('cockpit.confirmStops') !== 'false';
}

function displayName(item) {
    return C.humanizeName(item.display_name || item.name || item.id);
}

// ============================================================ helpers
function serviceIconName(svc) {
    const s = `${svc.id} ${svc.service_name || ''} ${svc.display_name || ''}`.toLowerCase();
    if (/tailscale|vpn|wireguard|openvpn/.test(s)) return 'shield';
    if (/smb|samba|nfs|share|syncthing/.test(s)) return 'folder';
    if (/dlna|plex|jellyfin|emby|kodi/.test(s)) return 'tv';
    if (/torrent|sabnzb|nzb|download/.test(s)) return 'download';
    if (/gateway|proxy|nginx|caddy|traefik|router/.test(s)) return 'network';
    if (/docker|container|podman/.test(s)) return 'layers';
    if (/music|audio|mpd|snapcast/.test(s)) return 'music';
    if (/comfy|diffusion|llama|ollama|llm|sidekick/.test(s)) return 'sparkles';
    return 'server';
}

function groupBy(list) {
    const groups = new Map();
    const ungrouped = [];
    list.forEach(item => {
        if (item.group) {
            if (!groups.has(item.group)) groups.set(item.group, []);
            groups.get(item.group).push(item);
        } else {
            ungrouped.push(item);
        }
    });
    return { ungrouped, groups };
}

function slug(s) {
    return String(s).toLowerCase().replace(/[^a-z0-9]+/g, '-').replace(/^-|-$/g, '');
}

function setText(id, text) {
    const el = typeof id === 'string' ? document.getElementById(id) : id;
    if (el) setNodeText(el, text);
}

/** Number + small unit, e.g. setStat('cpu-value', '7.5', '%') */
function setStat(id, value, unit) {
    const el = document.getElementById(id);
    if (!el) return;
    let num = el.firstChild;
    if (!num || num.nodeType !== Node.TEXT_NODE) {
        C.clear(el);
        num = document.createTextNode('');
        el.appendChild(num);
        el.appendChild(h('span.unit'));
    }
    if (num.nodeValue !== value) num.nodeValue = value;
    const u = el.querySelector('.unit');
    if (u) setNodeText(u, unit || '');
}

function emptyState(iconName, title, text) {
    return h('div.empty', icon(iconName), h('div.empty-title', { text: title }), text ? h('div', { text }) : null);
}

// ============================================================ widget scaffolding
/**
 * A card widget for the grid. `id` is the persisted layout id; `w` the
 * default column span (of 12).
 */
function makeWidget(id, w, extraClass, label) {
    return h('article', {
        class: `card widget ${extraClass || ''}`,
        dataset: { widgetId: id, w: String(w), label: label || '' },
    });
}

/**
 * A group card: header (title, count/summary, collapse) + a list of rows.
 * Returns {card, list, summary}. Collapsed state persists per group.
 */
function makeGroupCard(id, title, iconName, w) {
    const card = makeWidget(id, w, 'group-card', title);
    const collapsed = Layout.flag(`group.${id}.collapsed`, false);
    const summary = h('span.card-meta');
    const toggle = h('button.btn.btn-ghost.btn-icon.btn-sm.group-collapse', {
        type: 'button', title: 'Collapse / expand', 'aria-expanded': 'true', 'aria-label': `Collapse ${title}`,
    }, icon('chevron-down', 'collapse-arrow'));
    const head = h('div.card-head',
        h('span.icon-chip', icon(iconName)),
        h('div.card-title.group-title', h('span', { text: title })),
        summary,
        h('div.card-actions', toggle));
    const list = h('div.list.group-list');
    const body = h('div.card-body', list);
    card.append(head, body);
    const applyCollapsed = (on) => {
        card.classList.toggle('is-collapsed', on);
        card.classList.toggle('collapsed', on);
        toggle.setAttribute('aria-expanded', on ? 'false' : 'true');
    };
    applyCollapsed(collapsed.get());
    const flip = () => {
        const on = !card.classList.contains('is-collapsed');
        collapsed.set(on);
        applyCollapsed(on);
    };
    toggle.addEventListener('click', flip);
    head.addEventListener('dblclick', (e) => { if (!e.target.closest('button')) flip(); });
    return { card, list, summary };
}

function attachRowSorting(list, groupId) {
    Layout.attach(list, {
        key: `rows.${groupId}`,
        itemSelector: '.row',
        getId: el => el.dataset.rowId,
        resize: false,
    });
}

// ============================================================ services
async function loadAndRenderServices() {
    try {
        servicesConfig = await C.fetchJSON('/api/services');
    } catch (error) {
        console.error('Error loading services configuration:', error);
        servicesConfig = [];
    }
    renderServices();
}

function renderServices() {
    const grid = document.getElementById('services-grid');
    C.clear(grid);
    const visible = servicesConfig.filter(s => s.enabled !== false);
    const { ungrouped, groups } = groupBy(visible);

    ungrouped.forEach(svc => grid.appendChild(buildServiceTile(svc)));
    groups.forEach((items, name) => {
        if (items.length === 1) {
            grid.appendChild(buildServiceTile(items[0], name));
            return;
        }
        const gid = `svcgroup:${slug(name)}`;
        const { card, list, summary } = makeGroupCard(gid, name, 'layers', 6);
        card.dataset.groupKind = 'services';
        card._summary = summary;
        card._ids = items.map(s => s.id);
        items.forEach(svc => list.appendChild(buildServiceRow(svc)));
        grid.appendChild(card);
        attachRowSorting(list, gid);
    });

    if (!visible.length) {
        grid.appendChild(h('div.card.widget', { dataset: { widgetId: 'svc:empty', w: '12' } },
            emptyState('server', 'No services configured', 'Add services in config/service_config.json')));
    }
    setText('services-count', String(visible.length));
    grids.services = grids.services || Layout.attach(grid, { key: 'services' });
    grids.services.apply();
    if (lastStatus) handleServiceStatusUpdate(lastStatus);
}

// What a tile's or row's controls do: this server's services, remote machines,
// and a remote machine's services (static/machines.js; its id is "machine/service")
const ENTITY_KINDS = {
    svc: { domId: id => id, toggle: id => toggleService(id), restart: id => restartService(id) },
    rm: { domId: id => `rm-${id}`, toggle: id => toggleRemoteMachine(id), restart: id => restartRemoteMachine(id) },
    ms: { domId: id => msDomId(id), toggle: id => toggleMachineService(id), restart: id => controlMachineService(id, 'restart') },
};

/** The controls shared by tiles and rows for one service / machine. */
function entityControls(kind, item) {
    const does = ENTITY_KINDS[kind];
    const domId = does.domId(item.id);
    const dot = h('span.dot', { id: `${domId}-indicator` });
    const title = h('span.row-title', { text: displayName(item), title: displayName(item) });
    const sub = h('span.row-sub', { id: `${domId}-status`, text: 'Checking…' });
    const sw = h('button.switch', {
        type: 'button', role: 'switch', 'aria-checked': 'false', id: `${domId}-toggle`,
        'aria-label': `${kind === 'rm' ? 'Power' : 'Run'} ${displayName(item)}`,
        onclick: () => does.toggle(item.id),
    });
    const details = h('button.btn.btn-ghost.btn-icon.btn-sm', {
        type: 'button', title: 'Details', 'aria-label': `${displayName(item)} details`,
        onclick: () => openDetails(kind, item.id),
    }, icon('info'));
    let link = null;
    if (item.link_url) {
        link = h('a.btn.btn-ghost.btn-icon.btn-sm', {
            id: `${domId}-link`, target: '_blank', rel: 'noopener', title: 'Open web UI',
            'aria-label': `Open ${displayName(item)}`,
            // Resolvable right away when viewed over Tailscale; otherwise filled
            // in once system stats deliver the server hostname.
            href: ServiceLinks.resolve(item.link_url, null, window.location.hostname) || '#',
        }, icon('external'));
    }
    // Services get a restart button paired with the switch: the way to bounce a
    // service you can't switch off (e.g. Tailscale while connected over it).
    const restart = h('button.restart-btn', {
        type: 'button', id: `${domId}-restart`, title: 'Restart', 'aria-label': `Restart ${displayName(item)}`,
        disabled: true, onclick: () => does.restart(item.id),
    }, icon('rotate-ccw'));
    // Until it has answered: a click says Start, which cycles the power of one that's on
    if (kind === 'rm') sw.classList.add('disabled');
    const controls = item.control === false ? null : h('div.svc-controls', restart, sw);
    return { domId, dot, title, sub, sw, details, link, restart, controls };
}

function buildServiceTile(svc, groupName) {
    return buildEntityTile('svc', svc, serviceIconName(svc), groupName);
}

function buildEntityTile(kind, item, iconName, groupName) {
    const c = entityControls(kind, item);
    const card = makeWidget(`${kind}:${item.id}`, 3, 'entity-tile', displayName(item));
    const chip = h('span.icon-chip', { id: `${c.domId}-chip` }, icon(iconName));
    const actions = h('div.entity-actions', c.details, c.link);
    const spark = C.h('div.entity-spark', { title: kind === 'rm' ? 'Smart-plug power' : 'Memory use' });
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'sparkline');
    svg.id = `${c.domId}-spark`;
    spark.appendChild(svg);
    card.append(h('div.card-body',
        h('div.entity-top',
            chip,
            h('div.row-main',
                groupName ? h('span.eyebrow', { text: groupName }) : null,
                c.title,
                h('span.entity-status', c.dot, c.sub)),
            c.controls),
        spark,
        actions));
    return card;
}

function buildServiceRow(svc) {
    return buildEntityRow('svc', svc, serviceIconName(svc));
}

function buildEntityRow(kind, item, iconName) {
    const c = entityControls(kind, item);
    const row = h('div.row.entity-row', { dataset: { rowId: `${kind}:${item.id}` } },
        h('span.row-icon', { id: `${c.domId}-chip` }, icon(iconName)),
        h('div.row-main', c.title, h('span.entity-status', c.dot, c.sub)),
        h('div.row-actions', c.link, c.details, c.controls));
    return row;
}

const entitySeries = {}; // domId -> Series (memory bytes / watts) for tile sparklines

function pushEntitySample(domId, value) {
    if (typeof value !== 'number' || !isFinite(value)) return;
    const series = entitySeries[domId] || (entitySeries[domId] = new C.Series(48));
    series.push(value);
    const svg = document.getElementById(`${domId}-spark`);
    if (svg) C.sparkline(svg, series.values, { min: 0, floorMax: 1, capacity: series.capacity, height: 40 });
}

function setEntityState(domId, state, subText) {
    // state: 'ok' | 'warn' (running but unhealthy) | 'bad' | 'idle'
    const dot = document.getElementById(`${domId}-indicator`);
    const chip = document.getElementById(`${domId}-chip`);
    if (dot) dot.className = 'dot ' + (['ok', 'warn', 'bad'].includes(state) ? state : '');
    if (chip) {
        chip.classList.toggle('ok', state === 'ok');
        chip.classList.toggle('warn', state === 'warn');
        chip.classList.toggle('is-off', state === 'bad');
    }
    if (subText !== undefined) setText(`${domId}-status`, subText);
}

function setSwitch(toggle, on) {
    toggle.classList.toggle('active', !!on);
    toggle.setAttribute('aria-checked', on ? 'true' : 'false');
}

function updateServiceUI(service, statusData) {
    const toggle = document.getElementById(`${service}-toggle`);
    if (!toggle) return;

    // Handle both old format (boolean) and new format (object)
    const isRunning = typeof statusData === 'boolean' ? statusData : !!statusData.running;
    const memoryBytes = typeof statusData === 'object' ? statusData.memory_bytes : null;
    serviceStatus[service] = isRunning;
    // Running but its own health check says it isn't doing its job (health_url)
    const health = isRunning && statusData.health && statusData.health.ok === false ? statusData.health : null;
    if (health) serviceDegraded[service] = health;
    else delete serviceDegraded[service];

    const restartBtn = document.getElementById(`${service}-restart`);
    if (restartBtn && pendingServiceOps[service] !== 'restart') restartBtn.disabled = !isRunning || !!pendingServiceOps[service];
    // A restart in flight owns the tile until its request settles
    if (pendingServiceOps[service] === 'restart') return;

    // Clear pending only when the state matches what was requested
    if (pendingServiceOps[service]) {
        const expectedRunning = pendingServiceOps[service] === 'start';
        if (isRunning === expectedRunning) {
            delete pendingServiceOps[service];
            toggle.classList.remove('pending');
            // Brief cooldown before re-enabling to prevent rapid toggling
            setTimeout(() => toggle.classList.remove('disabled'), 1500);
        } else {
            return; // keep pulsing — state hasn't changed yet
        }
    } else {
        toggle.classList.remove('pending', 'disabled');
    }

    pushEntitySample(service, isRunning ? Number(memoryBytes) || 0 : 0);
    serviceInfo[service] = typeof statusData === 'object' ? statusData : { running: isRunning };
    const mem = C.formatBytes(memoryBytes);
    const up = isRunning ? uptimeText(statusData.since) : '';
    const restartCount = (typeof statusData === 'object' && statusData.restarts) || 0;
    const parts = isRunning
        ? [health ? healthText(health) : 'Running', mem, up ? `up ${up}` : '', restartCount ? `${restartCount}× restarted` : '']
        : [statusData.state === 'failed' ? 'Failed' : 'Stopped'];
    setEntityState(service, health ? 'warn' : isRunning ? 'ok' : 'bad', parts.filter(Boolean).join(' · '));
    const sub = document.getElementById(`${service}-status`);
    if (sub) {
        const restarts = statusData.restarts || 0;
        sub.title = [
            health ? `${health.summary || 'Unhealthy'}${health.since ? ` since ${new Date(health.since * 1000).toLocaleString()}` : ''}` : '',
            health && health.detail ? health.detail : '',
            statusData.since ? `Running since ${new Date(statusData.since * 1000).toLocaleString()}` : '',
            restarts ? `Restarted automatically ${restarts} time${restarts === 1 ? '' : 's'} since it was last started` : '',
            statusData.substate && statusData.state ? `systemd: ${statusData.state} (${statusData.substate})` : '',
        ].filter(Boolean).join('\n');
        sub.classList.toggle('has-restarts', restarts > 0);
        sub.classList.toggle('is-warn', !!health);
    }
    setSwitch(toggle, isRunning);
    if (detailsContext && detailsContext.kind === 'svc' && detailsContext.id === service) updateDetailsSubtitle();
}

const serviceInfo = {}; // id -> last status entry (since / restarts / state)

/** "3d 4h" from an epoch `since`, or '' when unknown */
function uptimeText(since) {
    if (!since) return '';
    return C.formatDuration(Math.max(0, Date.now() / 1000 - since));
}

/** "Radio disconnected for 3d 4h" from a service's health problem */
function healthText(health) {
    const summary = health.summary || 'Unhealthy';
    const forHow = uptimeText(health.since);
    return forHow ? `${summary} for ${forHow}` : summary;
}

/** Enabled services that are running but report a health problem */
function degradedServices(visible) {
    return visible.filter(s => serviceStatus[s.id] && serviceDegraded[s.id]);
}

async function toggleService(service) {
    const toggle = document.getElementById(`${service}-toggle`);
    if (!toggle || toggle.classList.contains('disabled') || toggle.classList.contains('pending')) return;

    const svc = servicesConfig.find(s => s.id === service) || { id: service };
    const isActive = toggle.classList.contains('active');
    const action = isActive ? 'stop' : 'start';

    if (action === 'stop' && confirmStopsEnabled()) {
        const viaTailscale = ServiceLinks.utils.isTailscaleHost(window.location.hostname);
        const isTailscale = /tailscale/i.test(`${svc.id} ${svc.service_name || ''}`);
        const ok = await C.confirm({
            title: `Stop ${displayName(svc)}?`,
            body: isTailscale && viaTailscale
                ? 'You are viewing this dashboard over Tailscale. Stopping it cuts off your own connection, and you will need local access to start it again. To bounce it, use the restart button next to the switch instead.'
                : `The ${svc.service_name || svc.id} service will be stopped until you start it again.`,
            confirmLabel: 'Stop service',
        });
        if (!ok) return;
    }

    toggle.classList.add('disabled', 'pending');
    pendingServiceOps[service] = action;
    setText(`${service}-status`, action === 'start' ? 'Starting…' : 'Stopping…');

    try {
        const result = await C.postJSON(`/api/control/${service}`, { action }, 60000);
        if (result && result.success) {
            // Fetch updated status for faster feedback.
            // Pending state stays until updateServiceUI sees the expected state.
            fetchInitialStatus();
        } else {
            throw new Error((result && result.error) || 'request failed');
        }
    } catch (error) {
        delete pendingServiceOps[service];
        toggle.classList.remove('disabled', 'pending');
        C.toast(`Couldn't ${action} ${displayName(svc)}: ${error.message}`, 'error');
        fetchInitialStatus();
    }
}

// ---- details modal (services + machines): Status (systemctl status) + Logs (journal)
let detailsContext = null; // {kind, id, view}
let logsFollowTimer = null;
let lastLogText = '';

function updateDetailsSubtitle() {
    const subtitle = document.getElementById('modal-subtitle');
    if (!subtitle || !detailsContext) return;
    if (detailsContext.kind === 'rm') {
        setText(subtitle, machineStatus[detailsContext.id] ? 'Online' : 'Offline');
        return;
    }
    if (detailsContext.kind === 'ms') {
        const { key, machine, svc } = machineService(detailsContext.id);
        const st = machineServiceStatus(key);
        setText(subtitle, `${displayName(machine)} · ${machineServiceText(svc, st, machineInfo[machine.id])}`);
        document.getElementById('modal-restart').hidden = !(svc.control && st && st.running);
        return;
    }
    const svc = servicesConfig.find(s => s.id === detailsContext.id) || {};
    const st = serviceInfo[detailsContext.id] || {};
    const bits = [svc.service_name || detailsContext.id];
    if (serviceDegraded[detailsContext.id]) bits.push(healthText(serviceDegraded[detailsContext.id]));
    if (st.running) bits.push(st.since ? `up ${uptimeText(st.since)}` : 'running');
    else if (st.state) bits.push(st.state);
    if (st.restarts) bits.push(`${st.restarts} auto-restart${st.restarts === 1 ? '' : 's'}`);
    setText(subtitle, bits.join(' · '));
}

function machineServiceUrl(key) {
    return `/api/remote_machine/${key.replace('/', '/service/')}`;
}

async function loadDetails() {
    if (!detailsContext) return;
    if (detailsContext.view === 'logs') return loadLogs(true);
    const { kind, id } = detailsContext;
    const output = document.getElementById('modal-output');
    output.textContent = 'Loading…';
    const url = kind === 'rm' ? `/api/remote_machine/details/${id}` : kind === 'ms' ? `${machineServiceUrl(id)}/details` : `/api/service/details/${id}`;
    try {
        const data = await C.fetchJSON(url, {}, 30000);
        output.textContent = data.success ? data.output : `Error: ${data.error}`;
    } catch (error) {
        output.textContent = `Error: failed to fetch details\n${error.message}`;
    }
}

const LOG_ERROR_RE = /\b(error|fail(ed|ure)?|fatal|critical|panic|denied|segfault|traceback)\b/i;
const LOG_WARN_RE = /\b(warn(ing)?|deprecated|timeout|timed out|retry(ing)?)\b/i;

function renderLogs(text) {
    const output = document.getElementById('modal-output');
    const filter = (document.getElementById('logs-filter').value || '').toLowerCase().trim();
    const atBottom = output.scrollHeight - output.scrollTop - output.clientHeight < 12;
    const lines = (text || '').split('\n').filter(l => l.length && !/^-- (No entries|Logs begin)/.test(l));
    const shown = filter ? lines.filter(l => l.toLowerCase().includes(filter)) : lines;
    C.clear(output);
    if (!shown.length) {
        output.appendChild(h('span.log-empty', { text: lines.length ? 'No lines match the filter.' : 'No log entries.' }));
        return;
    }
    const frag = document.createDocumentFragment();
    shown.forEach(line => {
        // "2026-11-28T16:27:11-0700 smbd[26322]: message"
        const m = /^(\S+)\s(.*)$/.exec(line);
        const cls = LOG_ERROR_RE.test(line) ? 'log-line is-error' : LOG_WARN_RE.test(line) ? 'log-line is-warn' : 'log-line';
        const row = h('span', { class: cls });
        if (m && /^\d{4}-\d\d-\d\dT/.test(m[1])) {
            const d = new Date(m[1].replace(/([+-]\d\d)(\d\d)$/, '$1:$2'));
            row.append(h('span.log-ts', { text: isNaN(d) ? m[1] : d.toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit', second: '2-digit' }) }), ' ', m[2]);
        } else {
            row.textContent = line;
        }
        frag.append(row, '\n');
    });
    output.appendChild(frag);
    if (atBottom || !output.dataset.scrolled) {
        output.scrollTop = output.scrollHeight;
        output.dataset.scrolled = '1';
    }
}

async function loadLogs(showLoading) {
    if (!detailsContext || detailsContext.kind === 'rm') return;
    const { kind, id } = detailsContext;
    const output = document.getElementById('modal-output');
    if (showLoading) {
        output.textContent = 'Loading logs…';
        delete output.dataset.scrolled;
    }
    const lines = document.getElementById('logs-lines').value;
    const priority = document.getElementById('logs-priority').value;
    const params = new URLSearchParams({ lines });
    if (priority && kind === 'svc') params.set('priority', priority);
    try {
        const base = kind === 'ms' ? machineServiceUrl(id) : `/api/service/${encodeURIComponent(id)}`;
        const data = await C.fetchJSON(`${base}/logs?${params}`, {}, 35000);
        if (!detailsContext || detailsContext.view !== 'logs' || detailsContext.id !== id) return;
        lastLogText = data.output || '';
        renderLogs(lastLogText);
    } catch (error) {
        output.textContent = `Couldn't read the log: ${error.message}`;
    }
}

function setLogsFollow(on) {
    setSwitch(document.getElementById('logs-follow'), on);
    clearInterval(logsFollowTimer);
    logsFollowTimer = on ? setInterval(() => {
        if (C.isModalOpen('serviceModal') && detailsContext && detailsContext.view === 'logs' && !document.hidden) loadLogs(false);
    }, 5000) : null;
}

function setDetailsView(view) {
    if (!detailsContext) return;
    detailsContext.view = view;
    document.querySelectorAll('#details-tabs [data-view]').forEach(b => b.setAttribute('aria-pressed', b.dataset.view === view ? 'true' : 'false'));
    document.getElementById('logs-toolbar').hidden = view !== 'logs';
    if (view !== 'logs') setLogsFollow(false);
    if (!document.getElementById('details-tabs').hidden) C.store.set('cockpit.detailsView', view);
    loadDetails();
}

function openDetails(kind, id, view) {
    const item = kind === 'rm' ? remoteMachinesConfig.find(m => m.id === id)
        : kind === 'ms' ? machineService(id).svc
        : servicesConfig.find(s => s.id === id);
    const hasLogs = kind === 'svc' || (kind === 'ms' && item.logs);
    detailsContext = { kind, id, view: hasLogs ? view || C.store.get('cockpit.detailsView') || 'status' : 'status' };
    setText('modal-title', item ? displayName(item) : id);
    const chip = document.getElementById('modal-icon');
    C.clear(chip).appendChild(icon(kind === 'rm' ? 'pc' : serviceIconName(item || { id })));
    document.getElementById('modal-restart').hidden = kind !== 'svc';
    document.getElementById('details-tabs').hidden = !hasLogs;
    document.getElementById('logs-priority').hidden = kind !== 'svc';
    document.getElementById('logs-filter').value = '';
    updateDetailsSubtitle();
    C.openModal('serviceModal');
    setDetailsView(detailsContext.view);
}

function showServiceDetails(service, view) { openDetails('svc', service, view); }

const sleep = (ms) => new Promise(r => setTimeout(r, ms));

/**
 * Restart a service. `systemctl restart` blocks until the unit is back, so a
 * successful response means it's done. Restarting the service the page is
 * being reached through (Tailscale, viewed over Tailscale) usually drops the
 * response itself: a lost connection is therefore not an error — we wait for
 * the tunnel to come back and confirm from the status instead.
 */
async function restartService(service) {
    const toggle = document.getElementById(`${service}-toggle`);
    const btn = document.getElementById(`${service}-restart`);
    if (!toggle || pendingServiceOps[service]) return;
    const svc = servicesConfig.find(s => s.id === service) || { id: service };
    const name = displayName(svc);
    const before = serviceInfo[service] || {};

    pendingServiceOps[service] = 'restart';
    toggle.classList.add('pending', 'disabled');
    if (btn) { btn.disabled = true; btn.classList.add('spinning'); }
    const modalBtn = detailsContext && detailsContext.id === service ? document.getElementById('modal-restart') : null;
    if (modalBtn) { modalBtn.disabled = true; modalBtn.classList.add('spinning'); }
    setText(`${service}-status`, 'Restarting…');

    let outcome = 'ok';
    let message = '';
    try {
        const result = await C.postJSON(`/api/control/${service}`, { action: 'restart' }, 60000);
        if (!result || !result.success) throw Object.assign(new Error((result && result.error) || 'request failed'), { refused: true });
    } catch (error) {
        if (error.refused || error.status) {
            outcome = 'failed';
            message = error.message;
        } else {
            // network error / timeout: the restart probably cut our own connection
            outcome = 'unknown';
            setText(`${service}-status`, 'Restarting… reconnecting');
        }
    }

    if (outcome === 'unknown') {
        // Poll until the server answers again, then judge from the unit's state
        for (let i = 0; i < 30; i++) {
            await sleep(2000);
            try {
                const status = await C.fetchJSON('/api/status', {}, 4000);
                const st = status[service];
                if (st && st.running && (!before.since || !st.since || st.since > before.since)) {
                    outcome = 'ok';
                } else if (st && !st.running) {
                    outcome = 'failed';
                    message = 'it is not running after the restart';
                } else {
                    outcome = 'ok'; // running; uptime unknown
                }
                break;
            } catch (e) { /* still unreachable */ }
        }
        if (outcome === 'unknown') {
            outcome = 'failed';
            message = 'the server has not come back yet';
        }
    }

    delete pendingServiceOps[service];
    toggle.classList.remove('pending');
    setTimeout(() => toggle.classList.remove('disabled'), 800);
    if (btn) btn.classList.remove('spinning');
    if (modalBtn) { modalBtn.disabled = false; modalBtn.classList.remove('spinning'); }
    if (outcome === 'ok') {
        C.toast(`${name} restarted`, 'success', 2500);
        if (detailsContext && detailsContext.id === service) setTimeout(loadDetails, 600);
    } else {
        C.toast(`Couldn't restart ${name}: ${message}`, 'error', 7000);
    }
    fetchInitialStatus();
}

async function restartFromDetails() {
    if (detailsContext) ENTITY_KINDS[detailsContext.kind].restart(detailsContext.id);
}

// ============================================================ remote machines
async function loadRemoteMachines() {
    try {
        remoteMachinesConfig = await C.fetchJSON('/api/remote_machines');
    } catch (error) {
        console.error('Error loading remote machines:', error);
        remoteMachinesConfig = [];
    }
}

function renderRemoteMachines(grid) {
    // A watched machine is a card of its own; the others are a tile, or rows of their group's card
    watchedMachines().forEach(m => grid.appendChild(buildMachineCard(m)));
    const { ungrouped, groups } = groupBy(remoteMachinesConfig.filter(m => !m.watch));
    ungrouped.forEach(m => grid.appendChild(buildEntityTile('rm', m, 'pc')));
    groups.forEach((items, name) => {
        if (items.length === 1) {
            grid.appendChild(buildEntityTile('rm', items[0], 'pc', name));
            return;
        }
        const gid = `rmgroup:${slug(name)}`;
        const { card, list, summary } = makeGroupCard(gid, name, 'pc', 6);
        card.dataset.groupKind = 'machines';
        card._summary = summary;
        card._ids = items.map(m => m.id);
        items.forEach(m => list.appendChild(buildEntityRow('rm', m, 'pc')));
        grid.appendChild(card);
        attachRowSorting(list, gid);
    });
}

const restartSawOffline = {};   // machineId -> saw it offline during a restart
const remoteOpTimers = {};      // machineId -> timeout for "never came back"

/** Clear a remote-machine operation's pending UI (success, failure or timeout). */
function finishRemoteMachineOp(machineId) {
    delete pendingRemoteMachineOps[machineId];
    delete restartSawOffline[machineId];
    clearTimeout(remoteOpTimers[machineId]);
    delete remoteOpTimers[machineId];
    const toggle = document.getElementById(`rm-${machineId}-toggle`);
    if (toggle) {
        toggle.classList.remove('pending');
        setTimeout(() => toggle.classList.remove('disabled'), 1500);
    }
    const btn = document.getElementById(`rm-${machineId}-restart`);
    if (btn) {
        btn.classList.remove('spinning');
        btn.disabled = !machineStatus[machineId];
    }
}

/** Machine progress messages arrive in caps ("PLUG ON — BOOTING..."): show them in sentence case. */
function sentenceCase(message) {
    const words = String(message || '').replace(/\.\.\.$/, '…').split(/(\s+)/);
    const out = words.map(w => (/\d/.test(w) || /^(SSH|PC|OK)$/.test(w) ? w : w.toLowerCase())).join('');
    return out.charAt(0).toUpperCase() + out.slice(1);
}

/**
 * Restart a remote machine: the full graceful-off sequence (SSH shutdown,
 * wait for power to go idle, plug off), 5s, then power on. The server refuses
 * to power back on if the shutdown didn't complete (e.g. an update was still
 * running), and reports that as a 'failed' progress event.
 */
async function restartRemoteMachine(machineId) {
    const toggle = document.getElementById(`rm-${machineId}-toggle`);
    const btn = document.getElementById(`rm-${machineId}-restart`);
    if (!toggle || pendingRemoteMachineOps[machineId]) return;
    const machine = remoteMachinesConfig.find(m => m.id === machineId) || { id: machineId };
    if (confirmStopsEnabled()) {
        const ok = await C.confirm({
            title: `Restart ${displayName(machine)}?`,
            body: 'It will shut down over SSH and be powered off at its smart plug once idle, then powered back on after 5 seconds. Unsaved work on it will be lost.',
            confirmLabel: 'Restart',
        });
        if (!ok) return;
    }
    pendingRemoteMachineOps[machineId] = 'restart';
    restartSawOffline[machineId] = false;
    toggle.classList.add('disabled', 'pending');
    if (btn) { btn.disabled = true; btn.classList.add('spinning'); }
    setText(`rm-${machineId}-status`, 'Restarting…');
    try {
        const result = await C.postJSON(`/api/remote_machine/control/${machineId}`, { action: 'restart' }, 30000);
        if (!result || !result.success) throw new Error((result && result.error) || 'request failed');
    } catch (error) {
        finishRemoteMachineOp(machineId);
        C.toast(`Couldn't restart ${displayName(machine)}: ${error.message}`, 'error');
        fetchInitialStatus();
    }
}

async function toggleRemoteMachine(machineId) {
    const toggle = document.getElementById(`rm-${machineId}-toggle`);
    if (!toggle || toggle.classList.contains('disabled') || toggle.classList.contains('pending')) return;
    const machine = remoteMachinesConfig.find(m => m.id === machineId) || { id: machineId };

    const isActive = toggle.classList.contains('active');
    const action = isActive ? 'stop' : 'start';

    if (action === 'stop' && confirmStopsEnabled()) {
        const ok = await C.confirm({
            title: `Shut down ${displayName(machine)}?`,
            body: 'It will be shut down over SSH and then powered off at its smart plug. Unsaved work on it will be lost.',
            confirmLabel: 'Shut down',
        });
        if (!ok) return;
    }

    toggle.classList.add('disabled', 'pending');
    pendingRemoteMachineOps[machineId] = action;
    setText(`rm-${machineId}-status`, action === 'start' ? 'Powering on…' : 'Shutting down…');

    try {
        const result = await C.postJSON(`/api/remote_machine/control/${machineId}`, { action }, 120000);
        if (!result || !result.success) throw new Error((result && result.error) || 'request failed');
    } catch (error) {
        delete pendingRemoteMachineOps[machineId];
        toggle.classList.remove('disabled', 'pending');
        C.toast(`Couldn't ${action === 'start' ? 'power on' : 'shut down'} ${displayName(machine)}: ${error.message}`, 'error');
    }
}

function updateRemoteMachineUI(machineId, statusData) {
    if (!document.getElementById(`rm-${machineId}-status`)) return;
    const toggle = document.getElementById(`rm-${machineId}-toggle`);   // none with `control: false`
    const isRunning = typeof statusData === 'boolean' ? statusData : !!statusData.running;
    machineStatus[machineId] = isRunning;

    const restartBtn = document.getElementById(`rm-${machineId}-restart`);
    const op = pendingRemoteMachineOps[machineId];
    if (restartBtn && !op) restartBtn.disabled = !isRunning;

    if (op === 'restart') {
        // off first, then back on: done once it's online again after being seen offline
        if (!isRunning) restartSawOffline[machineId] = true;
        if (!(isRunning && restartSawOffline[machineId])) return; // progress messages own the status text
        finishRemoteMachineOp(machineId);
    } else if (op) {
        const expectedRunning = op === 'start';
        if (isRunning === expectedRunning) {
            delete pendingRemoteMachineOps[machineId];
            toggle.classList.remove('pending');
            setTimeout(() => toggle.classList.remove('disabled'), 1500);
        } else {
            return; // progress messages own the status text meanwhile
        }
    } else if (toggle) {
        toggle.classList.remove('pending', 'disabled');
    }

    // Smart-plug wattage, when the machine has a plug and a reading has landed.
    // Polled on a slower cadence than online status, so it may lag by ~15s.
    const watts = (statusData && typeof statusData === 'object') ? statusData.watts : null;
    const wattsStr = (typeof watts === 'number') ? ` · ${watts.toFixed(1)} W` : '';
    // A watched one says how long it's been up, like its services below it
    const stats = isRunning && machineInfo[machineId] && machineInfo[machineId].stats;
    const state = stats && stats.booted ? `Up ${uptimeText(stats.booted)}` : isRunning ? 'Online' : 'Offline';
    if (typeof watts === 'number') pushEntitySample(`rm-${machineId}`, watts);
    setEntityState(`rm-${machineId}`, isRunning ? 'ok' : 'bad', `${state}${wattsStr}`);
    if (toggle) setSwitch(toggle, isRunning);
}

// ============================================================ devices (media players, ...)
// A thin pluggable framework: each device has a `type` that maps to a renderer
// and an updater. BluOS is the first type; add a type here + a backend handler
// to support a new kind of device.

// Per-device volume slew state for the rate-limited ("lowpass") slider:
//   applied  = volume actually sent to / echoed from the device
//   intended = latest raw slider position from the user
//   dragging = true between drag-start and release
//   sending  = true while a volume POST is in flight (keeps steps in lockstep)
const deviceVolumeState = {};

// Optimistic playback state so play/pause feels instant. We flip the icon
// immediately and ignore contradicting status polls for a short hold window
// (the device can take a moment to report its new state).
const devicePlayback = {}; // id -> { playing: bool, holdUntil: number }

function deviceById(id) {
    return devicesConfig.find(d => d.id === id);
}

function formatTime(totalSeconds) {
    const s = Math.max(0, Math.floor(totalSeconds || 0));
    const m = Math.floor(s / 60);
    return `${m}:${String(s % 60).padStart(2, '0')}`;
}

async function loadDevices() {
    try {
        devicesConfig = await C.fetchJSON('/api/devices');
    } catch (error) {
        console.error('Error loading devices:', error);
        devicesConfig = [];
    }
}

// Renderer / updater registries — keyed by device `type`.
const DEVICE_RENDERERS = { bluos: renderBluosTile };
const DEVICE_UPDATERS = { bluos: updateBluosTile };

function renderDevices(grid) {
    const { ungrouped, groups } = groupBy(devicesConfig);
    ungrouped.forEach(d => grid.appendChild(buildDeviceTile(d)));
    groups.forEach((items, name) => {
        items.forEach(d => grid.appendChild(buildDeviceTile(d, name)));
    });
}

function buildDeviceTile(device, groupName) {
    const renderer = DEVICE_RENDERERS[device.type];
    if (renderer) return renderer(device, groupName);
    // Fallback for an unknown/unsupported device type
    const card = makeWidget(`dev:${device.id}`, 4, '', displayName(device));
    card.appendChild(h('div.card-body', emptyState('alert-triangle', displayName(device), `Unsupported device type: ${device.type}`)));
    return card;
}

function renderBluosTile(device, groupName) {
    const id = device.id;
    const card = makeWidget(`dev:${id}`, 6, 'media-card', displayName(device));
    card.id = `device-${id}`;

    const backdrop = h('div.media-backdrop', { id: `device-${id}-backdrop`, 'aria-hidden': 'true' });

    const art = h('img', { id: `device-${id}-art`, alt: 'Album art', hidden: true, decoding: 'async' });
    art.addEventListener('error', () => { art.hidden = true; });
    art.addEventListener('load', () => { art.hidden = false; });
    const artWrap = h('div.media-art', h('div.media-art-placeholder', icon('music')), art);

    // Library: a search field that suggests as you type (MediaLibrary.attachQuick),
    // and the button that opens the browser (at the results, if something's typed)
    let search = null;
    if (device.library) {
        const quickInput = h('input.input.media-quick-input', {
            type: 'search', id: `device-${id}-quick`, placeholder: 'Search library', autocomplete: 'off',
            autocapitalize: 'off', spellcheck: 'false', enterkeyhint: 'search', 'aria-label': `Search ${displayName(device)} library`,
        });
        let quick = null;
        search = h('div.media-search', quickInput,
            h('button.btn.btn-ghost.btn-icon.btn-sm.media-library-btn', {
                type: 'button', id: `device-${id}-library`, 'aria-label': 'Browse and search the library', title: 'Browse & search the library',
                onclick: () => {
                    const q = quick ? quick.text() : '';
                    if (quick) quick.close();
                    openLibrary(id, false, q ? { q, searchKey: quick.searchKey() } : null);
                },
            }, icon('search')));
        if (window.MediaLibrary) {
            quick = MediaLibrary.attachQuick(quickInput, {
                deviceId: id,
                anchor: search,
                open: (at) => openLibrary(id, false, at),
                onStatus: (status) => updateDeviceTile(id, status),
            });
        }
    }

    const head = h('div.card-head',
        // as wide as the artwork, so the search starts where the controls do
        h('div.media-head-id',
            h('span.icon-chip', icon('music')),
            h('div.card-title', h('div.title-stack',
                groupName ? h('span.eyebrow', { text: groupName }) : null,
                h('span', { text: displayName(device) })))),
        search,
        h('div.card-actions',
            h('span.chip', h('span.dot', { id: `device-${id}-indicator` }), h('span', { id: `device-${id}-state`, text: 'Connecting' }))));

    const title = h('div.media-title', { id: `device-${id}-title`, text: '—' });
    const artist = h('div.media-artist', { id: `device-${id}-artist` });

    // Seek bar
    const seek = h('input.range.media-seek', { type: 'range', id: `device-${id}-seek`, min: '0', max: '100', value: '0', 'aria-label': 'Seek' });
    const seekRow = h('div.media-seek-row',
        h('span.media-time', { id: `device-${id}-elapsed`, text: '0:00' }),
        seek,
        h('span.media-time', { id: `device-${id}-total`, text: '0:00' }));

    // While the user drags the seek bar, suppress status overwrites; commit on release.
    const seekStart = () => { seek.dataset.seeking = '1'; };
    seek.addEventListener('pointerdown', seekStart);
    seek.addEventListener('touchstart', seekStart, { passive: true });
    seek.addEventListener('input', () => {
        setRangeFill(seek);
        setText(`device-${id}-elapsed`, formatTime(parseInt(seek.value, 10)));
    });
    seek.addEventListener('change', () => {
        seek.dataset.seeking = '';
        deviceCommand(id, 'seek', parseInt(seek.value, 10));
    });

    // Transport controls
    const playBtn = h('button.media-btn.media-play', { type: 'button', id: `device-${id}-play`, 'aria-label': 'Play', onclick: () => toggleBluosPlay(id) });
    setPlayIcon(playBtn, false);
    const controls = h('div.media-controls',
        h('button.media-btn', { type: 'button', 'aria-label': 'Previous track', onclick: () => deviceCommand(id, 'prev') }, icon('skip-back')),
        playBtn,
        h('button.media-btn', { type: 'button', 'aria-label': 'Next track', onclick: () => deviceCommand(id, 'next') }, icon('skip-forward')));

    // Volume (rate-limited / lowpass, capped at volume_max)
    const volume = h('input.range.media-volume', {
        type: 'range', id: `device-${id}-volume`, min: '0',
        max: String(device.volume_max != null ? device.volume_max : 60), value: '0', 'aria-label': 'Volume',
    });
    const volVal = h('span.media-vol-val.tnum', { id: `device-${id}-vol-val`, text: '0' });
    const volRow = h('div.media-volume-row', icon('volume-low'), volume, volVal);
    setupVolumeSlew(device, volume, volVal);

    card.append(backdrop, head, h('div.card-body.media-body',
        artWrap,
        h('div.media-info', h('div.media-text', title, artist), seekRow, controls, volRow)));
    return card;
}

function setRangeFill(range) {
    const min = parseFloat(range.min) || 0;
    const max = parseFloat(range.max) || 100;
    const v = parseFloat(range.value) || 0;
    range.style.setProperty('--fill', `${max > min ? ((v - min) / (max - min)) * 100 : 0}%`);
}

// Rate-limited ("lowpass") volume — "release stops the climb".
// While dragging, the thumb stays under the finger (where you're reaching)
// and the fill is the real volume, climbing toward it at the capped step rate;
// the stretch between them is drawn faint. On release the climb freezes where
// it got to and the thumb flies back to the real volume over VOLUME_FLY_MS
// (eased) instead of jumping, so an errant fling can't blast the stereo and
// the slider never claims a level it isn't at once you let go.
const VOLUME_FLY_MS = 500;

function setupVolumeSlew(device, slider, valLabel) {
    const id = device.id;
    const state = {
        applied: 0,
        intended: 0,
        dragging: false,
        sending: false,
        slider,
        valLabel,
        maxStep: device.volume_max_step || 2,
        flight: null,
    };
    deviceVolumeState[id] = state;

    // Solid fill up to the lower of the real volume and the thumb, faint up to
    // the higher (.media-volume in dashboard.css). Writes only what changed, so
    // a status poll with nothing new touches nothing.
    const vars = {};
    const setVar = (name, value) => {
        if (vars[name] === value) return;
        vars[name] = value;
        slider.style.setProperty(name, value);
    };
    const paint = () => {
        const max = parseFloat(slider.max) || 100;
        const pct = (v) => `${Math.max(0, Math.min(100, (v / max) * 100)).toFixed(2)}%`;
        const thumb = parseFloat(slider.value) || 0;
        setVar('--fill', pct(state.applied));
        setVar('--fill-lo', pct(Math.min(state.applied, thumb)));
        setVar('--fill-hi', pct(Math.max(state.applied, thumb)));
        const label = String(state.applied);
        if (valLabel.textContent !== label) valLabel.textContent = label;
    };
    const showThumb = (v) => {
        if (slider.value !== String(v)) slider.value = String(v);
    };

    const stopFlight = () => {
        const f = state.flight;
        if (!f) return;
        state.flight = null;
        cancelAnimationFrame(f.raf);
        clearTimeout(f.timer);
        slider.step = '1';
    };
    const land = () => {
        if (!state.flight) return;
        stopFlight();
        showThumb(state.applied);
        paint();
    };
    const flyBack = () => {
        stopFlight();
        const from = parseFloat(slider.value) || 0;
        const reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        if (Math.abs(from - state.applied) < 1 || reduce) {
            showThumb(state.applied);
            paint();
            return;
        }
        slider.step = 'any';   // glide through fractional positions, not 1-step jumps
        const t0 = performance.now();
        const f = state.flight = { raf: 0, timer: 0 };
        const step = () => {
            if (state.flight !== f) return;
            const t = Math.min(1, (performance.now() - t0) / VOLUME_FLY_MS);
            const eased = 1 - Math.pow(1 - t, 3);
            // aimed at the live value, so a status update mid-flight just steers it
            slider.value = String(from + (state.applied - from) * eased);
            paint();
            if (t < 1) f.raf = requestAnimationFrame(step);
            else land();
        };
        f.raf = requestAnimationFrame(step);
        f.timer = setTimeout(land, VOLUME_FLY_MS + 200);   // rAF stalls in a background tab
    };

    // A status from the player (dashboard.js only calls this while the user
    // isn't dragging and no volume send is in flight).
    state.reflect = (v) => {
        state.applied = v;
        state.intended = v;
        if (!state.flight) showThumb(v);
        paint();
    };

    const startDrag = () => {
        stopFlight();          // grabbed mid-flight: the finger takes over
        state.dragging = true;
    };
    slider.addEventListener('pointerdown', startDrag);
    slider.addEventListener('touchstart', startDrag, { passive: true });
    slider.addEventListener('keydown', stopFlight);

    slider.addEventListener('input', () => {
        // Capture the target only; the tick decides how fast `applied` follows.
        state.intended = Math.round(parseFloat(slider.value) || 0);
        paint();
        if (!state.dragging) {
            // keyboard arrows: no drag in progress, so step the same capped amount
            state.dragging = true;
            setTimeout(() => endDrag(), (device.volume_tick_ms || 250) * 2);
        }
    });

    const endDrag = () => {
        if (!state.dragging) return;   // pointerup, touchend and mouseup all land here
        state.dragging = false;
        state.intended = state.applied;    // freeze the climb where it reached
        flyBack();
    };
    slider.addEventListener('pointerup', endDrag);
    slider.addEventListener('touchend', endDrag);
    slider.addEventListener('mouseup', endDrag);
    slider.addEventListener('pointercancel', endDrag);
    // A release off the slider ends the drag too, so the climb can't run on
    window.addEventListener('pointerup', endDrag);
    window.addEventListener('pointercancel', endDrag);

    const tickMs = device.volume_tick_ms || 250;
    state.tick = setInterval(() => {
        if (!state.dragging || state.sending || state.applied === state.intended) return;
        const dir = state.intended > state.applied ? 1 : -1;
        const step = Math.min(state.maxStep, Math.abs(state.intended - state.applied));
        state.applied += dir * step;
        paint();                 // the fill climbs toward the thumb
        sendVolume(id);
    }, tickMs);
    paint();
}

function sendVolume(id) {
    const state = deviceVolumeState[id];
    if (!state || state.sending) return;
    state.sending = true;
    const value = state.applied;
    fetch(`/api/device/${id}/command`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'volume', value }),
    }).catch(() => {}).finally(() => { state.sending = false; });
}

function setPlayIcon(playBtn, playing) {
    if (!playBtn) return;
    C.clear(playBtn).appendChild(icon(playing ? 'pause' : 'play'));
    playBtn.classList.toggle('is-play', !playing);
    playBtn.setAttribute('aria-label', playing ? 'Pause' : 'Play');
}

function setBluosPlaying(id, playing) {
    setPlayIcon(document.getElementById(`device-${id}-play`), playing);
    const indicator = document.getElementById(`device-${id}-indicator`);
    if (indicator) indicator.className = 'dot ' + (playing ? 'ok live' : 'warn');
    setText(`device-${id}-state`, playing ? 'Playing' : 'Paused');
    if (window.MediaLibrary) MediaLibrary.status(id, null, playing);
}

// Library browser (static/media-library.js): the player's library, TIDAL and
// other sources, with search. Its footer mirrors the tile's now-playing.
/** Open the library browser; `at` = {q, item, highlight, searchKey} opens it
 * at a search / an item (the tile's search field). */
function openLibrary(id, focusSearch, at) {
    const device = deviceById(id);
    if (!device || !device.library || !window.MediaLibrary) return;
    const pb = devicePlayback[id];
    MediaLibrary.open(device, {
        focusSearch: !!focusSearch,
        at: at || null,
        status: lastDeviceStatus[id] || null,
        playing: pb ? pb.playing : undefined,
        togglePlay: () => toggleBluosPlay(id),
        onStatus: (status) => updateDeviceTile(id, status),
    });
    if (devicesFolded()) lookAtDevices();       // its footer says what's playing
}

function toggleBluosPlay(id) {
    if (!watchingDevices()) {       // from the palette, with Devices folded: whether it's playing isn't known here
        deviceCommand(id, 'toggle');
        return;
    }
    const st = devicePlayback[id] || (devicePlayback[id] = { playing: false, holdUntil: 0 });
    const desired = !st.playing;
    st.playing = desired;
    st.holdUntil = Date.now() + 4000;       // hold optimistic state briefly
    setBluosPlaying(id, desired);           // instant feedback, no server wait
    // Explicit play/pause (not toggle) so the device acts in a single round-trip.
    deviceCommand(id, desired ? 'play' : 'pause');
}

async function deviceCommand(id, action, value) {
    const device = deviceById(id);
    const name = device ? displayName(device) : id;
    try {
        const body = { action };
        if (value !== undefined) body.value = value;
        const result = await C.postJSON(`/api/device/${id}/command`, body, 15000);
        if (result && result.success) {
            if (result.status) updateDeviceTile(id, result.status); // fast feedback
        } else {
            C.toast(`${name}: ${(result && result.error) || 'command failed'}`, 'error');
        }
    } catch (error) {
        C.toast(`${name}: ${error.message || 'command failed'}`, 'error');
    }
}

// Set text that gently scrolls back and forth (ping-pong marquee) when it's
// wider than its container; otherwise it stays put. Re-runs only when the
// text actually changes, so status polls don't restart the animation.
function setScrollingText(el, text) {
    text = text || '';
    let inner = el.querySelector('.media-marquee');
    if (!inner) {
        el.textContent = '';
        inner = document.createElement('span');
        inner.className = 'media-marquee';
        el.appendChild(inner);
    }
    if (inner.dataset.text === text) return; // unchanged — keep current animation
    inner.dataset.text = text;
    inner.textContent = text;
    el.title = text;
    if (inner._anim) { inner._anim.cancel(); inner._anim = null; }
    inner.style.transform = 'none';
    requestAnimationFrame(() => {
        const overflow = inner.scrollWidth - el.clientWidth;
        if (overflow > 4 && typeof inner.animate === 'function') {
            const pxPerSec = 28;                 // gentle speed
            const travel = Math.max(700, (overflow / pxPerSec) * 1000);
            const pause = 1400;                  // dwell at each end
            const total = (travel + pause) * 2;
            const at = (t) => t / total;
            inner._anim = inner.animate([
                { transform: 'translateX(0)', offset: 0 },
                { transform: 'translateX(0)', offset: at(pause) },
                { transform: `translateX(${-overflow}px)`, offset: at(pause + travel) },
                { transform: `translateX(${-overflow}px)`, offset: at(pause + travel + pause) },
                { transform: 'translateX(0)', offset: 1 },
            ], { duration: total, iterations: Infinity, easing: 'linear' });
        }
    });
}

function updateDeviceTile(id, status) {
    const device = deviceById(id);
    if (!device) return;
    const updater = DEVICE_UPDATERS[device.type];
    if (updater) updater(id, status, device);
}

function handleDeviceStatusUpdate(statusMap) {
    if (!statusMap) return;
    Object.keys(statusMap).forEach(id => updateDeviceTile(id, statusMap[id]));
    updateDevicesSummary(statusMap);
}

function updateBluosTile(id, s) {
    const indicator = document.getElementById(`device-${id}-indicator`);
    if (!indicator) return; // tile not rendered yet
    const card = document.getElementById(`device-${id}`);
    const titleEl = document.getElementById(`device-${id}-title`);
    const artistEl = document.getElementById(`device-${id}-artist`);
    const playBtn = document.getElementById(`device-${id}-play`);
    const seek = document.getElementById(`device-${id}-seek`);
    const art = document.getElementById(`device-${id}-art`);
    const backdrop = document.getElementById(`device-${id}-backdrop`);
    const volume = document.getElementById(`device-${id}-volume`);

    if (!s || s.online === false) {
        indicator.className = 'dot bad';
        setText(`device-${id}-state`, 'Offline');
        if (titleEl) setScrollingText(titleEl, 'Player offline');
        if (artistEl) setScrollingText(artistEl, '');
        setPlayIcon(playBtn, false);
        if (card) card.classList.add('is-offline');
        if (window.MediaLibrary) MediaLibrary.status(id, s || { online: false }, false);
        return;
    }
    if (card) card.classList.remove('is-offline');

    // Respect the optimistic play/pause hold so a stale poll can't revert the
    // icon right after a click; otherwise sync to the device's reported state.
    const pb = devicePlayback[id] || (devicePlayback[id] = { playing: s.playing, holdUntil: 0 });
    let playing = s.playing;
    if (Date.now() < pb.holdUntil) {
        playing = pb.playing;
    } else {
        pb.playing = s.playing;
    }

    indicator.className = 'dot ' + (playing ? 'ok live' : 'warn');
    setText(`device-${id}-state`, playing ? 'Playing' : (s.state === 'stop' ? 'Stopped' : 'Paused'));
    if (window.MediaLibrary) MediaLibrary.status(id, s, playing);
    if (titleEl) setScrollingText(titleEl, s.title || 'Nothing playing');
    if (artistEl) setScrollingText(artistEl, [s.artist, s.album].filter(Boolean).join(' — '));
    setPlayIcon(playBtn, playing);

    // Seek bar — don't fight an active drag. Disable when the source/track
    // doesn't support seeking (BluOS reports canSeek=0).
    if (seek) {
        seek.disabled = s.can_seek === false;
        if (seek.dataset.seeking !== '1') {
            const totlen = s.totlen || 0;
            const secs = s.secs || 0;
            seek.max = String(totlen || 100);
            seek.value = String(totlen ? Math.min(secs, totlen) : secs);
            setRangeFill(seek);
            setText(`device-${id}-elapsed`, formatTime(secs));
            setText(`device-${id}-total`, totlen ? formatTime(totlen) : '—');
        }
    }

    // Album art — only swap when the track changes (avoids reload flicker)
    if (art) {
        const trackKey = `${s.title || ''}|${s.album || ''}|${s.image || ''}`;
        if (art.dataset.trackKey !== trackKey) {
            art.dataset.trackKey = trackKey;
            if (s.image) {
                const src = `/api/device/${id}/art?ts=${encodeURIComponent(trackKey)}`;
                art.src = src;
                if (backdrop) backdrop.style.backgroundImage = `url("${src}")`;
            } else {
                art.removeAttribute('src');
                art.hidden = true;
                if (backdrop) backdrop.style.backgroundImage = '';
            }
        }
    }

    // Volume — reflect the device value only when the user isn't controlling it
    const vstate = deviceVolumeState[id];
    if (volume && vstate && !vstate.dragging && !vstate.sending) {
        vstate.reflect(s.volume != null ? s.volume : 0);
    }
}

async function fetchInitialDeviceStatus() {
    if (!devicesConfig.length) return;
    try {
        handleDeviceStatusUpdate(await C.fetchJSON('/api/devices/status'));
    } catch (error) {
        console.error('Error fetching device status:', error);
    }
}

// ---- asked only while somebody looks (utils/onlookers.py on the server)

const devicesFolded = () => document.getElementById('section-devices').classList.contains('collapsed');

/** Whether this page shows how the machines and players are: not in the
 * background, nor with Devices folded, unless something still waits to hear. */
function watchingDevices() {
    if (document.visibilityState !== 'visible' || !(devicesConfig.length || remoteMachinesConfig.length)) return false;
    return !devicesFolded() || C.isModalOpen('libraryModal')
        || Object.keys(pendingRemoteMachineOps).length > 0 || Object.keys(machineServiceOps).length > 0;
}

/** "Somebody's looking": they're asked from now on, for 50 s at a time. */
async function lookAtDevices() {
    if (!watchingDevices()) return;
    try {
        const now = await C.fetchJSON('/api/devices/look');
        handleDeviceStatusUpdate(now.players);
        handleMachineStatus(now.machines);
    } catch (error) {
        console.error('Error looking at the devices:', error);
    }
}
const keepLooking = () => { if (watchingDevices() && socket.connected) socket.emit('look_at_devices'); };
setInterval(keepLooking, 20000);

/** Nobody asked for a while: a machine that was off may be on by now, so its
 * switch waits for the next answer (Start cycles the power). */
function forgetMachines() {
    remoteMachinesConfig.forEach(m => {
        if (pendingRemoteMachineOps[m.id]) return;
        delete machineStatus[m.id];
        if (lastStatus) delete lastStatus[`rm_${m.id}`];
        const toggle = document.getElementById(`rm-${m.id}-toggle`), restart = document.getElementById(`rm-${m.id}-restart`);
        if (toggle) toggle.classList.add('disabled');
        if (restart) restart.disabled = true;
    });
}

function onDevicesFolded(folded) {
    if (!folded) {
        forgetMachines();
        fetchInitialStatus();       // somebody else may be looking already
        lookAtDevices();
    }
    updateDevicesSummary();
}

/** A palette entry for something whose state isn't known: unfolds Devices and goes there. */
function showDevicesCommand(title, elementId) {
    return { group: 'Machines', icon: 'pc', title, subtitle: 'Opens Devices, to see how it is first', keywords: 'power on off shut down restart stop start',
        run: () => {
            if (devicesFolded()) document.querySelector('#section-devices .section-toggle').click();
            const el = document.getElementById(elementId);
            if (el) el.scrollIntoView({ block: 'center', behavior: 'smooth' });
        } };
}

let lastDeviceStatus = {};
function updateDevicesSummary(statusMap) {
    if (statusMap) lastDeviceStatus = Object.assign(lastDeviceStatus, statusMap);
    const onlineMachines = remoteMachinesConfig.filter(m => machineStatus[m.id]).length;
    const parts = [];
    const machines = remoteMachinesConfig.length;
    const folded = devicesFolded();     // then nobody asks, and what was true may not be
    const asked = !folded && remoteMachinesConfig.some(m => machineStatus[m.id] !== undefined);
    if (machines) parts.push(asked ? `${onlineMachines} of ${machines} machines online` : `${machines} machine${machines === 1 ? '' : 's'}`);
    const playing = devicesConfig.filter(d => lastDeviceStatus[d.id] && lastDeviceStatus[d.id].playing).length;
    const heard = !folded && devicesConfig.some(d => lastDeviceStatus[d.id]);
    if (devicesConfig.length) parts.push(heard && playing ? `${playing} playing` : `${devicesConfig.length} player${devicesConfig.length > 1 ? 's' : ''}${heard ? ' idle' : ''}`);
    setText('devices-summary', parts.join(' · '));
}

function renderDevicesSection() {
    const grid = document.getElementById('devices-grid');
    C.clear(grid);
    // Remote Machines first, then device tiles (media players, ...)
    renderRemoteMachines(grid);
    renderDevices(grid);
    placeMachineCards();
    const total = devicesConfig.length + remoteMachinesConfig.length;
    setText('devices-count', String(total));
    // Hide the whole section when nothing is registered
    document.getElementById('section-devices').classList.toggle('empty-hidden', total === 0);
    grids.devices = grids.devices || Layout.attach(grid, {
        key: 'devices',
        onResize: (el) => {
            // re-measure marquees after a width change
            el.querySelectorAll('.media-marquee').forEach(m => { m.dataset.text = ''; });
        },
    });
    grids.devices.apply();
}

// ============================================================ automations
async function loadAutomations() {
    let automations = [];
    try {
        const data = await C.fetchJSON('/api/automations');
        automations = data.automations || [];
    } catch (error) {
        console.error('Error loading automations:', error);
    }
    automations.forEach(auto => { automationConfigs[auto.name] = auto; });

    const grid = document.getElementById('automations-grid');
    C.clear(grid);
    const { ungrouped, groups } = groupBy(automations);
    ungrouped.forEach(auto => grid.appendChild(buildAutomationTile(auto)));
    groups.forEach((items, name) => {
        if (items.length === 1) {
            grid.appendChild(buildAutomationTile(items[0], name));
            return;
        }
        const gid = `autogroup:${slug(name)}`;
        const { card, list, summary } = makeGroupCard(gid, name, 'terminal', 6);
        card.dataset.groupKind = 'automations';
        card._summary = summary;
        card._ids = items.map(a => a.name);
        items.forEach(auto => list.appendChild(buildAutomationRow(auto)));
        grid.appendChild(card);
        attachRowSorting(list, gid);
    });
    if (!automations.length) {
        grid.appendChild(h('div.card.widget', { dataset: { widgetId: 'auto:empty', w: '12' } },
            emptyState('terminal', 'No automations configured', 'Add scripts in config/automation_config.json')));
    }
    setText('automations-count', String(automations.length));
    grids.automations = grids.automations || Layout.attach(grid, { key: 'automations' });
    grids.automations.apply();
    updateAutomationsSummary();
}

/** Run input + button + output console for one automation. */
function automationControls(auto) {
    const name = auto.name;
    const input = h('input.input.automation-args-input', {
        type: 'text', id: `${name}-args`, placeholder: 'Arguments (optional)',
        autocomplete: 'off', autocorrect: 'off', autocapitalize: 'off', spellcheck: 'false',
        'aria-label': `${displayName(auto)} arguments`, enterkeyhint: 'go',
    });
    input.value = auto.args || '';
    input.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
            e.preventDefault();
            runAutomation(name);
        } else if (e.key === 'ArrowUp') {
            e.preventDefault();
            navigateAutomationHistory(name, input, -1);
        } else if (e.key === 'ArrowDown') {
            e.preventDefault();
            navigateAutomationHistory(name, input, 1);
        }
    });
    const btn = h('button.btn.btn-primary.btn-icon.run-btn', {
        type: 'button', id: `${name}-btn`, title: 'Run', 'aria-label': `Run ${displayName(auto)}`,
        onclick: () => runAutomation(name),
    }, icon('play'));
    const status = h('span.chip.auto-status', { id: `${name}-status` }, h('span', { text: 'Ready' }));
    const outputText = h('pre.console', { id: `${name}-output-text` });
    outputText.addEventListener('dblclick', () => openAutomationOutputModal(name));
    const clearBtn = h('button.btn.btn-ghost.btn-xs', { type: 'button', id: `${name}-clear-btn`, onclick: () => clearAutomationOutput(name), title: 'Clear output' }, icon('trash'), 'Clear');
    const output = h('div.automation-output', { id: `${name}-output`, hidden: true },
        h('div.output-head',
            h('span.output-label', icon('terminal'), 'Output'),
            h('span.output-spacer'),
            h('button.btn.btn-ghost.btn-xs', { type: 'button', title: 'Copy output', onclick: () => copyText(automationClientOutput[name] || '') }, icon('copy'), 'Copy'),
            clearBtn,
            h('button.btn.btn-ghost.btn-xs', { type: 'button', title: 'Expand', onclick: () => openAutomationOutputModal(name) }, icon('maximize'))),
        outputText);
    const lastBtn = h('button.btn.btn-ghost.btn-icon.btn-sm.last-output-btn', {
        type: 'button', id: `${name}-last-btn`, title: 'Show last output', 'aria-label': 'Show last output', hidden: true,
        onclick: () => openAutomationOutputModal(name),
    }, icon('history'));
    return { input, btn, status, output, lastBtn };
}

function buildAutomationTile(auto, groupName) {
    const c = automationControls(auto);
    const card = makeWidget(`auto:${auto.name}`, 4, 'automation-tile', displayName(auto));
    card.append(
        h('div.card-head',
            h('span.icon-chip', { id: `${auto.name}-chip` }, icon('terminal')),
            h('div.card-title', h('div.title-stack',
                groupName ? h('span.eyebrow', { text: groupName }) : null,
                h('span', { text: displayName(auto), title: auto.script_path || '' }))),
            h('div.card-actions', c.lastBtn, c.status)),
        h('div.card-body', h('div.auto-run', c.input, c.btn), c.output));
    return card;
}

function buildAutomationRow(auto) {
    const c = automationControls(auto);
    return h('div.row.automation-row', { dataset: { rowId: `auto:${auto.name}` } },
        h('div.auto-row-grid',
            h('div.auto-row-name',
                h('span.row-title', { text: displayName(auto), title: auto.script_path || '' }),
                c.status, c.lastBtn),
            h('div.auto-run', c.input, c.btn)),
        c.output);
}

// Command history, persisted per automation (newest last)
function getHistory(name) {
    const list = C.store.getJSON(`cockpit.history.${name}`, []);
    return Array.isArray(list) ? list : [];
}

const automationHistoryIndex = {};   // name -> index (-1 = "new command" position)
const automationPendingInput = {};   // name -> unsent input stashed while browsing history

// Navigate through command history for automation args input
function navigateAutomationHistory(automationName, inputElement, direction) {
    const list = getHistory(automationName);
    if (list.length === 0) return;
    if (automationHistoryIndex[automationName] === undefined) automationHistoryIndex[automationName] = -1;
    const currentIndex = automationHistoryIndex[automationName];

    if (direction === -1) {
        // Save pending input when first entering history
        if (currentIndex === -1) automationPendingInput[automationName] = inputElement.value;
        const newIndex = currentIndex === -1 ? list.length - 1 : Math.max(0, currentIndex - 1);
        automationHistoryIndex[automationName] = newIndex;
        inputElement.value = list[newIndex];
    } else if (direction === 1) {
        if (currentIndex === -1) return; // Already at newest position
        const newIndex = currentIndex + 1;
        if (newIndex >= list.length) {
            automationHistoryIndex[automationName] = -1;
            inputElement.value = automationPendingInput[automationName] || '';
        } else {
            automationHistoryIndex[automationName] = newIndex;
            inputElement.value = list[newIndex];
        }
    }
    inputElement.selectionStart = inputElement.selectionEnd = inputElement.value.length;
}

function rememberArgs(name, args) {
    if (!args) return;
    const list = getHistory(name).filter(a => a !== args);
    list.push(args);
    C.store.setJSON(`cockpit.history.${name}`, list.slice(-HISTORY_LIMIT));
}

function setRunButton(btn, mode) {
    // mode: 'run' | 'cancel'
    C.clear(btn).appendChild(icon(mode === 'cancel' ? 'stop' : 'play'));
    btn.classList.toggle('cancel', mode === 'cancel');
    btn.classList.toggle('btn-danger', mode === 'cancel');
    btn.classList.toggle('btn-primary', mode !== 'cancel');
    btn.title = mode === 'cancel' ? 'Cancel' : 'Run';
}

/** Parse 'HH:MM:SS mm/dd/yy' -> Date (local), or null. */
function parseCompletedAt(s) {
    const m = /^(\d{2}):(\d{2}):(\d{2}) (\d{2})\/(\d{2})\/(\d{2})$/.exec(s || '');
    if (!m) return null;
    return new Date(2000 + parseInt(m[6], 10), parseInt(m[4], 10) - 1, parseInt(m[5], 10),
        parseInt(m[1], 10), parseInt(m[2], 10), parseInt(m[3], 10));
}

function completedLabel(state) {
    const d = parseCompletedAt(state.completed_at);
    if (!d) return state.completed_at || '';
    const today = new Date();
    return d.toDateString() === today.toDateString()
        ? C.formatClock(d)
        : d.toLocaleDateString([], { month: 'short', day: 'numeric' }) + ' ' + C.formatClock(d);
}

function renderAutomationStatus(name) {
    const state = automationStates[name] || {};
    const chip = document.getElementById(`${name}-status`);
    const iconChip = document.getElementById(`${name}-chip`);
    if (!chip) return;
    let cls = '';
    let text = 'Ready';
    let iconName = null;
    if (state.running) {
        cls = 'info';
        const elapsed = state.started_at ? C.formatDuration(Date.now() / 1000 - state.started_at) : '';
        text = elapsed ? `Running · ${elapsed}` : 'Running';
        iconName = 'refresh';
    } else if (state.return_code === null || state.return_code === undefined) {
        cls = '';
        text = 'Ready';
    } else if (state.return_code === 0) {
        cls = 'ok';
        text = `Done · ${completedLabel(state)}`;
        iconName = 'check';
    } else if (state.return_code === -999) {
        cls = 'warn';
        text = `Cancelled · ${completedLabel(state)}`;
    } else {
        cls = 'bad';
        text = `Failed (${state.return_code}) · ${completedLabel(state)}`;
        iconName = 'x';
    }
    chip.className = `chip auto-status ${cls}${state.running ? ' is-running' : ''}`;
    C.clear(chip);
    if (iconName) chip.appendChild(icon(iconName));
    chip.appendChild(h('span', { text }));
    chip.title = state.completed_at ? `Last run finished ${state.completed_at}` : '';
    if (iconChip) {
        iconChip.classList.toggle('accent', !!state.running);
        iconChip.classList.toggle('bad', !state.running && state.return_code !== null && state.return_code !== undefined && state.return_code !== 0 && state.return_code !== -999);
    }
    if (currentExpandedAutomation === name) syncModalStatus(name);
}

// one timer ticks the elapsed time of every running automation
setInterval(() => {
    Object.keys(automationStates).forEach(name => {
        if (automationStates[name].running) renderAutomationStatus(name);
    });
}, 1000);

// Helper function to check if a scrollable element is at or near the bottom
function isScrolledToBottom(element, threshold = 8) {
    if (!element) return false;
    return element.scrollHeight - element.scrollTop - element.clientHeight <= threshold;
}

function updateAutomationUI(automationName, state) {
    const btn = document.getElementById(`${automationName}-btn`);
    const outputDiv = document.getElementById(`${automationName}-output`);
    const outputText = document.getElementById(`${automationName}-output-text`);
    const clearBtn = document.getElementById(`${automationName}-clear-btn`);
    const lastBtn = document.getElementById(`${automationName}-last-btn`);

    if (!btn || !outputDiv || !outputText || !clearBtn) {
        return; // not rendered (disabled, or a stale broadcast)
    }

    const prev = automationStates[automationName] || {};
    const merged = Object.assign({}, prev, state);
    if (state.incremental) {
        // incremental payloads carry only the new line, not the full state
        merged.output = prev.output;
    }
    automationStates[automationName] = merged;

    // Handle output updates - either incremental or full
    if (state.output) {
        if (state.incremental) {
            // Incremental update - append to client's local buffer (unless cleared)
            if (!automationClearedState[automationName]) {
                const shouldScroll = isScrolledToBottom(outputText);
                automationClientOutput[automationName] = (automationClientOutput[automationName] || '') + state.output;
                outputDiv.hidden = false;
                outputText.textContent = automationClientOutput[automationName];
                // Only scroll to bottom if already at bottom (rAF: fixes mobile browsers)
                if (shouldScroll) requestAnimationFrame(() => { outputText.scrollTop = outputText.scrollHeight; });
                syncModalOutput(automationName, true);
            }
            // If cleared, ignore this incremental update (it's from before the clear)
        } else {
            // Full update (from initial connection or status request).
            // Only show output inline if the automation is currently running;
            // a finished run's output stays one click away (history button).
            automationClientOutput[automationName] = state.output;
            if (!automationClearedState[automationName] && state.running) {
                outputDiv.hidden = false;
                outputText.textContent = state.output;
                outputText.scrollTop = outputText.scrollHeight;
                syncModalOutput(automationName, false);
            }
        }
        if (automationClientOutput[automationName] && state.running) clearBtn.hidden = false;
    }

    // Update button and status based on state
    if (state.running) {
        btn.disabled = false;
        setRunButton(btn, 'cancel');
        btn.dataset.jobId = state.job_id;
        // Reset cleared state when automation starts running
        if (automationClearedState[automationName]) {
            delete automationClearedState[automationName];
            automationClientOutput[automationName] = '';
            outputText.textContent = '';
        }
    } else if (state.running === false) {
        setRunButton(btn, 'run');
        btn.disabled = false;
        delete btn.dataset.jobId;
        if (state.return_code === null && !state.output && !automationClientOutput[automationName]) {
            outputDiv.hidden = true;
        }
    }
    if (lastBtn) {
        lastBtn.hidden = !(outputDiv.hidden && automationClientOutput[automationName]);
    }
    renderAutomationStatus(automationName);
    updateAutomationsSummary();
}

function updateAutomationsSummary() {
    const names = Object.keys(automationConfigs);
    const running = names.filter(n => automationStates[n] && automationStates[n].running).length;
    const failed = names.filter(n => {
        const s = automationStates[n];
        return s && !s.running && s.return_code !== null && s.return_code !== undefined && s.return_code !== 0 && s.return_code !== -999;
    }).length;
    const parts = [];
    if (running) parts.push(`${running} running`);
    if (failed) parts.push(`${failed} failed last run`);
    if (!parts.length && names.length) parts.push('All idle');
    setText('automations-summary', parts.join(' · '));
    // group card summaries
    document.querySelectorAll('.group-card[data-group-kind="automations"]').forEach(card => {
        const ids = card._ids || [];
        const r = ids.filter(n => automationStates[n] && automationStates[n].running).length;
        setText(card._summary, r ? `${r} running` : `${ids.length} scripts`);
    });
}

async function runAutomation(automationName) {
    const btn = document.getElementById(`${automationName}-btn`);
    if (!btn) return;

    // Check if this is a cancel action
    if (btn.classList.contains('cancel')) {
        await cancelAutomation(automationName);
        return;
    }

    const argsInput = document.getElementById(`${automationName}-args`);
    const args = argsInput ? argsInput.value.trim() : '';
    rememberArgs(automationName, args);
    automationHistoryIndex[automationName] = -1;
    automationPendingInput[automationName] = '';

    btn.disabled = true;

    try {
        const response = await fetch(`/api/automation/${automationName}`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ args }),
        });

        if (!response.ok) {
            // Server returned an error status (4xx/5xx). Try to parse the JSON body
            // for a meaningful error message; fall through to generic toast on failure.
            try {
                const result = await response.json();
                C.toast(result.error || `Server error (${response.status})`, 'error');
            } catch {
                C.toast(`Server error (${response.status})`, 'error');
            }
            btn.disabled = false;
            return;
        }

        const result = await response.json();
        if (!result.success) {
            C.toast(result.error || 'Failed to start automation', 'error');
            btn.disabled = false;
        }
        // If successful, the WebSocket will handle updating the UI
    } catch (error) {
        // Network error — the server may have received the request but the response
        // was lost (stale keep-alive, eventlet hiccup, etc.). Wait briefly then check
        // the actual server state before showing an error to the user.
        console.warn('Fetch failed for runAutomation, will verify server state:', error.message);
        await new Promise(resolve => setTimeout(resolve, RUN_AUTOMATION_RETRY_DELAY_MS));

        try {
            const statusResp = await fetch(`/api/automation/${automationName}/status`);
            const status = await statusResp.json();
            if (status.running) {
                // The original POST succeeded; only the HTTP response was lost.
                return;
            }
            if (status.return_code !== null) {
                // Either our POST ran and already finished, or it's a stale return
                // code from a previous run. Can't tell without a job id, so reset the
                // button and stay quiet; the user can simply run it again.
                btn.disabled = false;
                return;
            }
        } catch (statusError) {
            console.error('Status check also failed:', statusError.message);
        }

        C.toast('Couldn’t start the automation. Check your connection and try again.', 'error');
        btn.disabled = false;
    }
}

async function cancelAutomation(automationName) {
    const btn = document.getElementById(`${automationName}-btn`);
    btn.disabled = true;

    try {
        const response = await fetch(`/api/automation/${automationName}/cancel`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
        });

        if (!response.ok) {
            try {
                const result = await response.json();
                C.toast(result.error || `Server error (${response.status})`, 'error');
            } catch {
                C.toast(`Server error (${response.status})`, 'error');
            }
            // Re-enable so the user can retry; the automation may still be running.
            btn.disabled = false;
            return;
        }

        const result = await response.json();
        if (!result.success) {
            C.toast(result.error || 'Failed to cancel automation', 'error');
            btn.disabled = false;
        }
        // If successful, the WebSocket will handle updating the UI
    } catch (error) {
        // Network error — wait briefly then check if the automation actually stopped
        console.warn('Fetch failed for cancelAutomation, will verify server state:', error.message);
        await new Promise(resolve => setTimeout(resolve, CANCEL_AUTOMATION_RETRY_DELAY_MS));
        try {
            const statusResp = await fetch(`/api/automation/${automationName}/status`);
            const status = await statusResp.json();
            if (!status.running) return; // stopped anyway; the socket updates the UI
        } catch (statusError) {
            console.error('Status check also failed:', statusError.message);
        }
        C.toast('Couldn’t cancel the automation. Please try again.', 'error');
        btn.disabled = false;
    }
}

function clearAutomationOutput(automationName) {
    const outputDiv = document.getElementById(`${automationName}-output`);
    const outputText = document.getElementById(`${automationName}-output-text`);
    const btn = document.getElementById(`${automationName}-btn`);
    const lastBtn = document.getElementById(`${automationName}-last-btn`);
    if (!outputDiv || !outputText) return;

    outputText.textContent = '';
    const isRunning = btn && btn.classList.contains('cancel');
    if (isRunning) {
        // Keep the output visible but ignore further incremental updates until the next run
        automationClearedState[automationName] = true;
        outputDiv.hidden = false;
    } else {
        outputDiv.hidden = true;
        delete automationClearedState[automationName];
        automationClientOutput[automationName] = '';
        if (lastBtn) lastBtn.hidden = true;
    }
}

// ---- expanded output modal
function syncModalOutput(name, onlyIfAtBottom) {
    if (currentExpandedAutomation !== name) return;
    const modalOutput = document.getElementById('automation-modal-output');
    if (!modalOutput) return;
    const shouldScroll = !onlyIfAtBottom || isScrolledToBottom(modalOutput);
    modalOutput.textContent = automationClientOutput[name] || '';
    if (shouldScroll) requestAnimationFrame(() => { modalOutput.scrollTop = modalOutput.scrollHeight; });
}

function syncModalStatus(name) {
    const src = document.getElementById(`${name}-status`);
    const dst = document.getElementById('automation-modal-status');
    if (src && dst) {
        dst.className = src.className;
        dst.textContent = src.textContent;
    }
}

function openAutomationOutputModal(automationName) {
    currentExpandedAutomation = automationName;
    const config = automationConfigs[automationName];
    setText('automation-modal-title', config ? displayName(config) : automationName);
    const output = document.getElementById('automation-modal-output');
    output.textContent = automationClientOutput[automationName] || 'No output yet.';
    syncModalStatus(automationName);
    C.openModal('automationOutputModal');
    requestAnimationFrame(() => { output.scrollTop = output.scrollHeight; });
}

function closeAutomationOutputModal() {
    C.closeModal('automationOutputModal');
    currentExpandedAutomation = null;
}

async function copyText(text) {
    try {
        await navigator.clipboard.writeText(text);
        C.toast('Copied to clipboard', 'success', 1800);
    } catch (e) {
        // clipboard API needs a secure context (http on the LAN isn't one)
        const ta = h('textarea', { style: { position: 'fixed', opacity: '0' } });
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        try {
            document.execCommand('copy');
            C.toast('Copied to clipboard', 'success', 1800);
        } catch (err) {
            C.toast('Copy failed', 'error');
        }
        ta.remove();
    }
}

// ============================================================ service / status handling
// Handle service status update (from WebSocket or initial fetch)
function handleServiceStatusUpdate(status) {
    if (!status) return;
    lastStatus = status;
    servicesConfig.forEach(service => {
        if (Object.prototype.hasOwnProperty.call(status, service.id)) updateServiceUI(service.id, status[service.id]);
    });
    // Remote machines (status keys are prefixed with rm_)
    remoteMachinesConfig.forEach(machine => {
        const key = `rm_${machine.id}`;
        if (!Object.prototype.hasOwnProperty.call(status, key)) return;
        updateRemoteMachineUI(machine.id, status[key]);
        if (machine.watch) noteMachineOnline(machine.id, !!status[key].running);
    });
    updateInternetUI(status.internet);
    updateServicesSummary();
    updateDevicesSummary();
    updateGroupSummaries();
}

function updateGroupSummaries() {
    document.querySelectorAll('.group-card[data-group-kind="services"], .group-card[data-group-kind="machines"]').forEach(card => {
        const ids = card._ids || [];
        const src = card.dataset.groupKind === 'machines' ? machineStatus : serviceStatus;
        const up = ids.filter(id => src[id]).length;
        const isServices = card.dataset.groupKind === 'services';
        const degraded = isServices ? ids.filter(id => src[id] && serviceDegraded[id]).length : 0;
        const label = isServices ? 'running' : 'online';
        setText(card._summary, `${up}/${ids.length} ${label}${degraded ? ` · ${degraded} degraded` : ''}`);
        card.classList.toggle('has-down', isServices && (up < ids.length || degraded > 0));
    });
}

function updateServicesSummary() {
    const visible = servicesConfig.filter(s => s.enabled !== false);
    const known = visible.filter(s => serviceStatus[s.id] !== undefined);
    if (!known.length) return;
    const up = visible.filter(s => serviceStatus[s.id]).length;
    const down = visible.length - up;
    const degraded = degradedServices(visible);
    const summary = down ? `${up} of ${visible.length} running · ${down} stopped` : `All ${visible.length} running`;
    setText('services-summary', degraded.length ? `${summary} · ${degraded.length} degraded` : summary);
    const chip = document.getElementById('health-services');
    if (chip) {
        const sev = down || degraded.length ? 'warn' : 'ok';
        chip.className = `chip chip-lg ${sev}`;
        chip.querySelector('.dot').className = `dot ${sev}`;
        // All running but something unhealthy: "9/9 services" in amber would read as a contradiction
        setText(chip.querySelector('.health-text'), !down && degraded.length
            ? `${degraded.length} service${degraded.length === 1 ? '' : 's'} degraded`
            : `${up}/${visible.length} services`);
        chip.title = ['Services running',
            ...degraded.map(s => `${displayName(s)}: ${healthText(serviceDegraded[s.id])}`)].join('\n');
    }
    updateDocumentTitle();
}

function updateInternetUI(isConnected) {
    if (isConnected === undefined) return;
    internetUp = !!isConnected;
    const indicator = document.getElementById('internet-indicator-stat');
    if (indicator) indicator.className = `dot ${isConnected ? 'ok' : 'bad'}`;
    setText('internet-status-stat', isConnected ? 'Online' : 'Offline');
    const chip = document.getElementById('internet-chip');
    if (chip) chip.className = `chip ${isConnected ? 'ok' : 'bad'}`;
    const health = document.getElementById('health-internet');
    if (health) {
        health.className = `chip chip-lg ${isConnected ? 'ok' : 'bad'}`;
        setText(health.querySelector('.health-text'), isConnected ? 'Internet' : 'No internet');
    }
}

/**
 * Health chips whose numbers change every couple of seconds (CPU, RAM, ...).
 * Each value sits in its own right-aligned, tabular-digit span whose
 * min-width is measured from its widest *usual* value ("88%", "188°F": two
 * digits, so 0-99% never shifts; reserving for "100%" left a visible gap
 * after the label at single digits)
 * in the chip's real font, so the chip — and every chip after it — stops
 * shifting as digits come and go. Re-measured when the theme (font) changes.
 */
function setHealthValues(id, label, values, sev) {
    const chip = document.getElementById(id);
    if (!chip) return;
    chip.className = `chip chip-lg ${sev || ''}`;
    const text = chip.querySelector('.health-text');
    const parts = values.filter(Boolean);
    const signature = `${label}|${parts.map(p => p.widest + (p.sep || '')).join('|')}`;
    if (text.dataset.signature !== signature) {
        text.dataset.signature = signature;
        C.clear(text).append(label, ' ');
        parts.forEach(p => {
            if (p.sep) text.append(h('span.hv-sep', { text: p.sep }));
            text.append(h('span.hv', { dataset: { widest: p.widest } }));
        });
        scheduleReserveHealthWidths();
    }
    text.querySelectorAll('.hv').forEach((el, i) => {
        if (el.textContent !== parts[i].text) el.textContent = parts[i].text;
    });
}

// Every probe goes in, then one measuring pass, then every write: measuring
// between writes (probe in, measure, set, probe out, per value) forced a fresh
// layout for each value of each chip on the first render.
function reserveHealthWidths(root) {
    const els = Array.from((root || document).querySelectorAll('.health-strip .hv'));
    const probes = els.map(el => {
        const probe = h('span.hv', { text: el.dataset.widest, style: { position: 'absolute', visibility: 'hidden', minWidth: '0' } });
        el.parentElement.appendChild(probe);
        return probe;
    });
    const widths = probes.map(probe => Math.ceil(probe.getBoundingClientRect().width));
    els.forEach((el, i) => {
        el.style.minWidth = `${widths[i]}px`;
        probes[i].remove();
    });
}

// One measurement for all the chips a stats update rebuilt: a microtask runs
// after they're all set and before the frame paints, so nothing shifts.
let reserveQueued = false;
function scheduleReserveHealthWidths() {
    if (reserveQueued) return;
    reserveQueued = true;
    queueMicrotask(() => {
        reserveQueued = false;
        reserveHealthWidths();
    });
}

document.addEventListener('cockpit:theme', () => reserveHealthWidths());
if (document.fonts && document.fonts.ready) document.fonts.ready.then(() => reserveHealthWidths());

function updateDocumentTitle() {
    const host = (lastStats && lastStats.hostname) || document.getElementById('hostname-title').textContent;
    const visible = servicesConfig.filter(s => s.enabled !== false);
    const down = visible.filter(s => serviceStatus[s.id] === false).length;
    const degraded = degradedServices(visible).length;
    const problems = [down ? `${down} down` : '', degraded ? `${degraded} degraded` : ''].filter(Boolean).join(', ');
    document.title = `${problems ? `⚠ ${problems} · ` : ''}Dashboard · ${host}`;
}

// Fetch status over HTTP (page load, tab focus, after a toggle)
async function fetchInitialStatus() {
    try {
        handleServiceStatusUpdate(await C.fetchJSON('/api/status'));
    } catch (error) {
        console.error('Error fetching status:', error);
    }
}

// ============================================================ system stats
function updateMeter(id, percent) {
    const el = document.getElementById(id);
    if (!el) return;
    const width = `${Math.max(0, Math.min(100, percent))}%`;
    if (el.style.width !== width) el.style.width = width;
    const cls = `meter-fill ${C.severity(percent)}`;
    if (el.className !== cls) el.className = cls;
}

function updateCpuCores(corePercentages) {
    const container = document.getElementById('cpu-cores-container');
    if (!container) return;
    if (container.children.length !== corePercentages.length) {
        C.clear(container);
        corePercentages.forEach((_, index) => {
            container.appendChild(h('div.core', { title: `Core ${index}` },
                h('div.core-bar', h('div.core-fill', { id: `cpu-core-${index}-progress` })),
                h('span.core-label', { text: `C${index}` })));
        });
    }
    corePercentages.forEach((percent, index) => {
        const fill = document.getElementById(`cpu-core-${index}-progress`);
        if (!fill) return;
        const height = `${Math.max(2, Math.min(100, percent))}%`;
        if (fill.style.height !== height) fill.style.height = height;
        const cls = `core-fill ${C.severity(percent)}`;
        if (fill.className !== cls) fill.className = cls;
        const title = `Core ${index}: ${percent.toFixed(1)}%`;
        const core = fill.parentElement.parentElement;
        if (core.title !== title) core.title = title;
    });
}

/**
 * Load average [1m, 5m, 15m]. Each value is amber at or above the core count
 * (every core busy, more work waiting) and red at twice it. Linux counts
 * tasks stuck waiting on the disk too, so a hung device shows up here even
 * when CPU % is low.
 */
function updateCpuLoad(load, cores) {
    ['cpu-load-1', 'cpu-load-5', 'cpu-load-15'].forEach((id, i) => {
        const el = document.getElementById(id);
        const v = Number(load[i]);
        if (!el) return;
        setText(el, isFinite(v) ? v.toFixed(2) : '—');
        const sev = cores && isFinite(v) ? C.severity(v / cores * 100, 100, 200) : 'ok';
        const box = el.parentElement;
        const cls = sev === 'ok' ? 'load-val' : `load-val is-${sev}`;
        if (box.className !== cls) box.className = cls;
    });
    const wrap = document.getElementById('cpu-load');
    if (wrap && cores) {
        const title = 'Load average over 1, 5 and 15 minutes: tasks running or waiting for a CPU or the disk. '
            + `${cores} cores, so above ${cores.toFixed(2)} work is queueing.`;
        if (wrap.title !== title) wrap.title = title;
    }
}

// Text in place: rewrite the existing text node's value rather than replacing
// it (textContent swaps the node out, and with it the browser's box for it).
function setNodeText(el, text) {
    const node = el.firstChild;
    if (node && node.nodeType === Node.TEXT_NODE && !node.nextSibling) {
        if (node.nodeValue !== text) node.nodeValue = text;
    } else if (el.textContent !== text) {
        el.textContent = text;
    }
}

// Updated in place every tick: the rows stay, only what changed is written.
// It used to clear the list and build five new rows every 2s, right where a
// reader at the bottom of the page is looking.
function updateTopCpuProcesses(processes) {
    const container = document.getElementById('top-cpu-processes');
    if (!container) return;
    if (!processes || processes.length === 0) {
        if (!container.querySelector(':scope > .subtle') || container.children.length !== 1) {
            C.clear(container).appendChild(h('div.subtle', { text: 'No data' }));
        }
        return;
    }
    container.querySelectorAll(':scope > :not(.proc)').forEach(el => el.remove());
    const rows = Array.from(container.children);
    while (rows.length < processes.length) {
        const row = h('div.proc',
            h('span.proc-name'),
            h('span.proc-bar', h('span.proc-fill')),
            h('span.proc-val.tnum'));
        container.appendChild(row);
        rows.push(row);
    }
    rows.splice(processes.length).forEach(row => row.remove());
    const max = Math.max(1, ...processes.map(p => p.cpu_percent || 0));
    processes.forEach((proc, i) => {
        const row = rows[i];
        const title = `${proc.name} (pid ${proc.pid})`;
        if (row.title !== title) row.title = title;
        setNodeText(row.children[0], proc.name);
        const width = `${(proc.cpu_percent / max) * 100}%`;
        const fill = row.children[1].firstChild;
        if (fill.style.width !== width) fill.style.width = width;
        setNodeText(row.children[2], `${proc.cpu_percent.toFixed(1)}%`);
    });
}

function tempColorClass(f) {
    if (f === null || f === undefined) return '';
    if (f >= 176) return 'bad';     // 80 °C
    if (f >= 158) return 'warn';    // 70 °C
    return 'ok';
}

// Handle system stats update (from WebSocket or initial fetch)
function handleSystemStatsUpdate(stats) {
    // Guard against empty stats (cache not yet populated)
    if (!stats || Object.keys(stats).length === 0) return;
    lastStats = stats;

    if (stats.hostname) {
        setText('hostname-title', stats.hostname);
        setText('hostname-inline', stats.hostname);
        setText('hostname-detail', stats.hostname);
        // Update service links dynamically (e.g., qBittorrent Web UI)
        servicesConfig.forEach(service => {
            if (!service.link_url) return;
            const link = document.getElementById(`${service.id}-link`);
            const href = ServiceLinks.resolve(service.link_url, stats.hostname, window.location.hostname);
            if (link && href && link.getAttribute('href') !== href) link.href = href;
        });
    }

    if (stats.cpu_percent !== undefined) {
        setStat('cpu-value', Number(stats.cpu_percent).toFixed(1), '%');
        history.cpu.push(Number(stats.cpu_percent));
        C.sparkline(document.getElementById('cpu-spark'), history.cpu.values, { min: 0, max: 100, capacity: history.cpu.capacity });
    }
    if (stats.cpu_per_core) updateCpuCores(stats.cpu_per_core);
    if (stats.load_avg) updateCpuLoad(stats.load_avg, stats.cpu_per_core ? stats.cpu_per_core.length : 0);

    const cpuTemp = stats.cpu_temp;
    const tempText = (cpuTemp !== null && cpuTemp !== undefined) ? `${Math.round(cpuTemp)} °F` : 'N/A';
    setText('cpu-temp', tempText);
    setText('sys-cpu-temp', tempText);
    const tempChip = document.getElementById('cpu-temp-chip');
    if (tempChip) tempChip.className = `chip ${tempColorClass(cpuTemp)}`;
    setText('gpu-temp', (stats.gpu_temp !== null && stats.gpu_temp !== undefined) ? `${Math.round(stats.gpu_temp)} °F` : 'N/A');

    if (stats.ram_percent !== undefined) {
        setStat('ram-value', Number(stats.ram_percent).toFixed(0), '%');
        setText('ram-detail', `${stats.ram_used_gb} / ${stats.ram_total_gb} GB`);
        updateMeter('ram-progress', stats.ram_percent);
        history.ram.push(Number(stats.ram_percent));
        // Up to the next 10% above the peak: on a 0-100 scale a quarter-full
        // Pi is a line along the bottom of an empty card. The meter under it
        // has the whole 0-100.
        const top = Math.min(100, 10 * Math.ceil((Math.max(...history.ram.values) + 1) / 10));
        C.sparkline(document.getElementById('ram-spark'), history.ram.values, { min: 0, max: top, capacity: history.ram.capacity });
    }

    if (stats.disk_percent !== undefined) {
        setStat('disk-value', Number(stats.disk_percent).toFixed(0), '%');
        setText('disk-detail', `${stats.disk_free_gb} GB free`);
        setText('disk-mount', stats.disk_mount || '/');
        const used = stats.disk_total_gb && stats.disk_free_gb !== undefined ? (stats.disk_total_gb - stats.disk_free_gb) : null;
        setText('disk-used-label', used !== null ? `${used.toFixed(0)} GB used` : '— used');
        setText('disk-total-label', `${Number(stats.disk_total_gb || 0).toFixed(0)} GB total`);
        updateMeter('disk-progress', stats.disk_percent);
    }

    if (stats.network_interface) {
        setText('network-interface', stats.network_interface);
        setText('iface-detail', stats.network_interface);
        const down = parseFloat(stats.download_mbps);
        const up = parseFloat(stats.upload_mbps);
        setStat('download-value', isFinite(down) ? down.toFixed(down >= 100 ? 0 : 2) : '—', 'Mbps');
        setStat('upload-value', isFinite(up) ? up.toFixed(up >= 100 ? 0 : 2) : '—', 'Mbps');
        history.down.push(down);
        history.up.push(up);
        const peak = Math.max(1, ...history.down.values, ...history.up.values);
        C.sparkline(document.getElementById('down-spark'), history.down.values, { min: 0, max: peak, capacity: 60 });
        C.sparkline(document.getElementById('up-spark'), history.up.values, { min: 0, max: peak, capacity: 60 });
    }

    if (stats.ip_address) setText('ip-detail', stats.ip_address);
    if (stats.uptime) setText('uptime-value', stats.uptime);
    if (stats.uname) setText('uname-value', stats.uname);
    if (stats.top_cpu_processes) updateTopCpuProcesses(stats.top_cpu_processes);

    // page-head health chips + section summary
    const ramSev = C.severity(stats.ram_percent, 80, 92);
    const diskSev = C.severity(stats.disk_percent, 80, 92);
    if (stats.cpu_percent !== undefined) {
        const sev = C.severity(stats.cpu_percent, 75, 92);
        const tsev = tempColorClass(cpuTemp);
        const hasTemp = cpuTemp !== null && cpuTemp !== undefined;
        setHealthValues('health-cpu', 'CPU', [
            { text: `${Math.round(stats.cpu_percent)}%`, widest: '88%' },
            hasTemp ? { text: `${Math.round(cpuTemp)}°F`, widest: '188°F', sep: ' · ' } : null,
        ], (sev === 'bad' || tsev === 'bad') ? 'bad' : (sev === 'warn' || tsev === 'warn') ? 'warn' : '');
    }
    if (stats.ram_percent !== undefined) {
        setHealthValues('health-mem', 'RAM', [{ text: `${Math.round(stats.ram_percent)}%`, widest: '88%' }], ramSev === 'ok' ? '' : ramSev);
    }
    if (stats.disk_percent !== undefined) {
        setHealthValues('health-disk', 'Disk', [{ text: `${Math.round(stats.disk_percent)}%`, widest: '88%' }], diskSev === 'ok' ? '' : diskSev);
    }
    if (stats.uptime) setText('system-summary', `Up ${stats.uptime}`);
}

async function fetchInitialSystemStats() {
    try {
        handleSystemStatsUpdate(await C.fetchJSON('/api/system'));
    } catch (error) {
        console.error('Error fetching system stats:', error);
    }
}

// ============================================================ sections
function setupSections() {
    const container = document.getElementById('sections');
    document.querySelectorAll('#sections > .section').forEach(section => {
        const id = section.dataset.sectionId;
        const flag = Layout.flag(`section.${id}.collapsed`, false);
        const toggle = section.querySelector('.section-toggle');
        const apply = (on) => {
            section.classList.toggle('collapsed', on);
            toggle.setAttribute('aria-expanded', on ? 'false' : 'true');
        };
        apply(flag.get());
        toggle.addEventListener('click', () => {
            const on = !section.classList.contains('collapsed');
            flag.set(on);
            apply(on);
            if (id === 'devices') onDevicesFolded(on);
        });
    });
    grids.sections = Layout.attach(container, {
        key: 'sections',
        itemSelector: '.section',
        handleSelector: '.section-handle',
        getId: el => el.dataset.sectionId,
        resize: false,
    });
    // the section handles live in the head, not as the first child
    container.querySelectorAll(':scope > .section > .drag-handle').forEach(el => el.remove());
}

// ============================================================ socket
const socket = io({
    transports: ['polling', 'websocket'],
    upgrade: true,
    reconnection: true,
    reconnectionDelay: 1000,
    reconnectionDelayMax: 10000,
    reconnectionAttempts: Infinity,
});

C.setConnection('connecting');
socket.on('connect', () => {
    C.setConnection('live');
    keepLooking();
});
socket.on('disconnect', () => C.setConnection('connecting', 'Reconnecting…'));
socket.on('connect_error', () => C.setConnection('offline', 'Server unreachable'));

// The WebSocket can go zombie after sleep / NAT timeout / background-tab
// throttling — socket.io still reads `connected` but no messages flow.
// On tab focus, pull fresh state over HTTP (what a manual refresh does).
let hiddenAt = 0;
document.addEventListener('visibilitychange', () => {
    if (document.visibilityState !== 'visible') {
        hiddenAt = Date.now();
        return;
    }
    if (Date.now() - hiddenAt > 45000) forgetMachines();
    fetchInitialStatus();
    fetchInitialSystemStats();
    lookAtDevices();
    if (socket.disconnected) socket.connect();
    else socket.emit('request_all_automation_states');
});

socket.on('automation_update', (data) => updateAutomationUI(data.automation, data.state));
socket.on('system_stats', (stats) => handleSystemStatsUpdate(stats));
socket.on('service_status', (status) => handleServiceStatusUpdate(status));
socket.on('machine_status', (status) => handleMachineStatus(status));
socket.on('device_status', (status) => handleDeviceStatusUpdate(status));
socket.on('ui_state_changed', (evt) => C.sync.onRemoteChange(evt));
socket.on('remote_machine_progress', (data) => {
    const id = data.machine_id;
    setText(`rm-${id}-status`, sentenceCase(data.message));
    const op = pendingRemoteMachineOps[id];
    if (!op) return;
    if (data.state === 'failed') {
        // The server gave up (e.g. "still drawing power — plug left on"): stop
        // waiting for a state change that will never come.
        const machine = remoteMachinesConfig.find(m => m.id === id) || { id };
        finishRemoteMachineOp(id);
        C.toast(`${displayName(machine)}: ${sentenceCase(data.message)}`, 'error', 9000);
        fetchInitialStatus();
    } else if (data.state === 'done' && op !== 'stop') {
        // Powered on; give it a few minutes to boot before giving up waiting
        clearTimeout(remoteOpTimers[id]);
        remoteOpTimers[id] = setTimeout(() => {
            if (!pendingRemoteMachineOps[id]) return;
            const machine = remoteMachinesConfig.find(m => m.id === id) || { id };
            finishRemoteMachineOp(id);
            C.toast(`${displayName(machine)} was powered on but hasn't come online yet`, 'warning', 9000);
            fetchInitialStatus();
        }, 5 * 60 * 1000);
    }
});

// ============================================================ settings
async function openSettingsModal() {
    const statusUpdateRate = document.getElementById('status-update-rate');
    const systemStatsUpdateRate = document.getElementById('system-stats-update-rate');
    try {
        const serverConfig = await C.fetchJSON('/api/server_config');
        // Server uses seconds, UI uses milliseconds
        statusUpdateRate.value = Math.round(serverConfig.service_status_interval * 1000);
        systemStatsUpdateRate.value = Math.round(serverConfig.system_stats_interval * 1000);
    } catch (error) {
        console.error('Error fetching server config:', error);
        statusUpdateRate.value = 5000;
        systemStatsUpdateRate.value = 2000;
    }
    document.getElementById('automation-output-font-size').value = parseInt(C.store.get('automationOutputFontSize'), 10) || 12;
    const confirmToggle = document.getElementById('confirm-stop-toggle');
    setSwitch(confirmToggle, confirmStopsEnabled());
    C.openSettings('dashboard');
}

async function saveSettings() {
    const statusUpdateRate = parseInt(document.getElementById('status-update-rate').value, 10);
    const systemStatsUpdateRate = parseInt(document.getElementById('system-stats-update-rate').value, 10);
    const fontSize = parseInt(document.getElementById('automation-output-font-size').value, 10);

    // Validate inputs (UI uses milliseconds, server uses seconds)
    if (isNaN(statusUpdateRate) || statusUpdateRate < 1000 || statusUpdateRate > 300000) {
        C.toast('Service status interval must be between 1000 and 300000 ms', 'warning');
        return;
    }
    if (isNaN(systemStatsUpdateRate) || systemStatsUpdateRate < 100 || systemStatsUpdateRate > 60000) {
        C.toast('System stats interval must be between 100 and 60000 ms', 'warning');
        return;
    }
    if (isNaN(fontSize) || fontSize < 8 || fontSize > 24) {
        C.toast('Output font size must be between 8 and 24 px', 'warning');
        return;
    }

    try {
        const result = await C.postJSON('/api/server_config', {
            service_status_interval: statusUpdateRate / 1000,
            system_stats_interval: systemStatsUpdateRate / 1000,
        });
        if (!result.success) throw new Error(result.error || 'rejected');
    } catch (error) {
        C.toast(`Couldn't update server settings: ${error.message}`, 'error');
        return;
    }

    C.store.set('automationOutputFontSize', fontSize);
    applyOutputFontSize();
    const confirmToggle = document.getElementById('confirm-stop-toggle');
    C.store.set('cockpit.confirmStops', confirmToggle.getAttribute('aria-checked') === 'true');
    closeSettingsModal();
    C.toast('Settings saved', 'success', 1800);
}

function applyOutputFontSize() {
    const size = parseInt(C.store.get('automationOutputFontSize'), 10) || 12;
    document.documentElement.style.setProperty('--automation-output-font-size', `${size}px`);
}

// ============================================================ command palette
C.registerCommands(() => {
    const cmds = [];
    servicesConfig.filter(s => s.enabled !== false).forEach(svc => {
        const running = !!serviceStatus[svc.id];
        cmds.push({
            group: 'Services', icon: running ? 'power' : 'play', danger: running,
            title: `${running ? 'Stop' : 'Start'} ${displayName(svc)}`,
            subtitle: running ? 'Running' : 'Stopped', keywords: svc.service_name,
            run: () => toggleService(svc.id),
        });
        if (running) {
            cmds.push({ group: 'Services', icon: 'rotate-ccw', title: `Restart ${displayName(svc)}`, keywords: svc.service_name, run: () => restartService(svc.id) });
        }
        if (running && svc.link_url) {
            const link = document.getElementById(`${svc.id}-link`);
            if (link && link.href && !link.href.endsWith('#')) {
                cmds.push({ group: 'Services', icon: 'external', title: `Open ${displayName(svc)}`, subtitle: link.href, run: () => window.open(link.href, '_blank', 'noopener') });
            }
        }
        cmds.push({ group: 'Services', icon: 'info', title: `${displayName(svc)} status`, keywords: 'details systemctl', run: () => showServiceDetails(svc.id, 'status') });
        cmds.push({ group: 'Services', icon: 'list', title: `${displayName(svc)} logs`, keywords: 'journal journalctl', run: () => showServiceDetails(svc.id, 'logs') });
    });
    remoteMachinesConfig.filter(m => m.control !== false).forEach(m => {
        if (!watchingDevices() || machineStatus[m.id] === undefined) {
            cmds.push(showDevicesCommand(`Power ${displayName(m)} on or off…`, m.watch ? `rm-${m.id}-card` : `rm-${m.id}-toggle`));
            return;
        }
        const on = !!machineStatus[m.id];
        cmds.push({
            group: 'Machines', icon: 'power', danger: on,
            title: `${on ? 'Shut down' : 'Power on'} ${displayName(m)}`,
            subtitle: on ? 'Online' : 'Offline', keywords: 'wake boot pc',
            run: () => toggleRemoteMachine(m.id),
        });
        if (on) cmds.push({ group: 'Machines', icon: 'rotate-ccw', title: `Restart ${displayName(m)}`, keywords: 'reboot power cycle', run: () => restartRemoteMachine(m.id) });
    });
    cmds.push(...machineServiceCommands());
    Object.values(automationConfigs).forEach(auto => {
        const running = automationStates[auto.name] && automationStates[auto.name].running;
        cmds.push({
            group: 'Automations', icon: running ? 'stop' : 'play',
            title: `${running ? 'Cancel' : 'Run'} ${displayName(auto)}`,
            subtitle: auto.group || auto.script_path || '', keywords: 'script automation',
            run: () => {
                const input = document.getElementById(`${auto.name}-args`);
                if (input) input.scrollIntoView({ block: 'center', behavior: 'smooth' });
                runAutomation(auto.name);
            },
        });
    });
    devicesConfig.forEach(d => {
        cmds.push({ group: 'Devices', icon: 'music', title: `Play / pause ${displayName(d)}`, run: () => toggleBluosPlay(d.id) });
        if (d.library) {
            cmds.push({ group: 'Devices', icon: 'search', title: `Search ${displayName(d)} library`,
                keywords: 'music browse album artist song track tidal play', run: () => openLibrary(d.id, true) });
        }
    });
    return cmds;
});

// ============================================================ init
async function init() {
    applyOutputFontSize();
    setupSections();
    // The System cards are static markup in index.html (the other sections are
    // rendered from config), so attach their grid here.
    grids.system = Layout.attach(document.getElementById('system-grid'), { key: 'system' });

    const confirmToggle = document.getElementById('confirm-stop-toggle');
    confirmToggle.addEventListener('click', () => setSwitch(confirmToggle, confirmToggle.getAttribute('aria-checked') !== 'true'));
    document.getElementById('modal-refresh').addEventListener('click', loadDetails);
    document.getElementById('details-tabs').addEventListener('click', (e) => {
        const b = e.target.closest('[data-view]');
        if (b) setDetailsView(b.dataset.view);
    });
    document.getElementById('logs-lines').addEventListener('change', () => loadLogs(true));
    document.getElementById('logs-priority').addEventListener('change', () => loadLogs(true));
    document.getElementById('logs-filter').addEventListener('input', () => renderLogs(lastLogText));
    document.getElementById('logs-follow').addEventListener('click', (e) => setLogsFollow(e.currentTarget.getAttribute('aria-checked') !== 'true'));
    document.getElementById('serviceModal').addEventListener('modal:close', () => { setLogsFollow(false); detailsContext = null; });
    document.getElementById('modal-restart').addEventListener('click', restartFromDetails);
    document.getElementById('modal-copy').addEventListener('click', () => copyText(document.getElementById('modal-output').textContent));
    document.getElementById('automation-modal-copy').addEventListener('click', () => copyText(automationClientOutput[currentExpandedAutomation] || ''));
    document.getElementById('automationOutputModal').addEventListener('modal:close', () => { currentExpandedAutomation = null; });

    // Load configs in parallel; render each section as soon as its data is in
    const servicesP = loadAndRenderServices();
    const devicesP = Promise.all([loadRemoteMachines(), loadDevices()]).then(renderDevicesSection);
    const autosP = loadAutomations();

    await Promise.all([servicesP, devicesP]);
    // Fetch initial data (will be updated via WebSocket after this)
    fetchMachineStatus();
    fetchInitialStatus();
    fetchInitialSystemStats();
    fetchInitialDeviceStatus();
    lookAtDevices();

    await autosP;
    // Now that automation cards exist in the DOM, request current states from the
    // server. The initial states sent on socket connect may have arrived before
    // the DOM was ready and were silently dropped.
    socket.emit('request_all_automation_states');
}

// Start once the first cross-device sync pull has landed (capped at 2.5s; see Cockpit.sync)
C.ready.then(init);
