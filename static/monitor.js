/**
 * Monitor page (/monitor) — clock, weather, markets, service health, Claude
 * usage and sensor tiles, laid out in a reorderable / resizable widget grid.
 *
 * Polls over HTTP (no socket). Sensor tiles are reconciled by id in place and
 * reorderable by drag (static/sortable.js); their order IS the
 * `selectedSensors` localStorage array (see CLAUDE.md).
 */

const C = window.Cockpit;
const { h, icon } = C;

// Default stock symbols
const DEFAULT_STOCK_SYMBOLS = ['AMD', 'INTC', '^IXIC', '^DJI', '^GSPC'];
const DEFAULT_STOCK_NAMES = {
    'AMD': 'AMD',
    'INTC': 'INTC',
    '^IXIC': 'NASDAQ',
    '^DJI': 'Dow Jones',
    '^GSPC': 'S&P 500'
};

// Date range options (in days)
const DATE_RANGE_OPTIONS = {
    '1w': { label: '1 Week', days: 7 },
    '1m': { label: '1 Month', days: 30 },
    '6m': { label: '6 Months', days: 182 },
    '1y': { label: '1 Year', days: 365 },
    '5y': { label: '5 Years', days: 1825 },
    '10y': { label: '10 Years', days: 3650 }
};

const DEFAULT_MAX_DATA_POINTS = 10000;

const STOCK_UPDATE_INTERVAL = 5 * 60 * 1000;   // 5 minutes
const WEATHER_UPDATE_INTERVAL = 10 * 60 * 1000; // 10 minutes
const STATUS_UPDATE_INTERVAL = 5000;           // 5 seconds
const SPARK_UPDATE_INTERVAL = 60 * 1000;       // sensor sparklines: 1 minute
const DEFAULT_SENSOR_UPDATE_INTERVAL = 5;      // seconds
const DEFAULT_SENSOR_MINMAX_HOURS = 24;        // hours for min/max range
const CLAUDE_USAGE_UPDATE_INTERVAL = 60 * 1000;

// Error codes from /api/claude/usage, mapped to what the tile should say.
const CLAUDE_USAGE_ERRORS = {
    no_credentials: 'No Claude credentials found',
    bad_credentials: 'Credentials unreadable',
    expired: 'Auth expired — run Claude Code to refresh',
    unauthorized: 'Auth rejected — run Claude Code to refresh',
    unreachable: 'Usage API unreachable',
    rate_limited: 'Rate limited by the usage API',
};

// While the usage API is rate limiting us, the refresh button is a no-op - pressing it
// again is what caused the lockout in the first place.
let claudeUsageBlockedUntil = 0;

function loadStockSettings() {
    const symbols = C.store.getJSON('stockSymbols', null);
    const names = C.store.getJSON('stockNames', null);
    const maxPoints = parseInt(C.store.get('stockMaxDataPoints'), 10);
    return {
        symbols: Array.isArray(symbols) && symbols.length ? symbols : DEFAULT_STOCK_SYMBOLS.slice(),
        names: names && typeof names === 'object' ? names : Object.assign({}, DEFAULT_STOCK_NAMES),
        dateRange: DATE_RANGE_OPTIONS[C.store.get('stockDateRange')] ? C.store.get('stockDateRange') : '1m',
        maxDataPoints: isFinite(maxPoints) && maxPoints > 0 ? maxPoints : DEFAULT_MAX_DATA_POINTS,
    };
}

function saveStockSettings(symbols, names, dateRange, maxDataPoints) {
    C.store.setJSON('stockSymbols', symbols);
    C.store.setJSON('stockNames', names);
    C.store.set('stockDateRange', dateRange);
    if (maxDataPoints !== undefined) C.store.set('stockMaxDataPoints', String(maxDataPoints));
}

// Read in initMonitor(), after the cross-device sync pull (C.ready)
let stockSettings = null;
let lastStockData = null;
let weatherLocation = null;

// Sensor settings
let availableTimeseries = [];
let selectedSensorIds = new Set();
let sensorUpdateInterval = DEFAULT_SENSOR_UPDATE_INTERVAL; // seconds
let sensorMinmaxHours = DEFAULT_SENSOR_MINMAX_HOURS;
let sensorIntervalId = null;
let sensorUpdateInProgress = false; // Guard against concurrent requests
let sensorSorter = null;            // drag-to-reorder controller (static/sortable.js)
const sensorSparks = {};            // id -> {t: [epoch s], v: [values]} for the tile charts
let sensorSparkWindow = null;       // {start, end} (epoch s) the tile charts span
const sensorThresholds = {};        // id -> [{op, value, name, firing}]: the alert lines on its chart
let sensorLayout = null;            // the tiles' sizes (Layout, resize only: order is selectedSensors)
const SENSOR_COLORS_KEY = 'monitor.sensorColors';   // {id: '#rrggbb'}, picked per tile (synced)
const SENSOR_GRADIENTS_KEY = 'monitor.sensorGradients';   // {id: gradient} (Cockpit.gradients), a line colored by value (synced)
const lastMinmax = {};              // id -> last good min/max (a failed lookup keeps it)
let monitorGrid = null;

function loadSensorSettings() {
    const saved = C.store.getJSON('selectedSensors', null);
    if (Array.isArray(saved)) selectedSensorIds = new Set(saved);
    const savedInterval = parseInt(C.store.get('sensorUpdateInterval'), 10);
    if (savedInterval >= 1) sensorUpdateInterval = savedInterval;
    const savedMinmax = parseInt(C.store.get('sensorMinmaxHours'), 10);
    if (savedMinmax >= 1) sensorMinmaxHours = savedMinmax;
    return selectedSensorIds;
}

function saveSensorSettings() {
    C.store.setJSON('selectedSensors', [...selectedSensorIds]);
    C.store.set('sensorUpdateInterval', String(sensorUpdateInterval));
    C.store.set('sensorMinmaxHours', String(sensorMinmaxHours));
}

function startSensorUpdates() {
    if (sensorIntervalId) clearInterval(sensorIntervalId);
    sensorIntervalId = setInterval(updateSensorDisplay, sensorUpdateInterval * 1000);
}

// ============================================================ init
async function initMonitor() {
    stockSettings = loadStockSettings();
    weatherLocation = C.store.get('weatherLocation') || null;
    monitorGrid = Layout.attach(document.getElementById('monitor-grid'), {
        key: 'widgets',
        minH: 120,
        onResize: (el) => {
            if (el.dataset.widgetId === 'stocks') resizeStockChart();
        },
    });

    // Claude usage tile: bootstrap on its own so the lookup neither delays the rest of
    // init nor gets skipped if something later in init fails. Keeps polling only when
    // the server reports the meter as enabled.
    updateClaudeUsage().then(enabled => {
        if (enabled) setInterval(updateClaudeUsage, CLAUDE_USAGE_UPDATE_INTERVAL);
    });

    initRangeControl();
    buildClockFace();
    updateClock();
    setInterval(updateClock, 1000);

    document.getElementById('weather-refresh').addEventListener('click', () => updateWeather(true));
    ['clock-24h-toggle', 'clock-seconds-toggle'].forEach(id => {
        const t = document.getElementById(id);
        t.addEventListener('click', () => setSwitch(t, t.getAttribute('aria-checked') !== 'true'));
    });
    const search = document.getElementById('sensor-search');
    if (search) search.addEventListener('input', () => filterSensorList(search.value));

    loadSensorSettings();
    updateStatus();
    setInterval(updateStatus, STATUS_UPDATE_INTERVAL);

    if (!weatherLocation) await initializeWeatherLocation();
    await loadAvailableTimeseries();

    updateStockChart();
    updateWeather();
    updateSensorDisplay();
    updateSensorSparks();

    setInterval(updateStockChart, STOCK_UPDATE_INTERVAL);
    setInterval(updateWeather, WEATHER_UPDATE_INTERVAL);
    setInterval(updateSensorSparks, SPARK_UPDATE_INTERVAL);
    startSensorUpdates();
}

