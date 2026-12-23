/**
 * Charts page (/charts) — user-defined time-series charts.
 *
 * Chart configs live in localStorage `chartConfigs` (array order = display
 * order; see CLAUDE.md "Chart Configuration"). Each chart is a widget in a
 * 12-column grid: drag its corner grip to reorder (Sortable, persisted into
 * chartConfigs), drag its resize grip to change width/height (static/layout.js),
 * collapse it from its header, or expand it fullscreen.
 */

const C = window.Cockpit;
const { h, icon } = C;

// State management
let availableTimeseries = [];
let availableTimeseriesMap = {}; // id -> metadata for quick lookup
let chartConfigs = []; // Array of {id, name, seriesIds, nameManuallySet, collapsed?, colors?, gradients?, analyses?} in display order
let autoRefreshEnabled = false;
let autoRefreshInterval = null;
let autoRefreshRate = 30000; // milliseconds
let smoothingEnabled = false;
let maxDatapoints = 2000; // cap on points per series (Settings); requests ask for min(cap, pixels), see pointsOnScreen()
let fetchedPoints = 0;    // points per series the charts on screen were fetched with (0 = nothing drawn yet)
let downsampleAlgorithm = 'lttb'; // 'lttb' or 'average'
let chartUpdateInProgress = false; // Guard against concurrent requests
let chartUpdateQueued = null;      // an update requested mid-flight runs right after (null | {autoUpdate, quiet})
let activeRangeSeconds = null;     // quick range in effect (null = custom range)
let aheadSeconds = null;           // how far ahead forecast lines reach (null = Auto: a quarter of the chart)
let chartLayout = null;            // widget sizes (static/layout.js)
let alertRules = [];               // alert rules + live state (Alerts.onChange): threshold lines, bells
let shownRange = null;             // [start, end] (epoch s) of the data on screen
const hiddenSeries = new Map();    // chart id -> Set of series ids switched off in its legend (until the page reloads)

const DEFAULT_CHART_HEIGHT = 400;

function setSwitch(toggle, on) {
    if (!toggle) return;
    toggle.classList.toggle('active', !!on);
    toggle.setAttribute('aria-checked', on ? 'true' : 'false');
}

// Initialize the charts page
async function initCharts() {
    const container = document.getElementById('charts-container');
    chartLayout = Layout.attach(container, {
        key: 'charts',
        itemSelector: '.chart-wrapper',
        getId: el => el.dataset.sortId,
        reorder: false, // order is chartConfigs, driven by the Sortable below
        defaultSize: () => ({ w: 12 }),
        minW: 3,
        minH: 180,
        onResize: (el) => {
            fitChart(el.querySelector('.chart-plot'));
        },
    });

    document.getElementById('quick-ranges').addEventListener('click', (e) => {
        const b = e.target.closest('[data-seconds]');
        if (b) setQuickRange(parseInt(b.dataset.seconds, 10));
    });
    const savedAhead = parseInt(C.store.get('cockpit.charts.ahead'), 10);
    aheadSeconds = savedAhead > 0 ? savedAhead : null;
    syncAheadButtons();
    document.getElementById('ahead-ranges').addEventListener('click', (e) => {
        const b = e.target.closest('[data-ahead]');
        if (b) setAhead(b.dataset.ahead === 'auto' ? null : parseInt(b.dataset.ahead, 10));
    });

    await loadAvailableTimeseries();

    // Restore the last quick range (default: last hour) - skip auto-update, handled below
    const savedRange = parseInt(C.store.get('cockpit.charts.range'), 10);
    setQuickRange(savedRange > 0 ? savedRange : 3600, true);

    loadChartSettings();

    const savedSmoothing = C.store.get('smoothingEnabled');
    if (savedSmoothing !== null) smoothingEnabled = savedSmoothing === 'true';
    setSwitch(document.getElementById('smoothing-toggle'), smoothingEnabled);

    const savedAlgorithm = C.store.get('downsampleAlgorithm');
    if (savedAlgorithm) {
        downsampleAlgorithm = savedAlgorithm;
        document.getElementById('downsample-algorithm').value = savedAlgorithm;
    }

    // Auto-refresh defaults on (first visit only)
    const savedAutoRefresh = C.store.get('autoRefreshEnabled');
    if (savedAutoRefresh === null) {
        autoRefreshEnabled = true;
        C.store.set('autoRefreshEnabled', 'true');
    } else {
        autoRefreshEnabled = savedAutoRefresh === 'true';
    }
    setSwitch(document.getElementById('auto-refresh-toggle'), autoRefreshEnabled);
    if (autoRefreshEnabled) autoRefreshInterval = setInterval(liveTick, autoRefreshRate);

    watchResolution(container);

    // Alert rules draw threshold lines and bells. They arrive as boot data, so
    // this is normally instant; it's optional, so a slow or failed fetch only
    // means the lines appear a moment later (or not at all). charts.html loads
    // alerts.js before this script: with boot data every fetch above resolves
    // at once, so this can run before a later deferred script has.
    if (window.Alerts) {
        await Promise.race([Alerts.refreshSummary(), new Promise(resolve => setTimeout(resolve, 300))]);
        Alerts.onChange(onAlertsSummary);
        openAlertsFromHash();
        window.addEventListener('hashchange', openAlertsFromHash);
    }

    // Analyses (static/analysis.js, loaded before this file like alerts.js): the
    // list of kinds is boot data, the answers follow the charts.
    if (window.Analysis) {
        await Analysis.init({
            configs: () => chartConfigs,
            meta: id => availableTimeseriesMap[id],
            color: seriesColor,
            card: chartWrapperFor,
            redraw: redrawForecasts,
            save: saveChartConfigs,
            ahead: () => aheadSeconds,
        });
    }

    // Initial chart update (autoUpdate=true to set end time to now)
    await updateCharts(true);
}

// A Live refresh: slides the range to now, quietly (no loading card even when
// no chart is on screen, so "No data in this time range" doesn't flash it
// every interval).
function liveTick() {
    updateCharts(true, { quiet: true });
    if (window.Alerts) Alerts.refreshSummary();
}

// ------------------------------------------------------------ resolution
// Each request asks for min(the Settings cap, the screen pixels a chart can
// span): more points than pixels are invisible, and on a phone they were ~40%
// of the chart data on the wire. (Drawing barely changes: Plotly's cost per
// chart is mostly axes, text and SVG, not points.) Measured on the grid, not on each chart: the
// grid exists before any chart does (the first request goes out before
// anything is drawn) and no chart in it is wider. A fullscreen chart can be
// wider than the grid, so it counts too. Device pixels, so a retina screen gets
// the detail it can show (and browser zoom, which changes both factors, nets out).
function pointsOnScreen() {
    const grid = document.getElementById('charts-container');
    const full = document.querySelector('.chart-fullscreen .chart-plot');
    const width = Math.max(grid ? grid.clientWidth : 0, full ? full.clientWidth : 0) || window.innerWidth;
    return Math.ceil(width * (window.devicePixelRatio || 1));
}

function requestedPoints() {
    return Math.max(100, Math.min(maxDatapoints, pointsOnScreen()));
}

// Charts that got wider than their data was fetched for (window resize, phone
// rotation, fullscreen, a move to a sharper screen) fetch again at the new
// width once the resizing settles; until then Plotly stretches what it has,
// which is only slightly coarse. Getting narrower needs nothing: the extra
// points just aren't visible. The 15% slack keeps a scrollbar appearing, or a
// window nudged a few pixels, from costing a request; a refetch sets
// fetchedPoints to what the screen needs, so it can't repeat on its own.
const RESOLUTION_SLACK = 1.15;
const RESOLUTION_SETTLE_MS = 400;
let resolutionTimer = null;

function checkResolution() {
    clearTimeout(resolutionTimer);
    resolutionTimer = setTimeout(() => {
        resolutionTimer = null;
        if (!fetchedPoints || fetchedPoints >= maxDatapoints) return; // nothing drawn yet, or already at the cap
        if (requestedPoints() > fetchedPoints * RESOLUTION_SLACK) updateCharts(false, { quiet: true });
    }, RESOLUTION_SETTLE_MS);
}

function watchResolution(grid) {
    if (window.ResizeObserver) new ResizeObserver(checkResolution).observe(grid);
    window.addEventListener('resize', checkResolution);
    // A window dragged to a screen of a different density changes the pixel
    // ratio without necessarily resizing anything.
    const watchDpr = () => {
        if (!window.matchMedia) return;
        const mq = window.matchMedia(`(resolution: ${window.devicePixelRatio || 1}dppx)`);
        const onChange = () => { mq.removeEventListener('change', onChange); checkResolution(); watchDpr(); };
        mq.addEventListener('change', onChange);
    };
    watchDpr();
}

// Load list of available timeseries
async function loadAvailableTimeseries() {
    try {
        availableTimeseries = await C.fetchJSON('/api/timeseries/list');
    } catch (error) {
        console.error('Error loading timeseries list:', error);
        availableTimeseries = [];
    }
    availableTimeseriesMap = {};
    availableTimeseries.forEach(ts => { availableTimeseriesMap[ts.id] = ts; });
    loadChartConfigs();
}

function loadChartConfigs() {
    const saved = C.store.getJSON('chartConfigs', []);
    chartConfigs = Array.isArray(saved) ? saved.filter(c => c && c.id && Array.isArray(c.seriesIds)) : [];
}

function saveChartConfigs() {
    C.store.setJSON('chartConfigs', chartConfigs);
}

// Generate a smart default name for a chart based on its series
function generateChartName(seriesIds, chartIndex) {
    if (seriesIds.length === 0) return `Chart ${chartIndex + 1}`;
    const metadatas = seriesIds.map(id => availableTimeseriesMap[id]).filter(Boolean);
    if (metadatas.length === 0) return `Chart ${chartIndex + 1}`;
    if (metadatas.length === 1) return metadatas[0].name;
    const units = new Set(metadatas.map(m => m.units));
    if (units.size === 1) return `${[...units][0]} — ${metadatas.length} series`;
    const categories = new Set(metadatas.map(m => m.category));
    if (categories.size === 1) return [...categories][0];
    return `Chart ${chartIndex + 1}`;
}