function setSwitch(toggle, on) {
    toggle.classList.toggle('active', !!on);
    toggle.setAttribute('aria-checked', on ? 'true' : 'false');
}

// ============================================================ clock
function clockPrefs() {
    return {
        h24: C.store.get('cockpit.clock24h') === 'true',
        seconds: C.store.get('cockpit.clockSeconds') !== 'false',
    };
}

function buildClockFace() {
    const g = document.getElementById('clock-ticks');
    if (!g) return;
    const NS = 'http://www.w3.org/2000/svg';
    for (let i = 0; i < 60; i++) {
        const major = i % 5 === 0;
        const quarter = i % 15 === 0;
        const line = document.createElementNS(NS, 'line');
        line.setAttribute('x1', '100');
        line.setAttribute('x2', '100');
        line.setAttribute('y1', '10');
        line.setAttribute('y2', quarter ? '24' : major ? '20' : '15');
        line.setAttribute('class', quarter ? 'tick-quarter' : major ? 'tick-major' : 'tick-minor');
        line.setAttribute('transform', `rotate(${i * 6} 100 100)`);
        g.appendChild(line);
    }
    try {
        const tz = Intl.DateTimeFormat().resolvedOptions().timeZone;
        if (tz) document.getElementById('clock-zone').textContent = tz.replace(/_/g, ' ');
    } catch (e) { /* ignore */ }
}

function updateClock() {
    const now = new Date();
    const { h24, seconds } = clockPrefs();
    const el = document.getElementById('digital-time');
    let hours = now.getHours();
    let suffix = '';
    if (!h24) {
        suffix = hours >= 12 ? 'PM' : 'AM';
        hours = hours % 12 || 12;
    }
    const hh = h24 ? String(hours).padStart(2, '0') : String(hours);
    const mm = String(now.getMinutes()).padStart(2, '0');
    const ss = String(now.getSeconds()).padStart(2, '0');
    // In place, every second: no clear-then-refill (see Cockpit.morph)
    C.morph(el, [
        `${hh}:${mm}`,
        seconds ? h('span.clock-seconds', { text: `:${ss}` }) : null,
        suffix ? h('span.clock-suffix', { text: suffix }) : null,
    ]);
    setIf(document.getElementById('date-display'), 'textContent',
        now.toLocaleDateString(undefined, { weekday: 'long', month: 'long', day: 'numeric', year: 'numeric' }));

    const secondsDegrees = now.getSeconds() * 6;
    const minutesDegrees = now.getMinutes() * 6 + now.getSeconds() * 0.1;
    const hoursDegrees = (now.getHours() % 12) * 30 + now.getMinutes() * 0.5;
    document.getElementById('second-hand').setAttribute('transform', `rotate(${secondsDegrees} 100 100)`);
    document.getElementById('minute-hand').setAttribute('transform', `rotate(${minutesDegrees} 100 100)`);
    document.getElementById('hour-hand').setAttribute('transform', `rotate(${hoursDegrees} 100 100)`);
}

// ============================================================ weather
async function initializeWeatherLocation() {
    try {
        // Free IP geolocation for a sensible first-run default; the user can
        // set a location in Settings → Weather & clock.
        const response = await fetch('https://ipapi.co/json/');
        const data = await response.json();
        if (data.city && data.region) {
            weatherLocation = `${data.city}, ${data.region}`;
            C.store.set('weatherLocation', weatherLocation);
        }
    } catch (error) {
        console.warn('IP geolocation failed; set a weather location in Settings:', error.message);
    }
}

/** WMO weather code (what Open-Meteo sends) -> icon name */
function weatherIconFor(code, isDay) {
    if (code === null || code === undefined) return 'cloud';
    if (code === 0) return isDay === false ? 'moon' : 'sun';
    if (code <= 2) return isDay === false ? 'cloud-moon' : 'cloud-sun';
    if (code === 45 || code === 48) return 'cloud-fog';
    if (code >= 95) return 'cloud-lightning';
    // freezing drizzle and rain (56, 57, 66, 67) too: ice on the ground, not rain
    if ([56, 57, 66, 67, 71, 73, 75, 77, 85, 86].includes(code)) return 'cloud-snow';
    if (code >= 51) return 'cloud-rain';
    return 'cloud';
}

function setWeatherIcon(name) {
    const wrap = document.getElementById('weather-icon');
    if (wrap.dataset.kind === name && wrap.firstChild) return;
    C.morph(wrap, icon(name));
    wrap.dataset.kind = name;
}

async function updateWeather(manual = false) {
    const tempEl = document.querySelector('.weather-temp');
    const condEl = document.querySelector('.weather-condition');
    const locEl = document.getElementById('weather-location-text');

    if (!weatherLocation) {
        tempEl.textContent = '--°';
        condEl.textContent = 'No location set';
        locEl.textContent = 'Set one in Settings → Weather & clock';
        return;
    }

    const btn = document.getElementById('weather-refresh');
    if (manual) btn.classList.add('spinning');
    const maxRetries = 3;
    try {
        for (let attempt = 1; attempt <= maxRetries; attempt++) {
            try {
                const data = await C.postJSON('/api/weather', { location: weatherLocation }, 45000);
                if (!data.success) throw new Error(data.error || 'Failed to fetch weather data');
                renderWeather(data);
                return;
            } catch (error) {
                console.warn(`Weather fetch attempt ${attempt}/${maxRetries} failed:`, error.message);
                const noSuchPlace = error.status === 404;
                if (attempt < maxRetries && error.name !== 'TypeError' && !noSuchPlace) {
                    await new Promise(r => setTimeout(r, 5000 * attempt));
                } else {
                    tempEl.textContent = '--°';
                    condEl.textContent = noSuchPlace ? error.message : 'Weather unavailable';
                    locEl.textContent = weatherLocation;
                    return;
                }
            }
        }
    } finally {
        btn.classList.remove('spinning');
    }
}

function renderWeather(data) {
    document.querySelector('.weather-temp').textContent = `${Math.round(data.temperature)}°`;
    document.querySelector('.weather-condition').textContent = data.condition || '';
    // A place of yours near the town (Charts → Data → Sources) stands in for it
    const where = document.getElementById('weather-location-text');
    where.textContent = data.place ? `${data.place} · ${data.location}` : data.location;
    const read = data.thermometer;
    where.parentNode.title = [
        read && `Temperature: ${read.name}, ${new Date(read.at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}`,
        `Forecast: ${data.forecast_by}${data.forecast_by === 'Open-Meteo' ? '' : ' (Open-Meteo)'}`,
    ].filter(Boolean).join('\n');
    setWeatherIcon(weatherIconFor(data.weather_code, data.is_day));

    // Refreshed in place (Cockpit.morph): emptying these, even for a moment,
    // let iOS clamp the scroll position of a reader at the bottom of the page.
    const stats = document.getElementById('weather-stats');
    const stat = (iconName, label, value) => value === null || value === undefined ? null
        : h('div.wstat', icon(iconName), h('span.wstat-label', { text: label }), h('span.wstat-val.tnum', { text: value }));
    C.morph(stats, [
        stat('thermometer', 'Feels like', data.feels_like !== null && data.feels_like !== undefined ? `${Math.round(data.feels_like)}°` : null),
        stat('arrow-up', 'High / low', data.high !== null && data.high !== undefined ? `${Math.round(data.high)}° / ${Math.round(data.low)}°` : null),
        stat('droplet', 'Humidity', data.humidity !== null && data.humidity !== undefined ? `${data.humidity}%` : null),
        stat('wind', 'Wind', data.wind_mph !== null && data.wind_mph !== undefined ? `${Math.round(data.wind_mph)} mph ${data.wind_dir || ''}`.trim() : null),
    ]);

    C.morph(document.getElementById('weather-forecast'), (data.forecast || []).map((day, i) => {
        const d = new Date(`${day.date}T12:00:00`);
        const label = i === 0 ? 'Today' : d.toLocaleDateString(undefined, { weekday: 'short' });
        return h('div.fday', { title: day.condition || '' },
            h('span.fday-name', { text: label }),
            icon(weatherIconFor(day.weather_code, true)),
            h('span.fday-temps.tnum',
                h('b', { text: `${Math.round(day.high)}°` }),
                h('span', { text: `${Math.round(day.low)}°` })));
    }));
}

// ============================================================ status
let servicesList = null;

async function updateStatus() {
    try {
        if (!servicesList) {
            servicesList = (await C.fetchJSON('/api/services')).filter(s => s.enabled !== false);
        }
        const [statusData, systemData] = await Promise.all([C.fetchJSON('/api/status'), C.fetchJSON('/api/system')]);
        C.setConnection('ok');
        renderServiceGlance(statusData);

        document.getElementById('uptime-status').textContent = systemData.uptime || '—';
        const diskPercent = systemData.disk_percent || 0;
        document.getElementById('disk-status').textContent = `${diskPercent}% used · ${systemData.disk_free_gb || 0} GB free`;
        const temp = systemData.cpu_temp !== null && systemData.cpu_temp !== undefined ? ` · ${Math.round(systemData.cpu_temp)}°F` : '';
        document.getElementById('cpu-status').textContent = systemData.cpu_percent !== undefined ? `${Math.round(systemData.cpu_percent)}%${temp}` : '—';
        if (systemData.hostname) document.getElementById('hostname-title').textContent = systemData.hostname;
    } catch (error) {
        console.error('Error updating status:', error);
        C.setConnection('offline', 'Server unreachable');
    }
}

function renderServiceGlance(statusData) {
    const container = document.getElementById('service-indicators');
    if (!servicesList || !servicesList.length) {
        C.clear(container).appendChild(h('div.subtle', { text: 'No services configured' }));
        return;
    }
    const existing = new Map();
    container.querySelectorAll('.glance-item').forEach(el => existing.set(el.dataset.id, el));
    if (existing.size !== servicesList.length) {
        C.clear(container);
        existing.clear();
        servicesList.forEach(service => {
            const el = h('div.glance-item', { dataset: { id: service.id } },
                h('span.dot'), h('span.glance-name', { text: C.humanizeName(service.display_name || service.name) }));
            container.appendChild(el);
            existing.set(service.id, el);
        });
    }
    let up = 0;
    let degraded = 0;
    servicesList.forEach(service => {
        const s = statusData[service.id];
        // Handle both old format (boolean) and new format (object)
        const isActive = typeof s === 'boolean' ? s : !!(s && s.running);
        // Running, but its own health check reports a problem (health_url)
        const health = isActive && s.health && s.health.ok === false ? s.health : null;
        if (isActive) up++;
        if (health) degraded++;
        const el = existing.get(service.id);
        el.classList.toggle('is-down', !isActive);
        el.classList.toggle('is-warn', !!health);
        setIf(el.querySelector('.dot'), 'className', `dot ${health ? 'warn' : isActive ? 'ok' : 'bad'}`);
        const since = s && typeof s === 'object' ? s.since : null;
        const uptime = isActive && since ? ` · up ${C.formatDuration(Date.now() / 1000 - since)}` : '';
        const problem = health
            ? ` · ${health.summary || 'unhealthy'}${health.since ? ` for ${C.formatDuration(Date.now() / 1000 - health.since)}` : ''}`
            : '';
        setIf(el, 'title', `${el.textContent}: ${isActive ? 'running' : 'stopped'}${problem}${uptime}`);
    });
    const summary = document.getElementById('services-glance-summary');
    const running = up === servicesList.length ? `All ${up} running` : `${up}/${servicesList.length} running`;
    setIf(summary, 'textContent', degraded ? `${running} · ${degraded} degraded` : running);
    summary.classList.toggle('is-warn', up !== servicesList.length || degraded > 0);
}

// ============================================================ stocks
function initRangeControl() {
    const group = document.getElementById('stock-range');
    const sync = () => group.querySelectorAll('button').forEach(b =>
        b.setAttribute('aria-pressed', b.dataset.range === stockSettings.dateRange ? 'true' : 'false'));
    sync();
    group.addEventListener('click', (e) => {
        const b = e.target.closest('button[data-range]');
        if (!b) return;
        onDateRangeChange(b.dataset.range);
        sync();
    });
}

function onDateRangeChange(value) {
    stockSettings.dateRange = value;
    saveStockSettings(stockSettings.symbols, stockSettings.names, value, stockSettings.maxDataPoints);
    updateStockChart();
}

let stockRequestSeq = 0;

async function updateStockChart() {
    const seq = ++stockRequestSeq;
    const chartEl = document.getElementById('stock-chart');
    try {
        const { symbols, dateRange, maxDataPoints } = stockSettings;
        const rangeDays = DATE_RANGE_OPTIONS[dateRange] ? DATE_RANGE_OPTIONS[dateRange].days : 30;
        // Plotly loads alongside the quotes (it's only needed here, so the page doesn't wait for it)
        const plotlyReady = C.plotly();
        plotlyReady.catch(() => {}); // awaited below; don't report it twice if the quotes fail first
        const data = await C.postJSON('/api/stocks/daily-change', { symbols, days: rangeDays, max_points: maxDataPoints }, 60000);
        if (seq !== stockRequestSeq) return; // a newer range was picked meanwhile
        if (!data.success) throw new Error(data.error || 'Failed to fetch stock data');
        lastStockData = data.data;
        await plotlyReady;
        if (seq !== stockRequestSeq) return;
        drawStockChart();
    } catch (error) {
        if (seq !== stockRequestSeq) return;
        console.error('Error updating stock chart:', error);
        // A failed refresh keeps the last good chart and legend: swapping them
        // for an error box changes the card's height and jumps the page.
        if (lastStockData && chartEl.querySelector('.main-svg')) return;
        if (typeof Plotly !== 'undefined') Plotly.purge(chartEl);
        C.clear(chartEl).appendChild(h('div.empty',
            icon('alert-triangle'), h('div.empty-title', { text: 'Market data unavailable' }), h('div', { text: error.message })));
        C.clear(document.getElementById('stock-legend'));
    }
}

// The readout's header is the point's date label (x is a sample index).
const STOCK_READOUT = {
    formatX: ({ input, index }) => ({ title: (input.text && input.text[index]) || '' }),
    formatValue: y => ({ text: `${y >= 0 ? '+' : ''}${y.toFixed(2)}%`, tone: y >= 0 ? 'up' : 'down' }),
};