function addSeriesToChart(seriesId, chartId) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    if (!config.seriesIds.includes(seriesId)) config.seriesIds.push(seriesId);
    if (!config.nameManuallySet) config.name = generateChartName(config.seriesIds, chartConfigs.indexOf(config));
    saveChartConfigs();
    updateCharts();
}

function removeSeriesFromChart(seriesId, chartId) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    config.seriesIds = config.seriesIds.filter(id => id !== seriesId);
    if (config.analyses) config.analyses = config.analyses.filter(a => a.seriesId !== seriesId);
    if (!config.nameManuallySet) config.name = generateChartName(config.seriesIds, chartConfigs.indexOf(config));
    saveChartConfigs();
    updateCharts();
}

// ------------------------------------------------------------ time range
function setQuickRange(seconds, skipUpdate = false) {
    const now = new Date();
    const start = new Date(now.getTime() - seconds * 1000);
    document.getElementById('end-time').value = formatDatetimeLocal(now);
    document.getElementById('start-time').value = formatDatetimeLocal(start);
    activeRangeSeconds = seconds;
    C.store.set('cockpit.charts.range', String(seconds));
    syncRangeButtons();
    if (!skipUpdate) updateCharts(true);
}

/** Forecast lines reach `seconds` ahead (null = Auto). Only the lines change: nothing is fetched. */
function setAhead(seconds) {
    aheadSeconds = seconds;
    if (seconds) C.store.set('cockpit.charts.ahead', String(seconds));
    else C.store.remove('cockpit.charts.ahead');
    syncAheadButtons();
    chartConfigs.forEach(redrawForecasts);
}

function syncAheadButtons() {
    document.querySelectorAll('#ahead-ranges [data-ahead]').forEach(b => {
        const v = b.dataset.ahead === 'auto' ? null : parseInt(b.dataset.ahead, 10);
        b.setAttribute('aria-pressed', v === aheadSeconds ? 'true' : 'false');
    });
}

/** The Ahead buttons are there only while some chart has a forecast line to draw. */
function syncAheadControl() {
    const group = document.getElementById('ahead-group');
    const want = !!(window.Analysis && Analysis.hasForecasts());
    if (group && group.hidden === want) group.hidden = !want;
}

function syncRangeButtons() {
    document.querySelectorAll('#quick-ranges [data-seconds]').forEach(b => {
        b.setAttribute('aria-pressed', parseInt(b.dataset.seconds, 10) === activeRangeSeconds ? 'true' : 'false');
    });
}

function formatDatetimeLocal(date) {
    const year = date.getFullYear();
    const month = String(date.getMonth() + 1).padStart(2, '0');
    const day = String(date.getDate()).padStart(2, '0');
    const hours = String(date.getHours()).padStart(2, '0');
    const minutes = String(date.getMinutes()).padStart(2, '0');
    return `${year}-${month}-${day}T${hours}:${minutes}`;
}

function parseDatetimeLocal(datetimeString) {
    return new Date(datetimeString).getTime() / 1000;
}

// ------------------------------------------------------------ fetching
// Retry configuration for transient network errors (e.g. iOS Safari resume)
const FETCH_TIMEOUT_MS = 15000;
const RETRY_DELAYS_MS = [1000, 2000, 4000]; // 3 retries with backoff

function isRetriableError(error) {
    // TypeError is what fetch() throws for network failures.
    if (error instanceof TypeError) return true;
    if (error.name === 'AbortError') return true;
    if (error.httpStatus && error.httpStatus >= 500) return true;
    return false;
}

// Fetch JSON with an AbortController timeout covering both the request AND body read,
// so a stalled response body can't hang forever.
async function fetchJsonWithTimeout(url, options, timeoutMs) {
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
        const response = await fetch(url, { ...options, signal: controller.signal });
        const text = await response.text();
        let body = null;
        try { body = JSON.parse(text); } catch { /* non-JSON response */ }
        return { response, body };
    } finally {
        clearTimeout(timer);
    }
}

function setRefreshing(on) {
    const btn = document.getElementById('update-charts-btn');
    if (btn) btn.classList.toggle('spinning', !!on);
}

// The loading card stands in for the charts while none are on screen: from
// the first paint (charts.html carries it) until the first draw, and again
// when the user asks for data while the grid shows only a message (no data,
// an error). Its ring turns on the compositor (CSS transform animation), so
// it keeps spinning while Plotly holds the main thread drawing every chart;
// they then appear together (renderCharts fades them in).
function showLoading(detail) {
    const container = document.getElementById('charts-container');
    let card = container.querySelector('.charts-loading');
    if (!card) {
        C.clear(container); // only messages here: callers check there's no chart
        currentChartIds = [];
        card = h('div.card.charts-loading', { role: 'status', 'aria-live': 'polite' },
            h('div.charts-loading-spinner', { 'aria-hidden': 'true' }, h('span.charts-loading-ring'), icon('chart')),
            h('div.charts-loading-title', { text: 'Loading charts' }),
            h('div.charts-loading-detail'));
        container.appendChild(card);
    }
    card.querySelector('.charts-loading-detail').textContent = detail;
}

// Resolves after the next paint (or 100 ms, should frames be stalled: a
// hidden tab, headless virtual time), so a status line shows before a long
// synchronous draw.
function afterPaint() {
    return new Promise(resolve => {
        const timer = setTimeout(resolve, 100);
        requestAnimationFrame(() => setTimeout(() => { clearTimeout(timer); resolve(); }, 0));
    });
}

function plural(n, word) {
    return `${n} ${word}${n === 1 ? '' : 's'}`;
}

// Update all charts. A call that arrives while one is in flight is not
// dropped: it runs once the current one finishes (so toggling Smooth or a
// series mid-refresh still applies). `quiet` (Live ticks, resolution
// refetches) never shows the loading card.
async function updateCharts(autoUpdate = false, { quiet = false } = {}) {
    const allSeriesIds = new Set();
    chartConfigs.forEach(cc => cc.seriesIds.forEach(id => allSeriesIds.add(id)));

    if (allSeriesIds.size === 0) {
        renderEmptyState();
        return;
    }

    if (chartUpdateInProgress) {
        const prev = chartUpdateQueued;
        chartUpdateQueued = {
            autoUpdate: !!(autoUpdate || (prev && prev.autoUpdate)),
            quiet: quiet && (!prev || prev.quiet), // a user's request keeps its loading card
        };
        return;
    }

    // Custom ranges are read from the inputs; quick ranges / auto-refresh slide to now
    let startTime = parseDatetimeLocal(document.getElementById('start-time').value);
    let endTime = parseDatetimeLocal(document.getElementById('end-time').value);
    if (autoUpdate) {
        const now = new Date();
        document.getElementById('end-time').value = formatDatetimeLocal(now);
        endTime = Date.now() / 1000;
        if (activeRangeSeconds) {
            startTime = endTime - activeRangeSeconds;
            document.getElementById('start-time').value = formatDatetimeLocal(new Date(startTime * 1000));
        }
    }
    if (!(endTime > startTime)) {
        C.toast('The start time must be before the end time', 'warning');
        return;
    }

    chartUpdateInProgress = true;
    setRefreshing(true);
    // Plotly runs while the data is in flight (preloaded by charts.html; see Cockpit.plotly)
    const plotlyReady = C.plotly();
    plotlyReady.catch(() => {}); // awaited below
    const container = document.getElementById('charts-container');
    const loading = !container.querySelector('.chart-wrapper') && (!quiet || container.querySelector('.charts-loading'));
    if (loading) showLoading(`Fetching ${allSeriesIds.size} series`);

    try {
        const points = requestedPoints();
        const requestBody = JSON.stringify({
            timeseries_ids: Array.from(allSeriesIds),
            start: startTime,
            end: endTime,
            max_datapoints: points,
            downsample_algorithm: downsampleAlgorithm
        });

        // Retry loop: on transient network errors, retry silently while keeping
        // existing charts visible. Only show an error after all retries fail.
        let lastError = null;
        const maxAttempts = 1 + RETRY_DELAYS_MS.length;
        for (let attempt = 0; attempt < maxAttempts; attempt++) {
            try {
                if (attempt > 0) await new Promise(resolve => setTimeout(resolve, RETRY_DELAYS_MS[attempt - 1]));
                const { response, body } = await fetchJsonWithTimeout('/api/timeseries/data/batch', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: requestBody
                }, FETCH_TIMEOUT_MS);

                if (!response.ok) {
                    const err = new Error((body && body.error) || `HTTP ${response.status}: ${response.statusText}`);
                    err.httpStatus = response.status;
                    throw err;
                }

                const dataBySeriesId = {};
                body.forEach(ts => { dataBySeriesId[ts.id] = ts; });
                C.setConnection('ok');
                await plotlyReady;
                const drawing = chartConfigs.filter(cc => !cc.collapsed &&
                    cc.seriesIds.some(id => dataBySeriesId[id] && dataBySeriesId[id].data.length)).length;
                if (loading && drawing && container.querySelector('.charts-loading')) {
                    showLoading(`Drawing ${plural(drawing, 'chart')}`);
                    await afterPaint();
                }
                shownRange = [startTime, endTime];
                renderCharts(chartConfigs, dataBySeriesId, { keepShown: autoUpdate });
                fetchedPoints = points;
                if (window.Analysis) Analysis.refresh(); // its own cadence; the charts don't wait for it
                updateSubtitle(startTime, endTime);
                return; // Success
            } catch (error) {
                lastError = error;
                if (!isRetriableError(error) || attempt === maxAttempts - 1) break;
                console.warn(`Chart fetch attempt ${attempt + 1} failed (${error.message}), will retry...`);
            }
        }

        console.error('Error fetching timeseries data after retries:', lastError);
        C.setConnection('offline', 'Server unreachable');
        showChartError(lastError);
    } finally {
        chartUpdateInProgress = false;
        setRefreshing(false);
        if (chartUpdateQueued) {
            const next = chartUpdateQueued;
            chartUpdateQueued = null;
            updateCharts(next.autoUpdate, { quiet: next.quiet });
        }
    }
}