function drawStockChart() {
    const stockData = lastStockData;
    if (!stockData || typeof Plotly === 'undefined') return;
    const { symbols, names } = stockSettings;
    const chartEl = document.getElementById('stock-chart');
    const colors = C.seriesColors();

    // X positions are sample indices (so nights/weekends don't leave gaps);
    // label ticks from the first symbol's dates, as many as fit the width.
    let tickvals = [];
    let ticktext = [];
    const first = symbols.map(s => stockData[s]).find(d => d && d.date_labels);
    if (first) {
        const labels = first.date_labels;
        const width = chartEl.clientWidth || 400;
        const numTicks = Math.min(Math.max(3, Math.floor(width / 90)), labels.length);
        const step = Math.max(1, Math.floor(labels.length / numTicks));
        for (let i = 0; i < labels.length; i += step) {
            tickvals.push(i);
            ticktext.push(labels[i]);
        }
    }

    const traces = [];
    const legendItems = [];
    symbols.forEach((symbol, i) => {
        const d = stockData[symbol];
        const color = colors[i % colors.length];
        const name = names[symbol] || symbol;
        if (!d || !d.cumulative_return) {
            legendItems.push(h('span.legend-item.is-missing', { title: d && d.error ? d.error : 'No data' },
                h('span.legend-swatch', { style: { background: color } }), h('span', { text: name }), h('span.legend-val', { text: 'n/a' })));
            return;
        }
        traces.push({
            x: d.indices || d.date_labels || [],
            y: d.cumulative_return,
            text: d.date_labels,
            type: 'scatter',
            mode: 'lines',
            name,
            line: { width: 2, color, shape: 'linear' },
        });
        const last = d.cumulative_return[d.cumulative_return.length - 1];
        legendItems.push(h('span.legend-item', { title: symbol },
            h('span.legend-swatch', { style: { background: color } }),
            h('span.legend-name', { text: name }),
            h('span', { class: `legend-val ${last >= 0 ? 'up' : 'down'}`, text: `${last >= 0 ? '+' : ''}${last.toFixed(2)}%` })));
    });

    C.morph(document.getElementById('stock-legend'), legendItems);   // in place: see Cockpit.morph

    const theme = C.plotlyTheme();
    const layout = Object.assign(theme, {
        margin: { l: 44, r: 12, t: 6, b: 28 },
        showlegend: false,
        hovermode: false, // ChartReadout shows the values (see chart-readout.js)
        dragmode: ChartReadout.touchFirst ? false : 'zoom',
        autosize: true,
    });
    layout.xaxis = Object.assign(theme.xaxis, {
        showgrid: false,
        tickvals: tickvals.length ? tickvals : undefined,
        ticktext: ticktext.length ? ticktext : undefined,
        tickangle: 0,
        zeroline: false,
    });
    layout.yaxis = Object.assign(theme.yaxis, {
        ticksuffix: '%',
        zeroline: true,
        zerolinewidth: 1,
    });

    if (!chartEl.querySelector('.main-svg')) C.clear(chartEl);
    Plotly.react(chartEl, traces, layout, { responsive: true, displayModeBar: false });
    ChartReadout.attach(chartEl, STOCK_READOUT);
}

function resizeStockChart() {
    const chartEl = document.getElementById('stock-chart');
    if (chartEl && chartEl.querySelector('.main-svg') && typeof Plotly !== 'undefined') {
        Plotly.Plots.resize(chartEl);
    }
}

document.addEventListener('cockpit:theme', () => drawStockChart());

// ============================================================ Claude usage
/**
 * Format how long until a limit window resets, e.g. "Resets in 2h 14m · 8:29 PM".
 */
function formatClaudeReset(resetsAt) {
    if (!resetsAt) return '';
    const resetDate = new Date(resetsAt);
    if (isNaN(resetDate.getTime())) return '';
    const clock = resetDate.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
    const minutesAway = Math.round((resetDate.getTime() - Date.now()) / 60000);
    if (minutesAway <= 0) return `Resets ${clock}`;
    const days = Math.floor(minutesAway / (60 * 24));
    const hours = Math.floor((minutesAway % (60 * 24)) / 60);
    const minutes = minutesAway % 60;
    let away;
    if (days > 0) away = `${days}d ${hours}h`;
    else if (hours > 0) away = `${hours}h ${minutes}m`;
    else away = `${minutes}m`;
    const dayLabel = days > 0 ? resetDate.toLocaleDateString([], { weekday: 'short' }) + ' ' : '';
    return `Resets in ${away} · ${dayLabel}${clock}`;
}

/** Build one limit row (session / weekly / model-scoped weekly). */
function buildClaudeUsageItem(limit) {
    const used = Math.max(0, Math.min(100, limit.percent_used));
    const remaining = Math.round(limit.percent_remaining);
    // Labels include model display names straight from the API - keep them as text.
    const item = h('div', { class: `claude-usage-item severity-${limit.severity || 'normal'}` },
        h('div.claude-usage-header',
            h('div.claude-usage-label', { text: C.humanizeName(limit.label) }),
            h('div.claude-usage-remaining.tnum', { text: `${remaining}% left` })),
        h('div.meter.claude-usage-bar', h('div.meter-fill.claude-usage-bar-fill', { style: { width: `${used}%` } })));
    // Always there (hidden without a reset time), so a window starting or
    // ending doesn't change the card's height and move the page under it
    const resetText = formatClaudeReset(limit.resets_at);
    item.appendChild(h('div', { class: `claude-usage-reset${resetText ? '' : ' is-empty'}`, text: resetText || '\u00a0' }));
    return item;
}

/**
 * Update the Claude usage tile. Hidden unless the server reports the meter as
 * enabled, so a Pi with no Claude credentials shows no trace of it. Returns
 * true if enabled (used to decide whether to keep polling). Pass force to
 * bypass the server-side cache (the refresh button).
 */
async function updateClaudeUsage(force = false) {
    const card = document.getElementById('claude-usage-card');
    const container = document.getElementById('claude-usage-content');
    if (!card || !container) return false;

    let data;
    try {
        data = await C.fetchJSON(`/api/claude/usage${force ? '?force=1' : ''}`);
    } catch (error) {
        console.error('Error updating Claude usage:', error);
        // Leave whatever is on screen rather than blanking the tile on a blip.
        return card.style.display !== 'none';
    }

    if (!data || !data.enabled) {
        card.style.display = 'none';
        return false;
    }

    card.style.display = '';

    // The usage API rate limits aggressively; while it is doing so, gray the button out
    // so a frustrated click can't extend the lockout.
    claudeUsageBlockedUntil = data.error === 'rate_limited' && data.retry_after
        ? Date.now() + data.retry_after * 1000
        : 0;
    const button = document.getElementById('claude-usage-refresh');
    if (button) button.classList.toggle('disabled', claudeUsageBlockedUntil > Date.now());

    // The rows are refreshed in place (Cockpit.morph), never cleared and
    // rebuilt: emptying them for even a moment let iOS clamp the scroll
    // position of a reader at the bottom of the page, who then jumped up by
    // the card's height every minute (2026-12-20).
    if (!data.available) {
        C.morph(container, h('div.claude-usage-message', icon('alert-circle'), h('span', { text: describeClaudeUsageError(data) })));
        return true;
    }

    const limits = data.limits || [];
    if (limits.length === 0) {
        C.morph(container, h('div.claude-usage-message', { text: 'No limits reported' }));
        return true;
    }

    // Server fell back to the last good reading (rate limit, network blip, ...). Numbers
    // are real but not current, so say so rather than passing them off as live.
    // The line is always there (hidden when fresh) and never wraps, so going
    // stale or recovering doesn't change the card's height and jump the page.
    const asOf = data.stale && data.fetched_at
        ? new Date(data.fetched_at * 1000).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })
        : null;
    const staleText = data.stale
        ? `${describeClaudeUsageError(data)} · showing ${asOf ? `reading from ${asOf}` : 'last reading'}`
        : 'Live';
    C.morph(container, [
        ...limits.map(buildClaudeUsageItem),
        h('div', { class: `claude-usage-stale${data.stale ? '' : ' is-fresh'}`, title: data.stale ? staleText : '' },
            icon('history'), h('span', { text: staleText })),
    ]);
    return true;
}

/** Turn an error payload into tile text, including the rate-limit countdown. */
function describeClaudeUsageError(data) {
    const base = CLAUDE_USAGE_ERRORS[data.error] || 'Usage unavailable';
    if (data.error === 'rate_limited' && data.retry_after) {
        const seconds = Math.max(1, Math.round(data.retry_after));
        const wait = seconds >= 60 ? `${Math.ceil(seconds / 60)}m` : `${seconds}s`;
        return `${base} · retry in ${wait}`;
    }
    return base;
}

/**
 * Refresh button handler: skip the server-side cache and re-render immediately.
 * The spin runs for as long as the request takes, with a floor so a cache-warm
 * response still reads as "something happened".
 */
let claudeUsageRefreshing = false;

async function refreshClaudeUsage() {
    if (claudeUsageRefreshing || Date.now() < claudeUsageBlockedUntil) return;
    claudeUsageRefreshing = true;
    const button = document.getElementById('claude-usage-refresh');
    if (button) button.classList.add('spinning');
    try {
        await Promise.all([updateClaudeUsage(true), new Promise(resolve => setTimeout(resolve, 500))]);
    } finally {
        claudeUsageRefreshing = false;
        if (button) button.classList.remove('spinning');
    }
}

// ============================================================ sensors
async function loadAvailableTimeseries() {
    try {
        availableTimeseries = await C.fetchJSON('/api/timeseries/list');
    } catch (error) {
        console.error('Error loading timeseries list:', error);
        availableTimeseries = [];
    }
}

function formatSensorValue(v) {
    if (typeof v !== 'number') return String(v);
    return v.toFixed(2);
}

/** Turn one API sensor record into the plain values a tile displays. */
function buildSensorView(sensor, minmax, rangeLabel) {
    const meta = availableTimeseries.find(t => t.id === sensor.id) || {};
    const view = { id: sensor.id, name: sensor.name, units: sensor.units || '', category: meta.category || sensor.category || '', hasData: false };
    if (!sensor.data || sensor.data.length === 0) return view;

    const latest = sensor.data[sensor.data.length - 1];
    view.hasData = true;
    view.value = formatSensorValue(latest.value);
    view.timestamp = latest.timestamp;

    // Trend arrow based on slope over the min/max window
    if (minmax && minmax.oldest !== null && minmax.oldest !== undefined && typeof latest.value === 'number') {
        const slope = latest.value - minmax.oldest;
        view.trend = slope > 0.01 ? 'up' : slope < -0.01 ? 'down' : 'flat';
    }
    if (minmax && typeof minmax.min === 'number' && typeof minmax.max === 'number') {
        view.minmax = [`${rangeLabel} min ${minmax.min.toFixed(2)}`, `max ${minmax.max.toFixed(2)}`];
    }
    return view;
}

const TREND_ICONS = { up: 'arrow-up', down: 'arrow-down', flat: 'arrow-right' };

function createSensorTile(id) {
    const swatch = h('button.sensor-swatch', {
        type: 'button', title: 'Line color',
        onclick: (e) => { e.stopPropagation(); openSensorColor(swatch, id); },
    });
    const item = h('div.sensor-item', { dataset: { sortId: id } },
        h('button.drag-handle', { type: 'button', title: 'Drag to reorder', 'aria-label': 'Drag to reorder sensor' }),
        h('div.sensor-head', swatch, h('span.sensor-name')),
        h('div.sensor-value-row',
            h('span.sensor-value.tnum'),
            h('span.sensor-units'),
            h('div.sensor-trend')),
        h('div.sensor-minmax.tnum'),
        sensorChartSkeleton());
    applySensorColor(item, id);
    return item;
}

/**
 * A tile's chart: the last min/max window of readings against time, its two
 * bounds on a tiny y axis, start / middle / now under it, and a dashed line at
 * each alert threshold set on the sensor. It fills whatever height the tile
 * has (a tile can be resized), so it's HTML around an SVG that stretches.
 */