function updateSubtitle(start, end) {
    const el = document.getElementById('charts-subtitle');
    if (!el) return;
    const fmt = (t) => new Date(t * 1000).toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
    const shown = document.querySelectorAll('#charts-container > .chart-wrapper').length;
    el.textContent = `${shown} chart${shown === 1 ? '' : 's'} · ${fmt(start)} – ${fmt(end)}${autoRefreshEnabled ? ' · live' : ''}`;
}

function renderEmptyState() {
    const container = document.getElementById('charts-container');
    if (window.Plotly) container.querySelectorAll('.chart-plot').forEach(div => Plotly.purge(div));
    C.clear(container);
    currentChartIds = [];
    container.appendChild(h('div.card.no-data-message', { style: { '--w': '12' } },
        h('div.empty',
            icon('chart'),
            h('div.empty-title', { text: 'No charts yet' }),
            h('div', { text: 'Create a chart and add the series you want to compare.' }),
            h('button.btn.btn-primary', { type: 'button', onclick: () => openManageChartsModal(true) }, icon('plus'), 'New chart'))));
}

function showChartError(lastError) {
    const container = document.getElementById('charts-container');
    const message = String(lastError && lastError.message || lastError);
    if (container.querySelector('.chart-wrapper')) {
        // Overlay a banner instead of destroying the (stale) charts
        let banner = document.getElementById('chart-error-banner');
        if (!banner) {
            // Floats over the page (fixed, appended to <body>): inserting it
            // above the charts pushed every chart down, and removing it jumped
            // them back up.
            banner = h('button.error-banner#chart-error-banner', { type: 'button' });
            document.body.appendChild(banner);
        }
        C.clear(banner).append(icon('alert-triangle'), h('span', { text: 'Chart update failed — tap to retry.' }), h('span.error-banner-detail', { text: message }));
        banner.onclick = () => { banner.remove(); updateCharts(true); };
    } else {
        if (window.Plotly) container.querySelectorAll('.chart-plot').forEach(div => Plotly.purge(div));
        C.clear(container);
        currentChartIds = [];
        const box = h('button.card.error-message', { type: 'button', style: { '--w': '12' } },
            h('div.empty', icon('alert-triangle'), h('div.empty-title', { text: 'Couldn’t load chart data' }),
                h('div.error-details', { text: message }), h('div', { text: 'Tap to retry' })));
        box.addEventListener('click', () => { box.remove(); updateCharts(true); });
        container.appendChild(box);
    }
}

// ------------------------------------------------------------ rendering
/**
 * A series' color in a chart: the user's pick (config.colors[seriesId]) or the
 * palette slot of its position in the chart, so it follows the series, not
 * its rank in a response.
 */
function seriesColor(config, seriesId) {
    const picked = config.colors && config.colors[seriesId];
    if (picked && /^#[0-9a-f]{6}$/i.test(picked)) return picked;
    const colors = C.seriesColors();
    return colors[Math.max(0, config.seriesIds.indexOf(seriesId)) % colors.length];
}

function setSeriesColor(chartId, seriesId, color) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    config.colors = Object.assign({}, config.colors);
    if (color) config.colors[seriesId] = color.toLowerCase();
    else delete config.colors[seriesId];
    if (!Object.keys(config.colors).length) delete config.colors;
    saveChartConfigs();
    // repaint live behind the dialog
    const plotDiv = chartPlotFor(chartId);
    if (plotDiv && plotDiv.dataset.plotted === '1') plotChart(config, lastDataBySeriesId);
}

/** A series' value gradient in a chart (Cockpit.gradients), or null: the line is one color. */
function seriesGradient(config, seriesId) {
    return C.gradients.normalize(config.gradients && config.gradients[seriesId]);
}

/** Set (or clear, with null) it; the line is recolored in place, no Plotly redraw. */
function setSeriesGradient(chartId, seriesId, gradient) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    config.gradients = Object.assign({}, config.gradients);
    if (gradient) config.gradients[seriesId] = gradient;
    else delete config.gradients[seriesId];
    if (!Object.keys(config.gradients).length) delete config.gradients;
    saveChartConfigs();
    const plotDiv = chartPlotFor(chartId);
    if (plotDiv && plotDiv.dataset.plotted === '1') {
        paintGradients(plotDiv);
        syncLegend(config, seriesDataFor(config, lastDataBySeriesId));
    }
}

/** What a series' swatch shows: its gradient, or its color. */
function seriesSwatch(config, seriesId) {
    const g = seriesGradient(config, seriesId);
    return g ? C.gradients.css(g) : seriesColor(config, seriesId);
}

/** {lo, hi} of a trace's values (kept per array: the readout asks on every move). */
const yExtents = new WeakMap();
function yExtent(ys) {
    if (!ys || typeof ys !== 'object') return { lo: NaN, hi: NaN };
    let e = yExtents.get(ys);
    if (!e) {
        e = { lo: Infinity, hi: -Infinity };
        for (let i = 0; i < ys.length; i++) {
            const v = ys[i];
            if (typeof v !== 'number' || !isFinite(v)) continue;
            if (v < e.lo) e.lo = v;
            if (v > e.hi) e.hi = v;
        }
        yExtents.set(ys, e);
    }
    return e;
}

/**
 * Color a chart's lines by value where the chart says so: a vertical gradient
 * in the plot's y pixels (Cockpit.gradients.paint) as the line's stroke.
 * Plotly puts the plain color back on every redraw (zoom, resize, react), so
 * this runs on each plotly_afterplot.
 */