function sensorChartSkeleton() {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('class', 'sparkline sensor-spark');
    svg.setAttribute('viewBox', `0 0 100 ${SENSOR_CHART_H}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    const area = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    area.setAttribute('class', 'area');
    const line = document.createElementNS('http://www.w3.org/2000/svg', 'path');
    line.setAttribute('class', 'line');
    svg.append(area, line);
    return h('div.sensor-chart.is-empty', { 'aria-hidden': 'true' },
        h('div.sensor-y', h('span.sensor-y-max'), h('span.sensor-y-min')),
        h('div.sensor-plot', svg),
        h('div.sensor-x', h('span.sensor-x-start'), h('span.sensor-x-mid'), h('span.sensor-x-end')));
}

/** Write a view's values into an existing tile (text only — names come from config). */
/** Set a property only if it changed: a refresh that rewrites identical
 *  content still churns the DOM (and was what tripped WebKit's anchoring). */
function setIf(el, prop, value) {
    if (el[prop] !== value) el[prop] = value;
}

/** Write a view's values into an existing tile (text only — names come from config). */
function updateSensorTile(item, view) {
    const nameEl = item.querySelector('.sensor-name');
    setIf(nameEl, 'textContent', view.name);
    setIf(nameEl, 'title', view.category ? `${view.name} · ${view.category}` : view.name);
    const swatch = item.querySelector('.sensor-swatch');
    if (swatch.getAttribute('aria-label') !== `Line color for ${view.name}`) swatch.setAttribute('aria-label', `Line color for ${view.name}`);
    if (item.dataset.units !== (view.units || '')) item.dataset.units = view.units || '';

    setIf(item.querySelector('.sensor-value'), 'textContent', view.hasData ? view.value : 'No data');
    setIf(item.querySelector('.sensor-units'), 'textContent', view.hasData ? view.units : '');

    const trendEl = item.querySelector('.sensor-trend');
    setIf(trendEl, 'className', 'sensor-trend' + (view.trend ? ` trend-${view.trend}` : ''));
    if (trendEl.dataset.trend !== (view.trend || '')) {
        trendEl.dataset.trend = view.trend || '';
        C.morph(trendEl, view.trend ? icon(TREND_ICONS[view.trend]) : []);
    }
    setIf(trendEl, 'hidden', !view.trend);
    setIf(trendEl, 'title', view.trend ? `Trend over the last ${sensorMinmaxHours}h` : '');

    const minmaxEl = item.querySelector('.sensor-minmax');
    // The line keeps its slot when empty (visibility, not display) so a tile's
    // height never depends on whether min/max has loaded.
    const lines = view.minmax || [' '];
    if (minmaxEl.dataset.text !== lines.join('|')) {
        minmaxEl.dataset.text = lines.join('|');
        C.morph(minmaxEl, lines.map(line => h('span', { text: line })));
    }
    setIf(minmaxEl.style, 'visibility', view.minmax ? '' : 'hidden');

    if (item.classList.contains('sensor-no-data') === view.hasData) item.classList.toggle('sensor-no-data', !view.hasData);
    setIf(item, 'title', view.timestamp ? `Updated ${C.formatAgo(view.timestamp * 1000)}` : '');
    drawSensorSpark(item, view.id);
}

const SENSOR_CHART_H = 40;   // the plot's SVG units (it stretches to the tile)

/** A step of 1, 2, 2.5 or 5 × 10^k, about `raw` (axis bounds land on it). */
function niceStep(raw) {
    const p = Math.pow(10, Math.floor(Math.log10(raw)));
    const f = raw / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
}

/**
 * The y range of a tile's chart: its readings, plus any alert threshold no
 * further outside them than their own spread (one far off would flatten the
 * line to nothing; its rule still shows on Charts), widened to round numbers.
 */
function sensorAxis(values, thresholds) {
    let lo = Math.min(...values);
    let hi = Math.max(...values);
    const slack = Math.max(hi - lo, Math.abs(hi) * 0.01, 0.1);
    const shown = thresholds.filter(t => t.value >= lo - slack && t.value <= hi + slack);
    shown.forEach(t => { lo = Math.min(lo, t.value); hi = Math.max(hi, t.value); });
    if (hi - lo < 1e-9) { lo -= 0.5; hi += 0.5; }
    const step = niceStep((hi - lo) / 2);
    const top = Math.ceil(hi / step - 1e-9) * step;
    let bottom = Math.floor(lo / step + 1e-9) * step;
    if (top - bottom < 1e-9) bottom = top - step;
    return { lo: bottom, hi: top, shown };
}

const fmtAxis = v => String(+v.toFixed(4));

function fmtAxisTime(sec, spanHours) {
    const d = new Date(sec * 1000);
    return spanHours <= 36 ? d.toLocaleTimeString([], { hour: 'numeric' }) : d.toLocaleDateString([], { weekday: 'short' });
}

function setAttr(el, name, value) {
    if (el.getAttribute(name) !== value) el.setAttribute(name, value);
}

/** Draw (or update in place) a tile's chart from sensorSparks / sensorThresholds. */
function drawSensorSpark(item, id) {
    const chart = item.querySelector('.sensor-chart');
    if (!chart) return;
    const data = sensorSparks[id];
    const win = sensorSparkWindow;
    const pts = [];
    if (data && win) data.t.forEach((t, i) => { if (typeof data.v[i] === 'number' && isFinite(data.v[i])) pts.push([t, data.v[i]]); });
    const line = chart.querySelector('path.line');
    const area = chart.querySelector('path.area');
    const empty = pts.length < 2;
    if (chart.classList.contains('is-empty') !== empty) chart.classList.toggle('is-empty', empty);
    if (empty) {
        setAttr(line, 'd', '');
        setAttr(area, 'd', '');
        paintSensorGradient(chart, id, null);
        syncThresholdLines(chart, [], 0, 1, item.dataset.units);
        return;
    }
    const { lo, hi, shown } = sensorAxis(pts.map(p => p[1]), sensorThresholds[id] || []);
    const W = 100;
    const H = SENSOR_CHART_H;
    const span = Math.max(1, win.end - win.start);
    const x = t => Math.max(0, Math.min(W, ((t - win.start) / span) * W));
    const y = v => H * (1 - (v - lo) / (hi - lo));
    // A silence longer than four of the chart's steps is a gap, not a slope
    // (for a sensor that reports less often than that, longer than three of its own)
    const steps = pts.slice(1).map((p, i) => p[0] - pts[i][0]).sort((a, b) => a - b);
    const gap = Math.max((span / 40) * 4, steps[steps.length >> 1] * 3);
    let d = '';
    let fill = '';
    let segStart = 0;
    const closeSeg = (end) => {
        if (end - segStart < 1) return;
        const seg = pts.slice(segStart, end + 1);
        const path = seg.map((p, i) => `${i ? 'L' : 'M'}${x(p[0]).toFixed(2)} ${y(p[1]).toFixed(2)}`).join('');
        d += path;
        fill += `${path}L${x(seg[seg.length - 1][0]).toFixed(2)} ${H}L${x(seg[0][0]).toFixed(2)} ${H}Z`;
    };
    for (let i = 1; i < pts.length; i++) {
        if (pts[i][0] - pts[i - 1][0] > gap) { closeSeg(i - 1); segStart = i; }
    }
    closeSeg(pts.length - 1);
    setAttr(line, 'd', d);
    setAttr(area, 'd', fill);
    const values = pts.map(p => p[1]);
    paintSensorGradient(chart, id, { lo: Math.min(...values), hi: Math.max(...values), y });

    setIf(chart.querySelector('.sensor-y-max'), 'textContent', fmtAxis(hi));
    setIf(chart.querySelector('.sensor-y-min'), 'textContent', fmtAxis(lo));
    const hours = span / 3600;
    setIf(chart.querySelector('.sensor-x-start'), 'textContent', fmtAxisTime(win.start, hours));
    setIf(chart.querySelector('.sensor-x-mid'), 'textContent', fmtAxisTime((win.start + win.end) / 2, hours));
    setIf(chart.querySelector('.sensor-x-end'), 'textContent', 'now');
    syncThresholdLines(chart, shown, lo, hi, item.dataset.units);
}

/** Color a tile's line (and its fill) by value where a gradient is set for the sensor, else its color. */
function paintSensorGradient(chart, id, data) {
    const svg = chart.querySelector('svg.sensor-spark');
    const line = svg.querySelector('path.line');
    const area = svg.querySelector('path.area');
    const g = data && sensorGradient(id);
    const url = g ? C.gradients.paint(svg, `value-${id}`.replace(/[^\w-]/g, '_'), g, data.lo, data.hi, data.y) : '';
    setIf(line.style, 'stroke', url);
    setIf(area.style, 'fill', url);
    setIf(area.style, 'fillOpacity', url ? '0.16' : '');
}

/** One dashed line per alert threshold in range, kept in place across redraws. */
function syncThresholdLines(chart, shown, lo, hi, units) {
    const plot = chart.querySelector('.sensor-plot');
    const lines = Array.from(plot.querySelectorAll('.sensor-threshold'));
    shown.forEach((t, i) => {
        let el = lines[i];
        if (!el) { el = h('div.sensor-threshold'); plot.insertBefore(el, plot.firstChild); }   // under the line
        setIf(el.style, 'top', `${((1 - (t.value - lo) / (hi - lo)) * 100).toFixed(2)}%`);
        if (el.classList.contains('is-firing') !== t.firing) el.classList.toggle('is-firing', t.firing);
        setIf(el, 'title', `${t.name}: ${t.op} ${fmtAxis(t.value)}${units ? ` ${units}` : ''}${t.firing ? ' (firing)' : ''}`);
    });
    lines.slice(shown.length).forEach(el => el.remove());
}

// ---- tile colors: a palette color by position, or the one picked for the sensor
function sensorColors() {
    const all = C.store.getJSON(SENSOR_COLORS_KEY, {});
    return all && typeof all === 'object' && !Array.isArray(all) ? all : {};
}

function sensorColor(id) {
    const picked = sensorColors()[id];
    if (typeof picked === 'string' && /^#[0-9a-f]{6}$/i.test(picked)) return picked;
    const palette = C.seriesColors();
    const i = Math.max(0, [...selectedSensorIds].indexOf(id));
    return palette[i % palette.length];
}

function sensorGradients() {
    const all = C.store.getJSON(SENSOR_GRADIENTS_KEY, {});
    return all && typeof all === 'object' && !Array.isArray(all) ? all : {};
}

/** A tile's gradient (its line colored by value), or null. */
function sensorGradient(id) {
    return C.gradients.normalize(sensorGradients()[id]);
}

function applySensorColor(item, id) {
    const swatch = item.querySelector('.sensor-swatch');
    const g = sensorGradient(id);
    const bg = g ? C.gradients.css(g) : '';
    if (swatch && swatch.dataset.gradient !== bg) {
        swatch.dataset.gradient = bg;
        swatch.style.background = bg;
    }
    const rgb = C.hexToRgb(sensorColor(id));
    const value = rgb ? `${rgb.r}, ${rgb.g}, ${rgb.b}` : '';
    if (item.style.getPropertyValue('--spark-rgb') !== value) {
        if (value) item.style.setProperty('--spark-rgb', value);
        else item.style.removeProperty('--spark-rgb');
    }
}

function recolorSensorTiles() {
    document.querySelectorAll('#sensor-data > .sensor-item').forEach((el) => {
        applySensorColor(el, el.dataset.sortId);
        drawSensorSpark(el, el.dataset.sortId);    // its gradient, if it has one
    });
}

/** {lo, hi} of the readings a tile's chart shows, or null. */
function sparkRange(id) {
    const vs = ((sensorSparks[id] || {}).v || []).filter(v => typeof v === 'number' && isFinite(v));
    return vs.length ? { lo: Math.min(...vs), hi: Math.max(...vs) } : null;
}

function openSensorColor(anchor, id) {
    const item = anchor.closest('.sensor-item');
    C.colorPicker.open(anchor, {
        value: sensorColor(id),
        label: 'Line color',
        onChange: (color) => {
            const all = sensorColors();
            if (color) all[id] = color;
            else delete all[id];
            if (Object.keys(all).length) C.store.setJSON(SENSOR_COLORS_KEY, all);
            else C.store.remove(SENSOR_COLORS_KEY);
            recolorSensorTiles();
        },
        gradient: {
            value: sensorGradient(id),
            units: item ? item.dataset.units : '',
            range: sparkRange(id),
            onChange: (g) => {
                const all = sensorGradients();
                if (g) all[id] = g;
                else delete all[id];
                if (Object.keys(all).length) C.store.setJSON(SENSOR_GRADIENTS_KEY, all);
                else C.store.remove(SENSOR_GRADIENTS_KEY);
                recolorSensorTiles();
            },
        },
    });
}

document.addEventListener('cockpit:theme', () => recolorSensorTiles());

/** Alert thresholds (above / below) per sensor, from the notification rules. Optional: no rules, no lines. */
async function updateSensorRules() {
    let res;
    try {
        res = await C.fetchJSON('/api/notify/rules', {}, 15000);
    } catch (error) {
        return false;    // keep the lines already drawn
    }
    const next = {};
    (res && res.rules || []).forEach(r => {
        const c = r.condition || {};
        if (r.enabled === false || r.error || (c.op !== 'above' && c.op !== 'below') || typeof c.value !== 'number') return;
        (r.series || []).forEach(id => {
            const state = ((r.status || {})[id] || {}).state;
            const firing = state === 'firing' || state === 'clearing';
            const list = next[id] || (next[id] = []);
            const same = list.find(t => t.op === c.op && t.value === c.value);
            if (same) same.firing = same.firing || firing;
            else list.push({ op: c.op, value: c.value, name: r.name || 'Alert', firing });
        });
    });
    Object.keys(sensorThresholds).forEach(k => delete sensorThresholds[k]);
    Object.assign(sensorThresholds, next);
    return true;
}

function onSensorsReordered(ids) {
    selectedSensorIds = new Set(Sortable.utils.reorderSubset([...selectedSensorIds], ids));
    saveSensorSettings();
    recolorSensorTiles();    // a tile's default color follows its place
}

/**
 * Reconcile the sensor grid with fresh views, keyed by sensor id: tiles are
 * created/updated/removed in place (never rebuilt wholesale), so a periodic
 * refresh can't interrupt a drag. Display order is the user's saved order
 * (selectedSensorIds). While a drag is in progress only values are updated —
 * the user's finger owns the order.
 */
function renderSensorTiles(container, views) {
    if (!sensorSorter) {
        sensorSorter = Sortable.attach(container, {
            itemSelector: '.sensor-item',
            handleSelector: '.drag-handle',
            getId: el => el.dataset.sortId,
            onReorder: onSensorsReordered,
        });
    }

    const existing = new Map();
    container.querySelectorAll(':scope > .sensor-item').forEach(el => existing.set(el.dataset.sortId, el));

    if (sensorSorter.isDragging()) {
        views.forEach(view => {
            const item = existing.get(view.id);
            if (item) updateSensorTile(item, view);
        });
        return;
    }

    if (views.length === 0) {
        C.clear(container).appendChild(h('div.sensor-data-empty', { text: 'No sensor data available' }));
        return;
    }

    // Drop placeholders ("Loading", "Error", ...) and tiles no longer selected
    const wanted = new Set(views.map(v => v.id));
    Array.from(container.children).forEach(el => {
        if (!el.classList.contains('sensor-item') || !wanted.has(el.dataset.sortId)) el.remove();
    });

    if (!sensorLayout) {
        // Each tile's size (corner grip): width in the card's 12 columns, height
        // in rows; half or full width on a phone. Order stays selectedSensors.
        sensorLayout = Layout.attach(container, {
            key: 'sensor-tiles',
            itemSelector: '.sensor-item',
            getId: el => el.dataset.sortId,
            reorder: false,
            defaultSize: () => ({ w: 2 }),
            minW: 2,
            minH: 120,
        });
    }
    let created = false;
    const ordered = Sortable.utils.sortByOrder(views, [...selectedSensorIds], v => v.id);
    ordered.forEach((view, i) => {
        let item = existing.get(view.id);
        if (!item) { item = createSensorTile(view.id); created = true; }
        updateSensorTile(item, view);
        // Only move a tile that's out of place: moving a node drops keyboard
        // focus from its drag handle, and this runs every refresh.
        const slot = container.children[i] || null;
        if (slot !== item) container.insertBefore(item, slot);
    });
    if (created) {
        sensorLayout.apply();       // the new tiles' grips and saved sizes
        recolorSensorTiles();       // default colors follow the tiles' places
    }
    const meta = document.getElementById('sensor-meta');
    if (meta) meta.textContent = `${views.length} selected`;
}

/** Update the sensor tiles with latest values */
async function updateSensorDisplay() {
    const container = document.getElementById('sensor-data');

    if (selectedSensorIds.size === 0) {
        C.clear(container).appendChild(h('div.sensor-data-empty',
            icon('radio'), h('span', { text: 'No sensors selected yet. Use “Choose sensors” to add some.' })));
        const meta = document.getElementById('sensor-meta');
        if (meta) meta.textContent = '';
        return;
    }

    // Skip if a request is already in progress (prevents overlapping requests on fast intervals)
    if (sensorUpdateInProgress) return;
    sensorUpdateInProgress = true;

    try {
        const now = Date.now() / 1000;
        const rangeStart = now - (sensorMinmaxHours * 60 * 60);
        const ids = [...selectedSensorIds];
        const [sensorData, minmaxData] = await Promise.all([
            C.postJSON('/api/timeseries/data/batch', { timeseries_ids: ids, limit: 1 }),
            C.postJSON('/api/timeseries/minmax/batch', { timeseries_ids: ids, start: rangeStart, end: now }).catch(() => null),
        ]);
        // A failed lookup keeps the last min/max on screen: dropping the line
        // from every tile shrinks the page and jumps it.
        if (minmaxData) ids.forEach(id => {
            if (minmaxData[id]) lastMinmax[id] = minmaxData[id]; else delete lastMinmax[id];
        });
        const rangeLabel = sensorMinmaxHours >= 24 && sensorMinmaxHours % 24 === 0
            ? `${sensorMinmaxHours / 24}d`
            : `${sensorMinmaxHours}h`;
        const views = sensorData.map(sensor => buildSensorView(sensor, lastMinmax[sensor.id], rangeLabel));
        renderSensorTiles(container, views);
    } catch (error) {
        console.error('Error updating sensor display:', error);
        // Only show an error if there's no valid data on screen (prevents flicker on one failed poll)
        if (!container.querySelector('.sensor-item')) {
            C.clear(container).appendChild(h('div.sensor-data-empty', icon('alert-triangle'), h('span', { text: 'Couldn’t load sensor data' })));
        }
    } finally {
        sensorUpdateInProgress = false;
    }
}

/** Sparkline history for the sensor tiles (cheap: ~40 points per sensor, once a minute). */
async function updateSensorSparks() {
    if (!selectedSensorIds.size) return;
    const now = Date.now() / 1000;
    const start = now - sensorMinmaxHours * 3600;
    const [sparks] = await Promise.all([
        C.postJSON('/api/timeseries/data/batch', {
            timeseries_ids: [...selectedSensorIds], start, end: now, max_datapoints: 40,
            // even in time: by count, a stretch recorded less often gets so few points it reads as a gap
            downsample_algorithm: 'lttb_time',
        }, 30000).catch((error) => { console.warn('Sensor charts unavailable:', error.message); return null; }),
        updateSensorRules(),
    ]);
    if (sparks) {
        sensorSparkWindow = { start, end: now };
        sparks.forEach(series => {
            const pts = (series.data || []).filter(p => typeof p.value === 'number');
            sensorSparks[series.id] = { t: pts.map(p => p.timestamp), v: pts.map(p => p.value) };
        });
    }
    document.querySelectorAll('#sensor-data > .sensor-item').forEach(item => drawSensorSpark(item, item.dataset.sortId));
}

/** Sensor selection checkboxes in the settings dialog */
function loadSensorSelectionList() {
    const container = document.getElementById('sensor-selection-list');
    if (availableTimeseries.length === 0) {
        C.clear(container).appendChild(h('div.loading-text', { text: 'No timeseries available' }));
        return;
    }
    const byCategory = new Map();
    availableTimeseries.forEach(ts => {
        const category = ts.category || 'Other';
        if (!byCategory.has(category)) byCategory.set(category, []);
        byCategory.get(category).push(ts);
    });
    C.clear(container);
    [...byCategory.keys()].sort().forEach(category => {
        container.appendChild(h('div.sensor-category-header', { text: category }));
        byCategory.get(category).forEach(ts => {
            const cb = h('input.sensor-checkbox', { type: 'checkbox', dataset: { sensorId: ts.id } });
            cb.checked = selectedSensorIds.has(ts.id);
            container.appendChild(h('label.sensor-checkbox-item', { dataset: { search: `${ts.name} ${category} ${ts.units || ''} ${(ts.tags || []).join(' ')}`.toLowerCase() } },
                cb,
                h('span.sensor-checkbox-label', { text: ts.name }),
                ts.units ? h('span.sensor-checkbox-units', { text: ts.units }) : null));
        });
    });
}

function filterSensorList(query) {
    const q = String(query || '').toLowerCase().trim();
    const list = document.getElementById('sensor-selection-list');
    let lastHeader = null;
    let headerHasVisible = false;
    Array.from(list.children).forEach(el => {
        if (el.classList.contains('sensor-category-header')) {
            if (lastHeader) lastHeader.hidden = !headerHasVisible;
            lastHeader = el;
            headerHasVisible = false;
        } else if (el.classList.contains('sensor-checkbox-item')) {
            const show = !q || el.dataset.search.includes(q);
            el.hidden = !show;
            if (show) headerHasVisible = true;
        }
    });
    if (lastHeader) lastHeader.hidden = !headerHasVisible;
}

// ============================================================ settings
function openSettingsModal(tab) {
    document.getElementById('weather-address').value = weatherLocation || '';
    const symbolsText = stockSettings.symbols.map(symbol => {
        const name = stockSettings.names[symbol] || symbol;
        return name === symbol ? symbol : `${symbol}:${name}`;
    }).join('\n');
    document.getElementById('stock-symbols').value = symbolsText;
    document.getElementById('stock-max-points').value = stockSettings.maxDataPoints;
    loadSensorSelectionList();
    const search = document.getElementById('sensor-search');
    if (search) search.value = '';
    document.getElementById('sensor-update-interval').value = sensorUpdateInterval;
    document.getElementById('sensor-minmax-hours').value = sensorMinmaxHours;
    const prefs = clockPrefs();
    setSwitch(document.getElementById('clock-24h-toggle'), prefs.h24);
    setSwitch(document.getElementById('clock-seconds-toggle'), prefs.seconds);
    C.openSettings(typeof tab === 'string' ? tab : 'sensors');
}

function saveSettings() {
    // Weather
    const address = document.getElementById('weather-address').value.trim();
    const weatherChanged = address && address !== weatherLocation;
    if (address) {
        weatherLocation = address;
        C.store.set('weatherLocation', address);
    }
    C.store.set('cockpit.clock24h', document.getElementById('clock-24h-toggle').getAttribute('aria-checked') === 'true');
    C.store.set('cockpit.clockSeconds', document.getElementById('clock-seconds-toggle').getAttribute('aria-checked') === 'true');

    // Stocks
    const symbolsText = document.getElementById('stock-symbols').value.trim();
    if (symbolsText) {
        const symbols = [];
        const names = {};
        symbolsText.split('\n').map(l => l.trim()).filter(Boolean).forEach(line => {
            const idx = line.indexOf(':');
            const symbol = (idx === -1 ? line : line.slice(0, idx)).trim().toUpperCase();
            const name = idx === -1 ? symbol : (line.slice(idx + 1).trim() || symbol);
            if (symbol && !symbols.includes(symbol)) {
                symbols.push(symbol);
                names[symbol] = name;
            }
        });
        if (symbols.length > 0) {
            const maxPoints = parseInt(document.getElementById('stock-max-points').value, 10);
            stockSettings = {
                symbols,
                names,
                dateRange: stockSettings.dateRange,
                maxDataPoints: maxPoints >= 100 ? maxPoints : DEFAULT_MAX_DATA_POINTS,
            };
            saveStockSettings(symbols, names, stockSettings.dateRange, stockSettings.maxDataPoints);
        }
    }

    // Sensors. Keep the user's drag order: still-selected sensors stay put, newly
    // checked ones are appended (checkbox order is category order, not theirs).
    const checkedIds = Array.from(document.querySelectorAll('.sensor-checkbox'))
        .filter(checkbox => checkbox.checked)
        .map(checkbox => checkbox.dataset.sensorId);
    selectedSensorIds = new Set(Sortable.utils.mergeSelectionOrder([...selectedSensorIds], checkedIds));
    const newInterval = parseInt(document.getElementById('sensor-update-interval').value, 10);
    if (newInterval >= 1 && newInterval <= 3600) sensorUpdateInterval = newInterval;
    const newHours = parseInt(document.getElementById('sensor-minmax-hours').value, 10);
    if (newHours >= 1 && newHours <= 168) sensorMinmaxHours = newHours;
    saveSensorSettings();

    closeSettingsModal();

    updateClock();
    if (weatherChanged) updateWeather();
    updateStockChart();
    updateSensorDisplay();
    updateSensorSparks();
    startSensorUpdates();
}

async function resetSettings() {
    const ok = await C.confirm({
        title: 'Reset monitor settings?',
        body: 'Stock symbols, the weather location, clock options and the sensor selection go back to their defaults.',
        confirmLabel: 'Reset',
    });
    if (!ok) return;
    stockSettings = {
        symbols: [...DEFAULT_STOCK_SYMBOLS],
        names: { ...DEFAULT_STOCK_NAMES },
        dateRange: '1m',
        maxDataPoints: DEFAULT_MAX_DATA_POINTS,
    };
    saveStockSettings(stockSettings.symbols, stockSettings.names, stockSettings.dateRange, stockSettings.maxDataPoints);
    weatherLocation = null;
    C.store.remove('weatherLocation');
    C.store.remove('cockpit.clock24h');
    C.store.remove('cockpit.clockSeconds');
    selectedSensorIds.clear();
    sensorUpdateInterval = DEFAULT_SENSOR_UPDATE_INTERVAL;
    sensorMinmaxHours = DEFAULT_SENSOR_MINMAX_HOURS;
    saveSensorSettings();
    closeSettingsModal();
    initRangeControlSync();
    await initializeWeatherLocation();
    updateWeather();
    updateStockChart();
    updateSensorDisplay();
    startSensorUpdates();
}

function initRangeControlSync() {
    document.querySelectorAll('#stock-range button').forEach(b =>
        b.setAttribute('aria-pressed', b.dataset.range === stockSettings.dateRange ? 'true' : 'false'));
}

// Debounced resize: re-lay the chart out (re-pick tick density) without refetching
let resizeTimeout = null;
window.addEventListener('resize', () => {
    clearTimeout(resizeTimeout);
    resizeTimeout = setTimeout(drawStockChart, 250);
});

document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') {
        updateStatus();
        updateSensorDisplay();
    }
});

C.registerCommands(() => {
    const cmds = [
        { group: 'Monitor', icon: 'radio', title: 'Choose sensors', run: () => openSettingsModal('sensors') },
        { group: 'Monitor', icon: 'refresh', title: 'Refresh weather', run: () => updateWeather(true) },
        { group: 'Monitor', icon: 'globe', title: 'Change weather location', run: () => openSettingsModal('weather') },
        { group: 'Monitor', icon: 'trend-up', title: 'Edit stock symbols', run: () => openSettingsModal('stocks') },
    ];
    Object.keys(DATE_RANGE_OPTIONS).forEach(k => cmds.push({
        group: 'Markets', icon: 'calendar', title: `Markets: ${DATE_RANGE_OPTIONS[k].label}`,
        run: () => { onDateRangeChange(k); initRangeControlSync(); },
    }));
    return cmds;
});

// Start once the first cross-device sync pull has landed (capped at 2.5s; see Cockpit.sync)
C.ready.then(initMonitor);