function paintGradients(gd) {
    const config = chartConfigs.find(c => c.id === gd.__chartId);
    const fl = gd._fullLayout;
    const svg = gd.querySelector('.main-svg');
    if (!config || !fl || !fl.yaxis || !svg) return;
    gd.querySelectorAll('.scatterlayer .trace').forEach((g) => {
        const cd = g.__data__;
        const trace = cd && cd[0] && cd[0].trace;
        const id = trace && trace.meta && trace.meta.id;
        if (!id) return;
        const grad = seriesGradient(config, id);
        g.querySelectorAll('path.js-line').forEach((path) => {
            if (!grad) {
                if (/url\(["']?#value-/.test(path.style.stroke)) path.style.stroke = trace.line.color;
                return;
            }
            const { lo, hi } = yExtent(trace.y);
            const gid = `value-${config.id}-${id}`.replace(/[^\w-]/g, '_');
            path.style.stroke = C.gradients.paint(svg, gid, grad, lo, hi, v => fl.yaxis.c2p(v));
        });
    });
}

/** The readout's color for a value (its dot and swatch), or null: the line's own. */
function readoutColor(gd, y, input) {
    const config = chartConfigs.find(c => c.id === gd.__chartId);
    const grad = config && input && input.meta && seriesGradient(config, input.meta.id);
    if (!grad) return null;
    const { lo, hi } = yExtent(input.y);
    return C.gradients.colorAt(grad, y, lo, hi);
}

// ------------------------------------------------------------- legend
// The legend is HTML above the plot, not Plotly's: on a phone Plotly's put one
// full name per line and took more of the card than the plot did. Names lose
// the words they all share (the tooltip has the whole name), each has its
// latest value, and a click switches the series off and on (a double click:
// only this one / all). What's off stays off through refreshes.
function isSeriesHidden(config, seriesId) {
    const off = hiddenSeries.get(config.id);
    return !!off && off.has(seriesId);
}

/** The chart without the analyses of switched-off series: their forecasts go too. */
function shownConfig(config) {
    if (!hiddenSeries.has(config.id) || !Array.isArray(config.analyses)) return config;
    return Object.assign({}, config, { analyses: config.analyses.filter(a => !isSeriesHidden(config, a.seriesId)) });
}

function setHiddenSeries(config, ids) {
    const drawn = seriesDataFor(config, lastDataBySeriesId).map(ts => ts.id);
    const off = drawn.filter(id => ids.includes(id));
    if (off.length && off.length < drawn.length) hiddenSeries.set(config.id, new Set(off));
    else hiddenSeries.delete(config.id); // none off, or the last one was: an empty chart helps nobody
    plotChart(config, lastDataBySeriesId);
}

let legendBefore = []; // what was off before a double click's own two clicks

function onLegendClick(chartId, e) {
    const config = chartConfigs.find(c => c.id === chartId);
    const key = e.target.closest('button.chart-key');
    if (!key || !config) return;
    const id = key.dataset.key;
    const off = [...(hiddenSeries.get(config.id) || [])];
    if (e.detail <= 1) legendBefore = off;
    setHiddenSeries(config, off.includes(id) ? off.filter(x => x !== id) : off.concat(id));
}

function onLegendDoubleClick(chartId, e) {
    const config = chartConfigs.find(c => c.id === chartId);
    const key = e.target.closest('button.chart-key');
    if (!key || !config) return;
    const others = seriesDataFor(config, lastDataBySeriesId).map(ts => ts.id).filter(id => id !== key.dataset.key);
    const alone = others.every(id => legendBefore.includes(id));
    setHiddenSeries(config, alone ? [] : others);
}

function legendSwatch(config, seriesId) {
    const g = seriesGradient(config, seriesId);
    return h('span.chart-key-swatch', { style: { background: g ? C.gradients.css(g, 'to right') : seriesColor(config, seriesId) } });
}

/** A series' latest value for the legend, and the room its values can need, so
 *  a new reading doesn't rewrap the row. Whole-number series get no decimals. */
function legendValue(ts) {
    const values = ts.data.map(p => p.value).filter(v => typeof v === 'number' && isFinite(v));
    if (!values.length) return { text: '—', chars: 1 };
    const { lo, hi } = yExtent(values);
    const big = Math.max(Math.abs(lo), Math.abs(hi));
    const digits = big >= 1000 || values.every(Number.isInteger) ? 0 : big >= 10 ? 1 : 2;
    const room = v => v.toFixed(digits).replace(/[.-]/g, '').length + (v < 0 ? 0.7 : 0) + (digits ? 0.5 : 0); // in ch: "." and "-" are thinner than a digit
    return { text: values[values.length - 1].toFixed(digits), chars: Math.max(room(lo), room(hi)) };
}

/**
 * Names for the legend: without the words they all share, and on a narrow
 * chart without leading words its title already says ("Camper Temps": "Camper
 * Basement" -> "Basement"), unless that leaves two alike or next to nothing.
 */
function legendNames(config, series, narrow) {
    const names = ChartReadout.shortNames(series.map(ts => ts.name));
    if (!narrow) return names;
    const said = new Set(String(config.name || '').toLowerCase().split(/\s+/));
    const short = names.map(name => {
        const words = name.split(/\s+/);
        while (words.length > 1 && said.has(words[0].toLowerCase())) words.shift();
        const rest = words.join(' ');
        return rest.length >= 3 ? rest : name;
    });
    return new Set(short).size === new Set(names).size ? short : names;
}

/** Patch a chart's legend in place. A single series is a plain label with its
 *  whole name: the header has its value, and there's nothing to switch to. */
function syncLegend(config, series) {
    const plotDiv = chartPlotFor(config.id);
    const el = plotDiv && plotDiv.parentNode.querySelector('.chart-legend');
    if (!el) return;
    el.hidden = !series.length;
    if (series.length === 1) {
        const [ts] = series;
        C.morph(el, h('span.chart-key.is-only', { title: ts.name }, legendSwatch(config, ts.id), h('span.chart-key-name', { text: ts.name })));
        return;
    }
    const narrow = chartForm(plotDiv) !== 'wide';
    const names = legendNames(config, series, narrow);
    const units = new Set(series.map(ts => ts.units || ''));
    const unitOnce = narrow && units.size === 1 ? [...units][0] : ''; // a shared unit is said once, at the end
    const end = shownRange ? shownRange[1] : 0;
    const old = shownRange ? Math.max(3600, (shownRange[1] - shownRange[0]) * 0.03) : Infinity;
    C.morph(el, series.map((ts, i) => {
        const off = isSeriesHidden(config, ts.id);
        const last = ts.data[ts.data.length - 1];
        const value = legendValue(ts);
        const stale = !last || end - last.timestamp > old; // not "now": muted, the tooltip says when
        return h('button', {
            type: 'button', class: `chart-key${off ? ' is-off' : ''}${stale ? ' is-stale' : ''}`, dataset: { key: ts.id },
            'aria-pressed': off ? 'false' : 'true',
            title: `${ts.name}${last ? ` · latest ${C.formatAgo(last.timestamp * 1000)}` : ''}\nClick to ${off ? 'show' : 'hide'}, double-click for only this one`,
        },
        legendSwatch(config, ts.id),
        h('span.chart-key-name', { text: names[i] }),
        h('span.chart-key-value.tnum', h('span.chart-key-num', { text: value.text, style: { minWidth: `${value.chars}ch` } }),
            ts.units && !unitOnce ? h('span.chart-key-unit', { text: ts.units }) : null));
    }).concat(unitOnce ? h('span.chart-key-unit', { text: unitOnce }) : []));
}

// ------------------------------------------------------------- drawing
const NARROW_CHART_W = 520; // as chart-readout.js's compact card

/** How a chart is drawn at its current size: a change means a redraw, not just a resize. */
function chartForm(plotDiv) {
    const wrapper = plotDiv.closest('.chart-wrapper');
    if (plotDiv.clientWidth >= NARROW_CHART_W) return 'wide';
    return wrapper && wrapper.classList.contains('chart-fullscreen') ? 'narrow-full' : 'narrow';
}

/** The chart's box changed (grip, window, fullscreen, a legend that wrapped): fit the plot to it. */
function fitChart(plotDiv) {
    if (!plotDiv || !plotDiv.isConnected || plotDiv.dataset.plotted !== '1' || !plotDiv.clientWidth) return;
    const config = chartConfigs.find(c => c.id === plotDiv.__chartId);
    if (config && plotDiv.dataset.form !== chartForm(plotDiv)) {
        plotChart(config, lastDataBySeriesId);
        return;
    }
    const fl = plotDiv._fullLayout;
    if (fl && (Math.abs(fl.width - plotDiv.clientWidth) > 1 || Math.abs(fl.height - plotDiv.clientHeight) > 1)) Plotly.Plots.resize(plotDiv);
}

const plotSizes = window.ResizeObserver ? new ResizeObserver(entries => entries.forEach(e => fitChart(e.target))) : null;

// Plotly puts the year under the first label of any date axis, a line of its
// own; days don't need it. Hours get their date, months their year.
const X_TICKS = [
    { dtickrange: [null, 999], value: '%H:%M:%S.%L\n%b %-d' },
    { dtickrange: [1000, 59999], value: '%H:%M:%S\n%b %-d' },
    { dtickrange: [60000, 86399999], value: '%H:%M\n%b %-d' },
    { dtickrange: [86400000, 'M1'], value: '%b %-d' },
    { dtickrange: ['M1', null], value: '%b\n%Y' },
];

// Build traces and layout for a chart. `form`: chartForm()
function buildChartConfig(chartConfig, allSeries, form) {
    const narrow = form !== 'wide';
    const seriesDataList = allSeries.filter(ts => !isSeriesHidden(chartConfig, ts.id));
    const traces = seriesDataList.map((ts, traceIndex) => ({
        x: ts.data.map(point => new Date(point.timestamp * 1000)),
        y: ts.data.map(point => point.value),
        mode: 'lines',
        name: ts.name,
        meta: { units: ts.units || '', id: ts.id }, // for the readout (chart-readout.js) and paintGradients()
        line: {
            width: narrow && allSeries.length > 1 ? 1.5 : 2,
            // Color follows the series' slot in this chart's config, not its rank in the response
            color: seriesColor(chartConfig, ts.id),
            shape: smoothingEnabled ? 'spline' : 'linear'
        }
    }));

    // Dashed continuations of the series with an analysis that forecasts
    const forecasts = window.Analysis && shownRange ? Analysis.forecastTraces(shownConfig(chartConfig), ...shownRange) : [];

    // y-axis label: common units if all series share them
    // (not on a narrow chart, where it costs width: the header or legend has them)
    const unitSet = new Set(seriesDataList.map(ts => ts.units));
    const yAxisTitle = unitSet.size === 1 && !narrow ? [...unitSet][0] : '';

    // The chart name lives in the HTML header (.chart-header), not in Plotly,
    // so it stays visible when the chart is collapsed.
    const theme = C.plotlyTheme();
    const layout = Object.assign(theme, {
        // The least each side gets: automargin widens it for the labels.
        // Fullscreen on a phone has the height to keep the toolbar off the data.
        margin: narrow ? { l: 30, r: 8, t: form === 'narrow-full' ? 36 : 8, b: 26 } : { l: 56, r: 10, t: 10, b: 28 },
        showlegend: false, // syncLegend()
        // Plotly's hover label is off: ChartReadout draws the crosshair and
        // values. On a touch-first device Plotly gets no drag mode at all, so
        // a swipe over a chart scrolls the page (zoom mode cancels touchstart).
        hovermode: false,
        dragmode: ChartReadout.touchFirst ? false : 'zoom',
        autosize: true,
    });
    layout.xaxis = Object.assign(theme.xaxis, { fixedrange: false, showgrid: false, tickformatstops: X_TICKS });
    layout.yaxis = Object.assign(theme.yaxis, { title: { text: yAxisTitle, font: theme.yaxis.title.font }, fixedrange: false });
    const overlay = thresholdOverlay(chartConfig, seriesDataList);
    layout.shapes = overlay.shapes;
    layout.annotations = overlay.annotations;
    return { traces: traces.concat(forecasts), layout, alertSig: overlay.sig, forecastSig: forecastSig(forecasts) };
}

function forecastSig(traces) {
    return traces.map(t => `${t.name}|${t.mode}|${t.line.color}|${t.text || ''}|${t.x.length}|${+t.x[0]}|${+t.x[t.x.length - 1]}|${t.y[t.y.length - 1]}`).join('\n');
}

/** An answer landed or an analysis was edited: redraw the chart if its forecast lines changed. */
function redrawForecasts(config) {
    syncAheadControl();
    const plotDiv = chartPlotFor(config.id);
    if (!plotDiv || plotDiv.dataset.plotted !== '1' || config.collapsed || !shownRange) return;
    if (chartSorter && chartSorter.isDragging()) return; // the drop re-renders
    if (forecastSig(Analysis.forecastTraces(shownConfig(config), ...shownRange)) !== (plotDiv.dataset.forecastSig || '')) {
        plotChart(config, lastDataBySeriesId);
    }
}

// ------------------------------------------------------------ alerts
function isFiringState(state) {
    return state === 'firing' || state === 'clearing';
}

/** Rules watching any of this chart's series (enabled or not, valid only). */
function rulesForChart(config) {
    const ids = new Set(config.seriesIds);
    return alertRules.filter(r => !r.error && (r.series || []).some(id => ids.has(id)));
}

/**
 * Threshold lines for the above/below rules on this chart's series, in the
 * series' color, red while firing: fine dots, since dashes are a forecast
 * (the two often run close together in the same color). A line far outside the data isn't
 * drawn: shapes count toward the y autorange, and a freezer chart squashed
 * flat to show a line at 90 reads worse than no line (the bell still shows the
 * rule). `sig` lets a rules refresh skip charts whose lines didn't change.
 */
function thresholdOverlay(config, seriesDataList) {
    const shapes = [];
    const annotations = [];
    let lo = Infinity;
    let hi = -Infinity;
    seriesDataList.forEach(ts => ts.data.forEach(p => {
        if (typeof p.value === 'number') {
            if (p.value < lo) lo = p.value;
            if (p.value > hi) hi = p.value;
        }
    }));
    if (!(hi >= lo)) return { shapes, annotations, sig: '' };
    const slack = Math.max((hi - lo) * 0.25, Math.abs(hi) * 0.02, 0.5);
    const shown = new Set(seriesDataList.map(ts => ts.id));
    const lines = new Map(); // "op:value" -> {op, value, color, firing}
    rulesForChart(config).forEach(r => {
        const c = r.condition || {};
        if (r.enabled === false || (c.op !== 'above' && c.op !== 'below') || typeof c.value !== 'number') return;
        if (c.value < lo - slack || c.value > hi + slack) return;
        (r.series || []).filter(id => shown.has(id)).forEach(id => {
            const key = `${c.op}:${c.value}`;
            const firing = isFiringState(((r.status || {})[id] || {}).state);
            const line = lines.get(key);
            if (!line) lines.set(key, { op: c.op, value: c.value, color: seriesColor(config, id), firing });
            else if (firing) line.firing = true;
        });
    });
    const bad = C.cssVar('--bad');
    lines.forEach(line => {
        const color = line.firing ? bad : line.color;
        shapes.push({
            type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: line.value, y1: line.value,
            line: { color, width: line.firing ? 2 : 1.25, dash: 'dot' }, layer: 'below',
        });
        annotations.push({
            xref: 'paper', x: 1, xanchor: 'right', yref: 'y', y: line.value,
            yanchor: line.op === 'below' ? 'top' : 'bottom', showarrow: false,
            text: `${line.op === 'below' ? '&lt;' : '&gt;'} ${+line.value.toFixed(4)}`,
            font: { size: 10.5, color }, bgcolor: 'rgba(0,0,0,0)',
        });
    });
    const sig = [...lines.values()].map(l => `${l.op}${l.value}${l.firing ? '!' : ''}${l.color}`).sort().join('|');
    return { shapes, annotations, sig };
}

/** The chart header's bell: accent when the chart has alerts, red + count while any fires. */
function updateChartBell(config) {
    const wrapper = chartWrapperFor(config.id);
    const bell = wrapper && wrapper.querySelector('.chart-bell');
    if (!bell) return;
    const ids = new Set(config.seriesIds);
    const rules = rulesForChart(config).filter(r => r.enabled !== false);
    const firing = rules.filter(r => Object.keys(r.status || {}).some(id => ids.has(id) && isFiringState(r.status[id].state)));
    bell.classList.toggle('has-rules', rules.length > 0);
    bell.classList.toggle('is-firing', firing.length > 0);
    const count = bell.querySelector('.chart-bell-count');
    count.hidden = !firing.length;
    count.textContent = firing.length ? String(firing.length) : '';
    bell.title = firing.length ? `Firing: ${firing.map(r => r.name || r.id).join(', ')}`
        : rules.length ? `${plural(rules.length, 'alert')} on this chart` : 'Add an alert for this chart';
    bell.setAttribute('aria-label', bell.title);
}

function openChartAlerts(chartId) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config || !window.Alerts) return;
    const latest = {};
    config.seriesIds.forEach(id => {
        const ts = lastDataBySeriesId[id];
        if (ts && ts.data.length) latest[id] = ts.data[ts.data.length - 1].value;
    });
    Alerts.openForChart({ name: config.name, seriesIds: config.seriesIds.slice(), latest });
}

// Rules changed (dialog edit, Live tick): repaint bells, and redraw only the
// charts whose threshold lines changed.
function onAlertsSummary(summary) {
    alertRules = (summary && summary.rules) || [];
    chartConfigs.forEach(config => {
        updateChartBell(config);
        const plotDiv = chartPlotFor(config.id);
        if (!plotDiv || plotDiv.dataset.plotted !== '1' || config.collapsed) return;
        if (chartSorter && chartSorter.isDragging()) return; // the drop re-renders
        const sig = thresholdOverlay(config, seriesDataFor(config, lastDataBySeriesId).filter(ts => !isSeriesHidden(config, ts.id))).sig;
        if (sig !== (plotDiv.dataset.alertSig || '')) plotChart(config, lastDataBySeriesId);
    });
}

// /charts#alerts (palette or Server dialog on another page, a notification's
// link) opens the dialog; #alerts/channels etc. picks the tab.
function openAlertsFromHash() {
    const m = /^#alerts(?:\/(rules|channels|system|history))?$/.exec(location.hash);
    if (m && window.Alerts) Alerts.open(m[1] || 'rules');
}

// Track current chart IDs (in DOM order) for detecting structure changes
let currentChartIds = [];

// Latest data, kept so a collapsed chart can be drawn when it's expanded
let lastDataBySeriesId = {};

// Drag-to-reorder controller for #charts-container (static/sortable.js)
let chartSorter = null;

// A render requested mid-drag is deferred until the drag ends, so an
// auto-refresh can't rebuild the container out from under the user's finger.
let pendingRender = null;

const PLOTLY_OPTIONS = {
    responsive: !window.ResizeObserver, // plotSizes watches each plot's own box
    displayModeBar: 'hover',
    // Touch-first: no box zoom / pan tools (a finger drag scrubs, a swipe
    // scrolls); the +/- zoom, autoscale and reset buttons stay.
    modeBarButtonsToRemove: ['lasso2d', 'select2d', 'toggleSpikelines', 'hoverCompareCartesian', 'hoverClosestCartesian']
        .concat(ChartReadout.touchFirst ? ['zoom2d', 'pan2d'] : []),
    displaylogo: false
};

function seriesDataFor(config, dataBySeriesId) {
    return config.seriesIds.map(id => dataBySeriesId[id]).filter(Boolean);
}

function chartWrapperFor(chartId) {
    return document.getElementById(`chart-${chartId}`);
}

function chartPlotFor(chartId) {
    return document.getElementById(`chart-plot-${chartId}`);
}

// Draw (or redraw) one chart's plot. Collapsed charts are skipped entirely —
// their plot div is display:none and Plotly work there is wasted — and marked
// stale so expanding them redraws from lastDataBySeriesId.
function plotChart(config, dataBySeriesId) {
    const plotDiv = chartPlotFor(config.id);
    if (!plotDiv) return;
    if (config.collapsed) {
        plotDiv.dataset.stale = '1';
        return;
    }
    const series = seriesDataFor(config, dataBySeriesId);
    // the series still shown were taken off the chart: don't leave it blank
    if (series.length && series.every(ts => isSeriesHidden(config, ts.id))) hiddenSeries.delete(config.id);
    syncLegend(config, series); // first: the plot gets the height it leaves
    const form = chartForm(plotDiv);
    plotDiv.dataset.form = form;
    const { traces, layout, alertSig, forecastSig: fsig } = buildChartConfig(config, series, form);
    plotDiv.dataset.alertSig = alertSig;
    plotDiv.dataset.forecastSig = fsig;
    if (plotDiv.dataset.plotted === '1') {
        Plotly.react(plotDiv, traces, layout);
    } else {
        Plotly.newPlot(plotDiv, traces, layout, PLOTLY_OPTIONS);
        plotDiv.dataset.plotted = '1';
    }
    plotDiv.__chartId = config.id;
    if (plotDiv._ev && plotDiv.__gradientEv !== plotDiv._ev) {   // Plotly.purge drops the emitter
        plotDiv.__gradientEv = plotDiv._ev;
        plotDiv.on('plotly_afterplot', () => { paintGradients(plotDiv); markZoomed(plotDiv); });
    }
    paintGradients(plotDiv);
    markZoomed(plotDiv);
    if (plotSizes) plotSizes.observe(plotDiv);
    ChartReadout.attach(plotDiv, { colorOf: (y, input) => readoutColor(plotDiv, y, input) });
    delete plotDiv.dataset.stale;
    updateChartMeta(config, series);
}

/** Zoomed in: a narrow chart, which has no toolbar over its data, then shows the reset button (charts.css). */
function markZoomed(plotDiv) {
    const fl = plotDiv._fullLayout;
    plotDiv.classList.toggle('is-zoomed', !!(fl && fl.xaxis && (fl.xaxis.autorange === false || fl.yaxis.autorange === false)));
}

/** Header meta: latest value of a single series, or the series count. */
function updateChartMeta(config, series) {
    const wrapper = chartWrapperFor(config.id);
    const meta = wrapper && wrapper.querySelector('.chart-meta');
    if (!meta) return;
    const single = series.length === 1 && series[0].data.length > 0;
    meta.classList.toggle('is-count', !single); // a phone drops the count, never a value (charts.css)
    if (single) {
        const s = series[0];
        const last = s.data[s.data.length - 1].value;
        meta.textContent = typeof last === 'number' ? `${last.toFixed(2)} ${s.units || ''}`.trim() : '';
        meta.title = `Latest: ${C.formatAgo(s.data[s.data.length - 1].timestamp * 1000)}`;
    } else {
        meta.textContent = `${series.length} series`;
        meta.title = '';
    }
}

function setCollapsedClass(wrapper, collapsed) {
    wrapper.classList.toggle('collapsed', !!collapsed);
    const btn = wrapper.querySelector('.chart-collapse-btn');
    if (btn) btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
}

// Collapse/expand a chart; the state is persisted on its chart config.
function toggleChartCollapsed(chartId) {
    const config = chartConfigs.find(c => c.id === chartId);
    const wrapper = chartWrapperFor(chartId);
    if (!config || !wrapper) return;
    config.collapsed = !config.collapsed;
    saveChartConfigs();
    setCollapsedClass(wrapper, config.collapsed);
    if (!config.collapsed) {
        const plotDiv = chartPlotFor(chartId);
        if (plotDiv.dataset.plotted !== '1' || plotDiv.dataset.stale === '1') plotChart(config, lastDataBySeriesId);
        // The plot was display:none; size it to its now-visible box.
        requestAnimationFrame(() => fitChart(plotDiv));
    }
}

function createChartElement(config) {
    const wrapper = h('article.card.widget.chart-wrapper', {
        id: `chart-${config.id}`,
        dataset: { sortId: config.id, w: '12', label: config.name },
    });

    const handle = h('button.drag-handle', { type: 'button', title: 'Drag to reorder', 'aria-label': 'Drag to reorder chart' });

    const collapseBtn = h('button.chart-collapse-btn', { type: 'button', title: 'Collapse / expand', 'aria-expanded': 'true' },
        icon('chevron-down', 'collapse-arrow'),
        h('span.chart-title', { text: config.name })); // user-provided: never innerHTML
    collapseBtn.addEventListener('click', () => toggleChartCollapsed(config.id));

    const actions = h('div.chart-actions',
        h('span.chart-meta.tnum'),
        window.Alerts ? h('button.btn.btn-ghost.btn-icon.btn-sm.chart-bell', { type: 'button', title: 'Add an alert for this chart', 'aria-label': 'Add an alert for this chart', onclick: () => openChartAlerts(config.id) },
            icon('bell'), h('span.chart-bell-count.tnum', { hidden: true })) : null,
        window.Analysis ? h('button.btn.btn-ghost.btn-icon.btn-sm.analyze-btn', { type: 'button', title: 'Analyses', 'aria-label': 'Analyses of this chart', hidden: true, onclick: () => Analysis.open(config.id) }, icon('trend-up')) : null,
        h('button.btn.btn-ghost.btn-icon.btn-sm.edit-chart-btn', { type: 'button', title: 'Edit chart: name, series, colors', 'aria-label': 'Edit chart', onclick: () => openManageChartsModal(false, config.id) }, icon('pencil')),
        h('button.btn.btn-ghost.btn-icon.btn-sm', { type: 'button', title: 'Download CSV', 'aria-label': 'Download CSV', onclick: () => downloadChartCsv(config.id) }, icon('download')),
        h('button.btn.btn-ghost.btn-icon.btn-sm.fullscreen-btn', { type: 'button', title: 'Fullscreen', 'aria-label': 'Fullscreen', onclick: () => toggleFullscreen(wrapper) }, icon('maximize')));

    const header = h('div.chart-header', collapseBtn, actions);
    const plotDiv = h('div.chart-plot', { id: `chart-plot-${config.id}` });

    // The handle sits in the wrapper's corner, not on the title row
    const legend = h('div.chart-legend', { hidden: true, role: 'group', 'aria-label': 'Series' });
    legend.addEventListener('click', e => onLegendClick(config.id, e));
    legend.addEventListener('dblclick', e => onLegendDoubleClick(config.id, e));
    // One box for legend + plot: a legend that wraps takes height from the plot, never from the page
    wrapper.append(handle, header, h('div.chart-body', legend, plotDiv));
    if (window.Analysis) Analysis.syncStrip(config, wrapper);
    setCollapsedClass(wrapper, config.collapsed);
    return wrapper;
}

// Persist a drag-reorder. Only charts with data are on screen, so apply the
// new on-screen order to the full config list without moving hidden charts.
function onChartsReordered(visibleIds) {
    const fullIds = chartConfigs.map(c => c.id);
    const newIds = Sortable.utils.reorderSubset(fullIds, visibleIds);
    const byId = new Map(chartConfigs.map(c => [c.id, c]));
    chartConfigs = newIds.map(id => byId.get(id));
    currentChartIds = visibleIds.slice();
    saveChartConfigs();
}

function ensureChartSorter(container) {
    if (chartSorter) return;
    chartSorter = Sortable.attach(container, {
        itemSelector: '.chart-wrapper',
        handleSelector: '.drag-handle',
        getId: el => el.dataset.sortId,
        onReorder: onChartsReordered,
        onDragEnd: () => {
            if (pendingRender) {
                // Render the *current* chartConfigs: the drop just replaced the
                // array with the new order, and rendering the one captured
                // mid-drag would silently undo the user's reorder.
                const data = pendingRender;
                pendingRender = null;
                renderCharts(chartConfigs, data);
            }
        }
    });
}

// Render charts based on chart configs. With keepShown (Live / auto refresh),
// a chart already on screen stays even if its range has just emptied — it
// draws empty axes — instead of vanishing and jumping everything below it up.
function renderCharts(configs, dataBySeriesId, opts = {}) {
    lastDataBySeriesId = dataBySeriesId;
    const container = document.getElementById('charts-container');
    ensureChartSorter(container);
    if (chartSorter.isDragging() || (chartLayout && chartLayout.isResizing())) {
        pendingRender = dataBySeriesId;
        return;
    }

    const banner = document.getElementById('chart-error-banner');
    if (banner) banner.remove();
    syncAheadControl(); // a chart (and its forecast) may have gone

    const shown = new Set(opts.keepShown ? currentChartIds : []);
    const activeConfigs = configs.filter(config => shown.has(config.id) ||
        config.seriesIds.some(id => dataBySeriesId[id] && dataBySeriesId[id].data.length > 0));
    const newIds = activeConfigs.map(c => c.id);

    const canUpdateInPlace = newIds.length === currentChartIds.length &&
        newIds.every((id, i) => id === currentChartIds[i]) &&
        newIds.every(id => chartWrapperFor(id));

    if (canUpdateInPlace && newIds.length > 0) {
        // Update charts in-place using Plotly.react (no blink)
        activeConfigs.forEach(config => {
            const wrapper = chartWrapperFor(config.id);
            if (!wrapper) return;
            // A rename in Manage charts doesn't change structure
            const title = wrapper.querySelector('.chart-title');
            if (title && title.textContent !== config.name) title.textContent = config.name;
            setCollapsedClass(wrapper, config.collapsed);
            updateChartBell(config);
            if (window.Analysis) Analysis.syncStrip(config, wrapper);
            plotChart(config, dataBySeriesId);
        });
    } else {
        // Structure changed - full rebuild (keep fullscreen state)
        const fullscreenChart = container.querySelector('.chart-fullscreen');
        const fullscreenChartId = fullscreenChart ? fullscreenChart.id : null;
        if (fullscreenChart) document.body.classList.remove('chart-fullscreen-active');

        // Hold the grid's height while it's rebuilt: Plotly reads layout while
        // drawing, and a layout pass over the emptied grid would clamp the
        // page's scroll position and leave the reader somewhere else.
        container.style.minHeight = container.offsetHeight + 'px';
        const revealing = !!container.querySelector('.charts-loading') && activeConfigs.length > 0;
        if (window.Plotly) container.querySelectorAll('.chart-plot').forEach(div => Plotly.purge(div));
        C.clear(container);
        currentChartIds = newIds;

        activeConfigs.forEach(config => container.appendChild(createChartElement(config)));
        activeConfigs.forEach(updateChartBell);
        if (chartLayout) chartLayout.apply();
        activeConfigs.forEach(config => plotChart(config, dataBySeriesId));
        container.style.minHeight = '';
        if (revealing) {
            // Replacing the loading card: every chart is drawn by now, so they
            // fade in together (charts.css). Opacity only, so nothing moves.
            container.classList.add('is-revealing');
            setTimeout(() => container.classList.remove('is-revealing'), 900);
        }

        if (activeConfigs.length === 0) {
            container.appendChild(h('div.card.no-data-message', { style: { '--w': '12' } },
                h('div.empty', icon('clock'), h('div.empty-title', { text: 'No data in this time range' }),
                    h('div', { text: 'Try a longer range, or check that the series are still reporting.' }))));
        }

        if (fullscreenChartId) {
            const chartToRestore = document.getElementById(fullscreenChartId);
            if (chartToRestore && !chartToRestore.classList.contains('collapsed')) {
                chartToRestore.classList.add('chart-fullscreen');
                document.body.classList.add('chart-fullscreen-active');
                requestAnimationFrame(() => fitChart(chartToRestore.querySelector('.chart-plot')));
            }
        }
    }
}

function downloadChartCsv(chartId) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    const rows = [['series_id', 'series_name', 'units', 'timestamp_iso', 'timestamp_epoch', 'value']];
    seriesDataFor(config, lastDataBySeriesId).forEach(ts => {
        ts.data.forEach(p => rows.push([ts.id, ts.name, ts.units || '', new Date(p.timestamp * 1000).toISOString(), p.timestamp, p.value]));
    });
    const csv = rows.map(r => r.map(v => {
        const s = String(v);
        return /[",\n]/.test(s) ? `"${s.replace(/"/g, '""')}"` : s;
    }).join(',')).join('\n');
    const blob = new Blob([csv], { type: 'text/csv' });
    const a = h('a', { href: URL.createObjectURL(blob), download: `${(config.name || 'chart').replace(/[^\w.-]+/g, '_')}.csv` });
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
}

// ------------------------------------------------------------ toolbar
function toggleAutoRefresh() {
    autoRefreshEnabled = !autoRefreshEnabled;
    setSwitch(document.getElementById('auto-refresh-toggle'), autoRefreshEnabled);
    C.store.set('autoRefreshEnabled', autoRefreshEnabled);
    if (autoRefreshInterval) {
        clearInterval(autoRefreshInterval);
        autoRefreshInterval = null;
    }
    if (autoRefreshEnabled) {
        autoRefreshInterval = setInterval(liveTick, autoRefreshRate);
        updateCharts(true);
    }
}

function toggleSmoothing() {
    smoothingEnabled = !smoothingEnabled;
    setSwitch(document.getElementById('smoothing-toggle'), smoothingEnabled);
    C.store.set('smoothingEnabled', smoothingEnabled);
    updateCharts();
}

function changeDownsampleAlgorithm() {
    downsampleAlgorithm = document.getElementById('downsample-algorithm').value;
    C.store.set('downsampleAlgorithm', downsampleAlgorithm);
    updateCharts();
}

// ------------------------------------------------------------ settings
function openSettingsModal() {
    const savedAutoRefreshRate = C.store.get('autoRefreshRate') || '30';
    document.getElementById('auto-refresh-rate').value = savedAutoRefreshRate;
    document.getElementById('auto-refresh-rate-input').value = savedAutoRefreshRate;
    const savedMaxDatapoints = C.store.get('maxDatapoints') || '2000';
    document.getElementById('max-datapoints').value = savedMaxDatapoints;
    document.getElementById('max-datapoints-input').value = savedMaxDatapoints;
    ['auto-refresh-rate', 'max-datapoints'].forEach(id => syncRangeFill(document.getElementById(id)));
    C.openSettings('charts');
}

function syncRangeFill(range) {
    if (!range) return;
    const min = parseFloat(range.min), max = parseFloat(range.max), v = parseFloat(range.value);
    range.style.setProperty('--fill', `${((v - min) / (max - min)) * 100}%`);
}

function saveSettings() {
    const autoRefreshRateSeconds = parseInt(document.getElementById('auto-refresh-rate-input').value, 10);
    const maxDatapointsValue = parseInt(document.getElementById('max-datapoints-input').value, 10);
    if (!(autoRefreshRateSeconds >= 1 && autoRefreshRateSeconds <= 300)) {
        C.toast('Auto-refresh interval must be 1–300 seconds', 'warning');
        return;
    }
    if (!(maxDatapointsValue >= 100 && maxDatapointsValue <= 100000)) {
        C.toast('Max data points must be 100–100000', 'warning');
        return;
    }
    C.store.set('autoRefreshRate', autoRefreshRateSeconds);
    autoRefreshRate = autoRefreshRateSeconds * 1000;
    C.store.set('maxDatapoints', maxDatapointsValue);
    maxDatapoints = maxDatapointsValue;
    if (autoRefreshEnabled) {
        clearInterval(autoRefreshInterval);
        autoRefreshInterval = setInterval(liveTick, autoRefreshRate);
    }
    closeSettingsModal();
    updateCharts();
}

function loadChartSettings() {
    const rate = parseInt(C.store.get('autoRefreshRate') || '30', 10);
    autoRefreshRate = (rate >= 1 ? rate : 30) * 1000;
    const points = parseInt(C.store.get('maxDatapoints') || '2000', 10);
    maxDatapoints = points >= 100 ? points : 2000;
}

// ------------------------------------------------------------ manage charts modal
let manageModalWired = false;
let manageFocusId = null; // set: the dialog edits just this chart ("Edit chart")

function openManageChartsModal(createNew, chartId) {
    manageFocusId = chartId || null;
    document.getElementById('manage-charts-title').textContent = manageFocusId ? 'Edit chart' : 'Manage charts';
    document.querySelector('#manage-charts-modal .add-chart-btn').hidden = !!manageFocusId;
    const modal = document.getElementById('manage-charts-modal');
    if (!manageModalWired) {
        // Close inline search results when clicking outside them (wired once)
        modal.addEventListener('click', (e) => {
            if (!e.target.closest('.chart-search-container')) {
                modal.querySelectorAll('.chart-search-results').forEach(el => { el.hidden = true; });
            }
        });
        modal.addEventListener('modal:close', () => {
            closeColorPicker();
            modal.querySelectorAll('.chart-search-results').forEach(el => { el.hidden = true; });
            updateCharts();
        });
        manageModalWired = true;
    }
    if (createNew === true) {
        addNewChart(false);
    }
    renderManageChartsModal();
    C.openModal(modal);
    if (createNew === true) {
        const inputs = modal.querySelectorAll('.chart-series-search');
        const last = inputs[inputs.length - 1];
        if (last) setTimeout(() => { last.focus(); last.scrollIntoView({ block: 'nearest' }); }, 60);
    }
}

function closeManageChartsModal() {
    C.closeModal('manage-charts-modal'); // modal:close refreshes the charts
}

function renderManageChartsModal() {
    const list = document.getElementById('charts-list');
    C.clear(list);

    if (chartConfigs.length === 0) {
        list.appendChild(h('div.empty', icon('chart'), h('div.empty-title', { text: 'No charts yet' }),
            h('div', { text: 'Use “New chart” to create one.' })));
        return;
    }

    const shown = manageFocusId ? chartConfigs.filter(c => c.id === manageFocusId) : chartConfigs;
    shown.forEach((config) => {
        const index = chartConfigs.indexOf(config);
        const nameInput = h('input.input.chart-name-input', { type: 'text', placeholder: 'Chart name…', 'aria-label': 'Chart name' });
        nameInput.value = config.name;
        nameInput.addEventListener('input', () => renameChart(config.id, nameInput.value));

        const deleteBtn = h('button.btn.btn-ghost.btn-icon.btn-sm.delete-chart-btn', { type: 'button', title: 'Delete chart', 'aria-label': `Delete ${config.name}` }, icon('trash'));
        deleteBtn.addEventListener('click', async () => {
            const ok = await C.confirm({ title: `Delete “${config.name}”?`, body: 'The chart is removed from this browser. Its data stays on the server.', confirmLabel: 'Delete' });
            if (ok) deleteChart(config.id);
        });

        const pills = h('div.chart-series-pills');
        config.seriesIds.forEach((seriesId) => {
            const ts = availableTimeseriesMap[seriesId];
            const pill = h('span.series-pill', { title: ts ? (ts.description || ts.name) : seriesId },
                h('button.series-swatch', {
                    type: 'button', title: 'Change color', 'aria-label': `Change color of ${ts ? ts.name : seriesId}`,
                    style: { background: seriesSwatch(config, seriesId) },
                    onclick: (e) => { e.stopPropagation(); openColorPicker(e.currentTarget, config.id, seriesId); },
                }),
                window.Formulas && Formulas.isFormula(seriesId) && ts
                    ? h('button.series-pill-name.series-pill-formula', {
                        type: 'button', title: `${ts.description || ts.name}: edit formula`, 'aria-label': `Edit formula ${ts.name}`,
                        onclick: (e) => { e.stopPropagation(); editFormula(seriesId, config.id); },
                    }, icon('function', 'series-pill-fx'), ts.name)
                    : h('span.series-pill-name', { text: ts ? ts.name : `${seriesId} (missing)` }),
                ts && ts.units ? h('span.series-pill-unit', { text: ts.units }) : null,
                h('button.series-pill-remove', { type: 'button', 'aria-label': 'Remove series', title: 'Remove' }, icon('x')));
            pill.querySelector('.series-pill-remove').addEventListener('click', () => {
                removeSeriesFromChart(seriesId, config.id);
                renderManageChartsModal();
            });
            pills.appendChild(pill);
        });
        if (!config.seriesIds.length) pills.appendChild(h('span.subtle', { text: 'No series yet — search below to add some.' }));

        const searchInput = h('input.input.chart-series-search', { type: 'search', placeholder: 'Search to add series…', autocomplete: 'off', 'aria-label': 'Search series' });
        const searchResults = h('div.chart-search-results', { hidden: true, role: 'listbox' });
        searchInput.addEventListener('input', () => renderModalSearchResults(searchInput.value, config.id, searchResults));
        searchInput.addEventListener('focus', () => renderModalSearchResults(searchInput.value, config.id, searchResults));
        searchInput.addEventListener('keydown', (e) => {
            if (e.key === 'Escape' && !searchResults.hidden) {
                e.stopPropagation();
                searchResults.hidden = true;
            } else if (e.key === 'Enter') {
                const first = searchResults.querySelector('.search-result-item:not(.disabled)');
                if (first) { e.preventDefault(); first.click(); }
            }
        });
        const searchContainer = h('div.chart-search-container', h('svg'), searchInput, searchResults);
        searchContainer.replaceChild(icon('search', 'search-icon'), searchContainer.firstChild);

        list.appendChild(h('div.chart-config-card', { dataset: { chartId: config.id } },
            h('div.chart-config-header', h('span.chart-config-index', { text: String(index + 1) }), nameInput, deleteBtn),
            h('div.chart-config-body', pills, searchContainer)));
    });
}

// Render search results within the modal for a specific chart
function renderModalSearchResults(query, chartId, resultsContainer) {
    const config = chartConfigs.find(c => c.id === chartId);
    const normalizedQuery = query.toLowerCase().trim();

    let filtered = availableTimeseries;
    if (normalizedQuery !== '') {
        const words = normalizedQuery.split(/\s+/);
        filtered = filtered.filter(ts => {
            const searchText = [ts.name, ts.category, ...(ts.tags || []), ts.description, ts.units].join(' ').toLowerCase();
            return words.every(w => searchText.includes(w));
        });
    }

    // One axis per chart: once a chart has series, only same-unit series can join it
    let unitNote = null;
    if (config && config.seriesIds.length > 0) {
        const existingUnits = new Set(config.seriesIds.map(id => availableTimeseriesMap[id] && availableTimeseriesMap[id].units).filter(Boolean));
        if (existingUnits.size > 0) {
            filtered = filtered.filter(ts => existingUnits.has(ts.units));
            unitNote = `Showing series in ${[...existingUnits].join(', ')} — a chart has one y-axis.`;
        }
    }

    filtered = filtered.slice().sort((a, b) => (a.category || '').localeCompare(b.category || '') || a.name.localeCompare(b.name));

    C.clear(resultsContainer);
    if (unitNote) resultsContainer.appendChild(h('div.results-note', { text: unitNote }));
    // Always last: make a series from other series and add it here
    const formulaItem = h('div.search-result-item.formula-result', { role: 'option' },
        h('div.result-name', icon('function', 'result-fx'), 'New formula…'),
        h('div.result-meta', h('span', { text: 'A series worked out from others, like inside − outside' })));
    formulaItem.addEventListener('click', () => {
        resultsContainer.hidden = true;
        newFormula(chartId);
    });
    if (filtered.length === 0) {
        resultsContainer.appendChild(h('div.no-results', { text: 'No matching series' }));
        resultsContainer.appendChild(formulaItem);
        resultsContainer.hidden = false;
        return;
    }

    filtered.slice(0, 200).forEach(ts => {
        const isInChart = config && config.seriesIds.includes(ts.id);
        const item = h('div.search-result-item', { role: 'option', class: isInChart ? 'disabled' : '' },
            h('div.result-name', { text: ts.name }),
            h('div.result-meta', h('span.result-category', { text: ts.category || '' }), h('span.result-unit', { text: ts.units || '' })));
        if (isInChart) item.appendChild(icon('check', 'result-check'));
        if (!isInChart) {
            item.addEventListener('click', () => {
                addSeriesToChart(ts.id, chartId);
                renderManageChartsModal();
                const input = document.querySelector(`.chart-config-card[data-chart-id="${chartId}"] .chart-series-search`);
                if (input) input.focus();
            });
        }
        resultsContainer.appendChild(item);
    });
    resultsContainer.appendChild(formulaItem);
    resultsContainer.hidden = false;
}

// ------------------------------------------------------------ formula series (static/formulas.js)
/** Create a formula series; with a chart, add it there. */
async function newFormula(chartId) {
    if (!chartId && manageFocusId) chartId = manageFocusId; // "Edit chart" is about one chart
    const config = chartId && chartConfigs.find(c => c.id === chartId);
    const result = await Formulas.open({ chartId, seed: config ? config.seriesIds.filter(id => !Formulas.isFormula(id)).slice(0, 2) : [] });
    await afterFormulaChange(result);
}

async function editFormula(seriesId, chartId) {
    const result = await Formulas.open({ id: seriesId, chartId });
    await afterFormulaChange(result);
}

async function afterFormulaChange(result) {
    if (!result) return;
    await loadAvailableTimeseries();
    if (result.series && result.chartId && chartConfigs.some(c => c.id === result.chartId)) {
        addSeriesToChart(result.series.id, result.chartId);
    }
    const manage = document.getElementById('manage-charts-modal');
    if (C.isModalOpen(manage)) {
        renderManageChartsModal(); // the charts redraw when it closes
    } else {
        currentChartIds = [];
        updateCharts(true);
    }
}

function addNewChart(rerender = true) {
    chartConfigs.push({
        id: 'chart_' + Date.now(),
        name: `Chart ${chartConfigs.length + 1}`,
        seriesIds: [],
        nameManuallySet: false
    });
    saveChartConfigs();
    if (rerender) {
        renderManageChartsModal();
        const inputs = document.querySelectorAll('#charts-list .chart-series-search');
        const last = inputs[inputs.length - 1];
        if (last) setTimeout(() => last.focus(), 30);
    }
}

function deleteChart(chartId) {
    chartConfigs = chartConfigs.filter(c => c.id !== chartId);
    saveChartConfigs();
    if (manageFocusId === chartId) {
        closeManageChartsModal();
        return;
    }
    renderManageChartsModal();
}

// ------------------------------------------------------------ series color picker
function closeColorPicker() {
    C.colorPicker.close();
}

/**
 * Popover by a series swatch (Cockpit.colorPicker): the chart palette, a
 * custom color, back to the default, or a gradient by value.
 */
function openColorPicker(anchor, chartId, seriesId) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    const ts = availableTimeseriesMap[seriesId];
    const data = lastDataBySeriesId[seriesId];
    const swatch = () => { anchor.style.background = seriesSwatch(chartConfigs.find(c => c.id === chartId) || config, seriesId); };
    C.colorPicker.open(anchor, {
        value: seriesColor(config, seriesId),
        label: 'Series color',
        // on the overlay itself, not inside the scrolling, edge-faded dialog body
        host: document.getElementById('manage-charts-modal'),
        onChange: (color) => { setSeriesColor(chartId, seriesId, color); swatch(); },
        gradient: {
            value: seriesGradient(config, seriesId),
            units: ts ? ts.units : '',
            range: data ? yExtent(data.data.map(p => p.value)) : null,
            onChange: (g) => { setSeriesGradient(chartId, seriesId, g); swatch(); },
        },
    });
}

function renameChart(chartId, newName) {
    const config = chartConfigs.find(c => c.id === chartId);
    if (!config) return;
    config.name = newName;
    config.nameManuallySet = true;
    saveChartConfigs();
}

// Sync slider and number input values
function syncSliderAndInput(sliderId, inputId) {
    const slider = document.getElementById(sliderId);
    const input = document.getElementById(inputId);
    if (!slider || !input) return;
    slider.oninput = function () {
        input.value = this.value;
        syncRangeFill(slider);
    };
    const clampTo = (el) => {
        const min = parseInt(el.min, 10);
        const max = parseInt(el.max, 10);
        let val = parseInt(el.value, 10);
        if (isNaN(val) || val < min) val = min;
        else if (val > max) val = max;
        return val;
    };
    input.oninput = function () {
        const val = parseInt(this.value, 10);
        if (!isNaN(val)) {
            slider.value = Math.max(parseInt(this.min, 10), Math.min(parseInt(this.max, 10), val));
            syncRangeFill(slider);
        }
    };
    input.onblur = function () {
        const val = clampTo(this);
        this.value = val;
        slider.value = val;
        syncRangeFill(slider);
    };
}

// ------------------------------------------------------------ fullscreen
// Fullscreen is the header button (double-click stays Plotly's "reset zoom";
// it used to do both at once).
// Toggle fullscreen mode for a chart (chartDiv is the .chart-wrapper)
function toggleFullscreen(chartDiv) {
    const plotDiv = chartDiv.querySelector('.chart-plot');
    const on = !chartDiv.classList.contains('chart-fullscreen');
    document.querySelectorAll('.chart-fullscreen').forEach(el => el.classList.remove('chart-fullscreen'));
    chartDiv.classList.toggle('chart-fullscreen', on);
    document.body.classList.toggle('chart-fullscreen-active', on);
    const btn = chartDiv.querySelector('.fullscreen-btn');
    if (btn) {
        C.clear(btn).appendChild(icon(on ? 'minimize' : 'maximize'));
        btn.title = on ? 'Exit fullscreen' : 'Fullscreen';
    }
    if (on && chartDiv.classList.contains('collapsed')) toggleChartCollapsed(chartDiv.dataset.sortId);
    fitChart(plotDiv);
    setTimeout(() => fitChart(plotDiv), 350);
    checkResolution(); // fullscreen is usually wider than the grid
}

document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && !document.querySelector('.modal.open')) {
        const fullscreenChart = document.querySelector('.chart-fullscreen');
        if (fullscreenChart) toggleFullscreen(fullscreenChart);
    }
});

document.addEventListener('cockpit:theme', () => {
    if (Object.keys(lastDataBySeriesId).length) renderCharts(chartConfigs, lastDataBySeriesId);
});

// Handle tab visibility changes to prevent stale intervals from queuing up.
// On iOS Safari, the network stack may not be ready immediately when the app
// resumes from background, so we delay the first fetch to let it stabilize.
let visibilityResumeTimer = null;
const VISIBILITY_RESUME_DELAY_MS = 1500;

document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
        if (autoRefreshInterval) {
            clearInterval(autoRefreshInterval);
            autoRefreshInterval = null;
        }
        if (visibilityResumeTimer) {
            clearTimeout(visibilityResumeTimer);
            visibilityResumeTimer = null;
        }
    } else if (autoRefreshEnabled && !autoRefreshInterval) {
        const banner = document.getElementById('chart-error-banner');
        if (banner) banner.remove();
        visibilityResumeTimer = setTimeout(() => {
            visibilityResumeTimer = null;
            liveTick();
            autoRefreshInterval = setInterval(liveTick, autoRefreshRate);
        }, VISIBILITY_RESUME_DELAY_MS);
    }
});

function wireInputs() {
    syncSliderAndInput('auto-refresh-rate', 'auto-refresh-rate-input');
    syncSliderAndInput('max-datapoints', 'max-datapoints-input');
    // Editing the range by hand switches to a custom (fixed) range
    ['start-time', 'end-time'].forEach(id => {
        const el = document.getElementById(id);
        if (el) el.addEventListener('change', () => {
            activeRangeSeconds = null;
            syncRangeButtons();
            updateCharts();
        });
    });
}

C.registerCommands(() => {
    const ranges = [['Last 10 minutes', 600], ['Last hour', 3600], ['Last 6 hours', 21600], ['Last 24 hours', 86400],
        ['Last 7 days', 604800], ['Last 30 days', 2678400], ['Last year', 31536000]];
    const cmds = ranges.map(([title, secs]) => ({ group: 'Time range', icon: 'clock', title, run: () => setQuickRange(secs) }));
    cmds.push({ group: 'Charts', icon: 'plus', title: 'New chart', run: () => openManageChartsModal(true) });
    cmds.push({ group: 'Charts', icon: 'pencil', title: 'Manage charts', run: () => openManageChartsModal() });
    cmds.push({ group: 'Charts', icon: 'refresh', title: autoRefreshEnabled ? 'Turn live refresh off' : 'Turn live refresh on', run: toggleAutoRefresh });
    cmds.push({ group: 'Charts', icon: 'function', title: 'New formula series', keywords: 'derived math difference delta calculated', run: () => newFormula() });
    availableTimeseries.filter(t => t.derived).forEach(t => {
        cmds.push({ group: 'Charts', icon: 'function', title: `Edit formula: ${t.name}`, subtitle: t.description, keywords: 'derived', run: () => editFormula(t.id) });
    });
    chartConfigs.forEach(cfg => {
        const wrapper = chartWrapperFor(cfg.id);
        if (!wrapper) return;
        cmds.push({ group: 'Charts', icon: 'pencil', title: `Edit chart: ${cfg.name}`, keywords: 'color series rename', run: () => openManageChartsModal(false, cfg.id) });
        if (window.Analysis && Analysis.canAnalyze(cfg)) {
            cmds.push({ group: 'Charts', icon: 'trend-up', title: `Analyses: ${cfg.name}`, keywords: 'analyze battery life forecast prediction weather depletion', run: () => Analysis.open(cfg.id) });
        }
        cmds.push({ group: 'Charts', icon: 'maximize', title: `Fullscreen: ${cfg.name}`, run: () => toggleFullscreen(wrapper) });
        cmds.push({ group: 'Charts', icon: 'download', title: `Download CSV: ${cfg.name}`, run: () => downloadChartCsv(cfg.id) });
    });
    return cmds;
});

// After a node rename/merge (Data dialog): saved chart configs were remapped
// to the new series ids; reload them and the series list, then redraw.
window.onSeriesRenamed = async function () {
    await loadAvailableTimeseries();
    currentChartIds = [];
    updateCharts(true);
};

function boot() {
    wireInputs();
    initCharts();
}

// Start once the first cross-device sync pull has landed (capped at 2.5s; see Cockpit.sync)
C.ready.then(boot);
