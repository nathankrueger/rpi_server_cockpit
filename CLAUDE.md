# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Development Commands

```bash
# Activate virtual environment
source .venv/bin/activate

# Run in debug mode (uses threading instead of eventlet)
DEBUG_MODE=1 python rpi_dashboard.py

# Run in production mode locally
python rpi_dashboard.py

# Production deployment (via systemd service)
sudo systemctl restart pi-dashboard.service

# Install dependencies
pip install -r requirements.txt
```

## Verifying the UI headless (Chromium screenshots)

Useful for checking layout/CSS without a real browser. Chromium is at
`/usr/bin/chromium` (also `chromium-browser`).

```bash
# Screenshot a page to a PNG
chromium --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage \
  --hide-scrollbars --window-size=1240,1000 \
  --screenshot=/tmp/out.png "file:///tmp/page.html"

# Dump computed layout/styles as text (read it back with grep)
chromium --headless=new --no-sandbox --disable-gpu --disable-dev-shm-usage \
  --window-size=1240,1000 --dump-dom "file:///tmp/page.html"
```

Hard-won gotchas:
- **Don't screenshot the live app directly.** The socket.io connection (and the
  matrix rain, when chosen) never let the page go idle, so the headless
  screenshot **hangs** (times out). Instead render the **real template through
  Jinja** with `fetch()` stubbed to canned JSON and `window.io` replaced by a
  fake socket — exactly what `tests/test_layout.py` (dashboard) and
  `tests/test_sortable.py` (charts/monitor) do; copy their `_render*` helpers.
  For realistic screenshots, capture the canned JSON from GETs against a
  preview instance rather than inventing it.
- **No external resources.** A remote `<img>`/font URL blocks page load → the
  screenshot hangs. Use `data:` URIs for placeholder images.
- **Themes are attributes, not JS-injected vars.** All colors are tokens in
  `static/app.css`, selected by `<html data-theme="graphite|light|matrix">`,
  `data-bg="none|aurora|matrix"` and `data-density="comfortable|compact"`
  (the inline boot script in `templates/base.html` sets them before paint). A
  static harness only needs `<link rel=stylesheet href=static/app.css>` plus
  those attributes.
- **Headless Chromium won't go below a 500px-wide window.** `--window-size=390,…`
  silently lays out at 500px and crops, which looks like horizontal overflow.
  For phone widths, load the page inside a `<iframe style="width:390px">`.
  Also budget ~90px of window height for browser chrome when sizing shots.
- **Flags:** `--no-sandbox --disable-gpu --disable-dev-shm-usage` are required
  here. **Avoid** `--single-process`/`--no-zygote` (they crash). A stray
  `Error: unrecognized flag --no-decommit-pooled-pages` is harmless noise.
- **Measure computed layout** by adding a `<script>` that writes
  `getBoundingClientRect()` / `getComputedStyle()` values into a `<pre>`, then
  read them via `--dump-dom` — far more reliable than eyeballing a screenshot
  for "why is this element the wrong size".

## Architecture Overview

This is a Flask + SocketIO dashboard for monitoring and controlling a Raspberry Pi media server.

### Entry Point
- `rpi_dashboard.py` - Main application entry point (~65 lines). Initializes Flask, SocketIO, registers blueprints, and starts background threads.

### Package Structure

```
├── docs/                # Setup notes + sensor_quickstart.html: self-contained end-user cheat sheet
│                        #   (architecture diagrams, addresses, how to chart) meant to be emailed/opened
│                        #   offline — no external resources; keep its addresses/button names in sync
├── services/            # systemd .service files (installed via scripts/service_mod.sh)
├── scripts/root/        # Root-owned helpers, installed to /usr/local/sbin (the ONLY things sudo may run
│                        #   beyond systemctl/reboot): cockpit-minidlna
├── templates/           # Jinja pages; all extend base.html
│   ├── base.html        # App shell: theme boot script, header nav, mobile tab bar, Settings
│   │                    #   dialog (page tabs + global Appearance tab), confirm dialog, script order
│   ├── _icons.html      # Inline SVG icon sprite (<use href="#i-NAME">)
│   ├── index.html       # Dashboard: services / devices / automations / system sections
│   ├── monitor.html     # Clock, weather, markets, services glance, Claude usage, sensors
│   └── charts.html      # Time-series charts (route lives in timeseries/routes.py)
├── static/
│   ├── app.css          # Design system: tokens/themes, shell, components, widget grid, drag styles
│   ├── app.js           # Shell runtime (window.Cockpit): theme, matrix rain, modals, confirm,
│   │                    #   toasts, connection pill, settings tabs, customize mode, command palette
│   ├── layout.js        # Persisted reorder + corner-resize for widget grids (on top of sortable.js)
│   ├── sortable.js      # Pointer-events drag-to-reorder driver (shared)
│   ├── dashboard.js/.css, monitor.js/.css, charts.js/.css  # page scripts/styles
│   ├── service-links.js, viewport-heal.js                  # see sections below
│   ├── manifest.webmanifest, icons/                        # PWA / home-screen install
│   └── vendor/          # socket.io, plotly, fonts/ (Inter, OFL — subset to Latin, 72 KB)
├── routes/              # Flask blueprints for HTTP endpoints
│   ├── pages.py         # HTML page routes (/, /monitor)
│   ├── services_api.py  # Service control endpoints
│   ├── system_api.py    # System stats endpoints
│   ├── automations_api.py # Automation execution endpoints
│   ├── external_api.py  # Stock/weather API proxies
│   ├── remote_machines_api.py # Remote machine power control endpoints
│   ├── devices_api.py   # Device (media player, etc.) status/command/art endpoints
│   ├── claude_api.py    # Claude Code usage-limit endpoint (opt-in monitor tile)
│   ├── ui_state_api.py  # Cross-device UI state (layouts, charts, sensor picks) — see utils/ui_state.py
│   └── server_api.py    # Server controls: info, check updates, restart / update+restart webserver, reboot
├── background/          # Daemon threads for monitoring
│   ├── network_monitor.py
│   ├── system_broadcaster.py
│   ├── service_broadcaster.py
│   ├── internet_monitor.py
│   └── device_broadcaster.py # Polls devices, broadcasts `device_status`
├── timeseries/          # Time-series data collection system
│   ├── config.py        # TimeseriesBase class (auto-discovery via __init_subclass__)
│   ├── command_timeseries.py # Config-driven timeseries that execute shell commands
│   ├── db.py            # SQLite storage with two-stage downsampling
│   ├── routes.py        # Timeseries API endpoints
│   └── collector.py     # Background data collection
├── utils/               # Utility functions
│   ├── subprocess_helper.py # Central subprocess.run() wrapper (tpool-safe)
│   ├── service_utils.py # systemd service status & control
│   ├── system_utils.py  # CPU, RAM, disk stats
│   ├── data_utils.py    # LTTB downsampling algorithm
│   ├── remote_machine_utils.py # Remote machine status & power control
│   ├── claude_usage_utils.py # Claude Code usage limits (OAuth token → utilization)
│   ├── ui_state.py      # JSON store behind /api/ui_state (ui_state.json, gitignored, atomic writes)
│   └── server_control.py # git info/fetch/pull --ff-only, delayed restart / reboot
├── app_state.py         # Shared state: caches, locks, constants
├── config_loader.py     # JSON config merging (base + local overrides)
└── socketio_handlers.py # WebSocket event handlers
```

### Important RULES:
* You WILL ALWAYS keep CLAUDE.md up to date as you make changes.
* You *WILL NOT* commit secrets to git (e.g. .env).
* You will ask the user when something important is worth committing to your long term memory in the form of CLAUDE.md or similar.

### Key Patterns

**Async Modes**: Uses `eventlet` in production, `threading` in debug mode (controlled by `DEBUG_MODE` env var).

**SocketIO Sharing**: The `app_state.py` module provides `set_socketio()`/`get_socketio()` to share the SocketIO instance across modules without circular imports.

**Config Merging**: Configuration files in `config/` use a base + local override pattern. Base configs (`*.json`) are version-controlled; local overrides (`*.local.json`) are gitignored and merged at runtime. **Remote machines are per-install**: `config/remote_machine_config.json` is tracked but ships **empty** (`{"remote_machines": []}`); every machine lives in the gitignored `remote_machine_config.local.json`. Never add one to the base file — another install (e.g. a friend's Pi) pulled machines committed there, and since its LAN used the same `192.168.1.0/24` subnet, their tiles were polling, and could power-toggle/SSH-shutdown, unrelated devices at those IPs. Exceptions: `config/device_config.json` and `config/claude_usage_config.json` are themselves gitignored (LAN device addresses; a per-machine opt-in), with `config/device_config.json.example` / `config/claude_usage_config.json.example` as the git-tracked schema references. **Nothing ships a committed base file for those two, so their defaults live in code, not in a config file** — the app must behave correctly with the file absent entirely. Most loaders merge a *list* of items keyed by `name`/`id` via `merge_configs()`; `load_claude_usage_config()` is the exception — it merges a single settings **object**, so a local file only has to name the keys it changes.

**Claude Usage Meter**: An opt-in CLAUDE USAGE tile on the monitor page showing how much of each Claude Code rate-limit window is left (session/5-hour, weekly, plus any model-scoped weekly pool) with the reset time for each. **Hidden entirely unless `config/claude_usage_config.json` (gitignored, optional, see `claude_usage_config.json.example`) sets `claude_usage.enabled: true`** — with no file at all `load_claude_usage_config()` yields `{'enabled': False}`, `/api/claude/usage` returns `{"enabled": false}`, and `updateClaudeUsage()` in `static/monitor.js` leaves `#claude-usage-card` at `display: none` and never starts its poll interval. Every other setting falls back to a `_DEFAULT_*` constant in `utils/claude_usage_utils.py`, so a real config only carries the keys it actually changes (usually just `enabled`). Data comes from `GET https://api.anthropic.com/api/oauth/usage` (`utils/claude_usage_utils.py`), authenticated with the OAuth **access token Claude Code stores** in `~/.claude/.credentials.json` (`claudeAiOauth.accessToken`) — sent as `Authorization: Bearer` plus the `anthropic-beta: oauth-2025-04-20` opt-in the API requires for OAuth tokens. This is *not* the Messages API and needs no `ANTHROPIC_API_KEY`. The token stays server-side; only percentages and reset timestamps reach the browser. **The token is deliberately never refreshed** — refreshing rotates the refresh token and would invalidate Claude Code's own copy — so an expired token surfaces as the `expired`/`unauthorized` error code (tile reads "Auth expired — run Claude Code to refresh") until Claude Code next runs on this machine and rewrites the file; `expiresAt` is checked locally first to skip a request that would only 401. Results are cached server-side for `cache_seconds` (default 60) so N open tabs still produce at most one upstream call per minute; the browser polls at the same cadence. A refresh button in the card head (`#claude-usage-refresh`) calls `refreshClaudeUsage()`, which requests `?force=1` to skip that cache; it spins while in flight with a 500ms floor so a fast response still reads as an action, and re-entrant clicks are ignored.

**The usage endpoint is itself rate limited** — it answers `429` with a `Retry-After` of several minutes (observed: 220s), and mashing the refresh button trips it. `force` is therefore *not* an unconditional bypass: it may reach upstream at most once per `force_min_interval` (default 15s), and an active 429 backoff outranks `force` entirely, since calling again before `Retry-After` elapses only extends the lockout. On 429 the dashboard parses `Retry-After` (clamped to 1..3600s, falling back to 120s when absent or unparseable) into `_retry_after_until` and serves everything from cache until it passes. Distinguish the codes: a 429 is `rate_limited` (self-healing, carries `retry_after`), **not** the generic `unreachable` — collapsing them together makes a transient throttle look like a dead API. Any failed lookup falls back to the **last successful reading** via `_with_last_good()`, returned with `available: True` plus `stale: True` and the error code, so the tile keeps showing real percentages (a few minutes old, and almost certainly unmoved) with a footnote naming the reason and the reading's timestamp, rather than blanking. The frontend mirrors the backoff: `claudeUsageBlockedUntil` disables the button (`.disabled`) and short-circuits `refreshClaudeUsage()` for the duration. The response is normalized into a generic `limits` list (`label`, `percent_used`, `percent_remaining`, `resets_at`, `severity`), rendered row-by-row, so a new limit window Anthropic adds shows up without code changes — labels come from the API (model display names), so rows are built with `textContent`, not an HTML template. `severity` from the API drives the amber/red bar colors, which is why a nearly-exhausted window reads as a warning even on a green theme. `updateClaudeUsage()` is bootstrapped early in `initMonitor()` and deliberately **not** awaited inline, so a slow lookup can't delay the rest of init and a later init failure can't skip the tile.

**Devices (media players, cameras, ...)**: A tile category distinct from services/automations/stats — external networked appliances the dashboard remote-controls/views, each with a bespoke interactive tile rather than the uniform on/off card. It's a thin pluggable framework: every device in `config/device_config.json` declares a `type` that maps to (a) a backend dispatcher in `utils/device_types.py` (`DEVICE_TYPES` → `get_status` + `commands`) and (b) a frontend renderer/updater registered in `static/dashboard.js` (`DEVICE_RENDERERS` / `DEVICE_UPDATERS`). Adding a new kind of device = one new `type` entry + a renderer, no other wiring. The first type is `bluos` (BluOS/Bluesound players, `utils/bluos_utils.py` — stdlib `urllib` + `xml.etree`, REST on port 11000). Endpoints live in `routes/devices_api.py`: `GET /api/devices`, `GET /api/devices/status`, `POST /api/device/<id>/command` (`play|pause|toggle|next|prev|volume|seek`), `GET /api/device/<id>/art` (artwork proxy that streams bytes from the device, keeping its address off the client). `background/device_broadcaster.py` polls devices and pushes the `device_status` event. The Devices **section** (header + collapse, like every dashboard section) holds a widget grid (`#devices-grid`): **Remote Machines** render first, then device tiles, in config order. Grouping follows the dashboard-wide rule (see *Frontend architecture*): a group with 2+ remote machines is one card with a row per machine; a device (or a single-item group) is its own widget, with the group name as a small eyebrow label. The whole section is hidden (`.empty-hidden`) when no devices AND no remote machines are registered. The BluOS tile is a `.media-card` widget: blurred album-art backdrop, art + controls side by side once the card is ≥340px wide (a container query), stacked below that. Transport icons are SVG symbols from the sprite (`#i-play`/`#i-pause`/`#i-skip-*`), not text glyphs, so iOS can't swap in color emoji. Play/pause is optimistic (icon flips instantly, sends explicit `play`/`pause`, holds the optimistic state ~4s so a stale poll can't revert it). **BluOS reports `<state>stream</state>`, not `play`, for streaming sources** (TidalConnect, internet radio), so `get_status()` computes `playing = state in ('play', 'stream')` — checking only for `'play'` makes a streaming track show a yellow LED and a ▶ icon while audio is actually playing. Overflowing title/artist text scrolls via `setScrollingText()` (a gentle ping-pong marquee that only activates when the text is wider than its container). The device `image` field the client sees is the proxied `/api/device/<id>/art?k=<hash>` path (never the device's LAN URL; raw URLs stay server-side in `app_state.device_art_urls`), and the art proxy only relays `image/*` responses (size-capped, `nosniff`).

**Rate-limited volume ("lowpass")**: The media-player volume slider is slew-rate limited so an errant fling can't blast a powerful stereo. Behavior is "release stops the climb": the thumb crawls under the finger at a capped step rate (`volume_max_step` per `volume_tick_ms`) and freezes on release (keyboard arrows step by the same capped amount); incoming `device_status` only reflects into the slider when the user isn't dragging. There is also a hard cap `volume_max` (default 60) enforced both as the slider's `max` and as a server-side clamp in `utils/device_types.py` so no client (UI, stale tab, raw curl) can exceed it.

**Never call `psutil.sensors_temperatures()`** (guarded by `tests/test_no_hwmon_sweep.py`). It reads *every* hwmon sensor, which on a Pi 5 includes the RP1 chip's ADC (`rp1_adc`). On kernel 6.12.47 that driver leaks its spinlock: the first symptom is `BUG: scheduling while atomic: gunicorn` in the kernel log, and minutes later the next reader spins forever in `rp1_adc_read` (RCU stall). The box then either hangs outright or, because RCU grace periods never complete and freed dentries can't actually be released, piles up ~6 GB of "reclaimable" slab and OOMs after days. This was the cause of manserv's recurring multi-day crashes; the dashboard's CPU-temperature timeseries was the only reader. Read the specific sensor instead: CPU temp is `/sys/class/thermal/thermal_zone0/temp` (`cpu-thermal`, the same value psutil returned).

**Timeseries Auto-Discovery**: New timeseries are automatically registered when a class inherits from `TimeseriesBase` - no manual registration needed.

**Command Timeseries**: Config-driven timeseries that execute shell commands to collect numeric data. Defined in `config/command_timeseries_config.json` (base + local override pattern). Each entry specifies `id`, `command` (argv list), `units`, and optional `name`, `category`, `timeout`, `tags`, `description`. The `CommandTimeseries` class in `timeseries/command_timeseries.py` uses `_exclude_from_discovery = True` and is instantiated manually from config, then appended to the `TIMESERIES` registry. Command paths are resolved relative to the workspace root.

**Settings per Page**: One Settings dialog per page (header ⚙ / phone tab bar), defined in `templates/base.html`. Each page contributes its own tab(s) via the `settings_tabs`/`settings_panels` blocks and a Save button marked `data-page-settings-only`; page settings apply on Save and are stored in localStorage (dashboard update rates are server-wide, POSTed to `/api/server_config`). Every page also gets the global **Appearance** tab (theme, accent, background, density, layout) whose changes apply instantly. A page overrides `openSettingsModal()` (a function declaration, so it replaces app.js's default) to fill its fields, then calls `Cockpit.openSettings('<tab>')`.

**Mobile Compatibility**: This website should be usable on both touch-based mobile browsers and Desktop machines.

**Service Management**: All monitored services are systemd units. The `services/` directory contains `.service` files for project-managed services (pi-dashboard, qbittorrent), installed via `scripts/service_mod.sh`. **Those unit files are templates**: they use `@USER@` and `@REPO_DIR@` instead of a hardcoded user/path, and `install_service()` renders them with `sed` (user = `${SUDO_USER:-$(id -un)}`, repo = the script's parent dir) into `/etc/systemd/system/`, then `restart`s so re-installing over a running service applies the new unit. Never hardcode `nkrueger` back in — the dashboard also runs on other people's Pis under other users/paths, and a hardcoded unit forced them to hand-edit a copy that then silently drifted. External services (tailscaled, smbd, etc.) are pre-existing system units referenced by `service_name` in the config. Services with `link_url` in their config show both DETAILS and LINK buttons in the UI. **LINK URLs are resolved per viewer** by `ServiceLinks.resolve()` (`static/service-links.js`, loaded before `dashboard.js` on every page): `{hostname}` is the server's hostname and the base config uses `{hostname}.local`, which resolves only via mDNS on the server's own LAN — dead for anyone viewing over Tailscale from another network. So when the page itself was loaded via Tailscale (a `*.ts.net` name, a `100.64.0.0/10` or `fd7a:115c:a1e0::/48` address, or a bare MagicDNS short name like `manserv`), `{hostname}` *and* a following `.local` are replaced by the page's own `location.hostname`, which demonstrably reaches this machine (linked services run on the same box); on the LAN the configured `.local` address is kept. Tests: `tests/js/service_links.test.js`, driven by `tests/test_service_links.py`.

**Primary Network Interface**: The interface whose speed and IP the dashboard reports is **detected, not hardcoded** — `get_primary_interface()` in `utils/network_utils.py` parses `/proc/net/route` and picks the interface owning the default route with the **lowest metric**. The Pi has both onboard wifi (`wlan0`) and a USB WiFi 6 dongle (`wlan1`); both hold a default route and both have an IP, so a hardcoded `wlan0` reported the wrong NIC's throughput and address once the dongle (metric 50 vs 700) took over the traffic. `network_speed_monitor()` re-detects every `NETWORK_INTERFACE_RECHECK_INTERVAL` (5s) and writes the name into `network_stats_cache['network_interface']`, which is the single source of truth — `get_system_stats()` reads it for the IP lookup so the address always matches the reported speeds. Both counter samples in a loop iteration use the same interface, so a mid-loop switch can't yield a bogus delta. `app_state.NETWORK_INTERFACE_FALLBACK` ('wlan0') is used only when there is no default route (offline / link down), and seeds the cache at import time — **detection can't live in `app_state`**, since importing `utils.network_utils` there pulls in `utils/__init__` → `utils/server_config.py` → back into the partially-initialized `app_state`. Parsing procfs directly (rather than shelling out to `ip route`) keeps this subprocess-free and cheap enough to poll.

**Subprocess Execution (tpool)**: All subprocess calls MUST go through `utils.subprocess_helper.run()` instead of `subprocess.run()` directly. Under eventlet, `subprocess.run()` blocks the green thread event loop because Python 3.10+ subprocess uses `selectors.EpollSelector` internally, which eventlet doesn't fully monkey-patch. The helper wraps calls in `eventlet.tpool.execute()` so they run in real OS threads and the event loop stays responsive. In debug mode (no eventlet), it falls back to plain `subprocess.run()`. This is critical — without it, any slow subprocess call (e.g. `systemctl stop tailscaled` taking several seconds) will freeze the entire webserver, blocking all HTTP requests and WebSocket broadcasts.

**Remote Machine Management**: Remote machines (e.g., PCs controlled via smart plugs + SSH) are configured in the gitignored `config/remote_machine_config.local.json` (the tracked base file is intentionally empty — see Config Merging). They appear under the **Devices** section, as rows of a "Remote Machines" group card (`renderRemoteMachines()` appends into `#devices-grid` before the device tiles; DOM ids are prefixed `rm-<id>-…` so a machine can't collide with a service of the same id) with online/offline status (TCP port 22 check) and power toggle (Kasa smart plug + SSH shutdown). Status is broadcast via the same `service_status` WebSocket event with `rm_` prefixed IDs. Each `rm_*` entry also carries a `watts` field — the machine's live smart-plug draw, rendered as `Online · 25.6 W` / `Offline · 0.0 W` (shown in both states, and plotted as the tile sparkline; omitted entirely when the machine has no plug configured or no reading has landed yet). Wattage comes from a Kasa CLI call (`read_plug_wattage()`, a subprocess taking ~1s per plug), so `_remote_machine_poller()` reads it on its own slower cadence (`_WATTAGE_POLL_INTERVAL`, 15s) instead of every 3s alongside the cheap TCP online check — meaning the wattage figure can lag the online state by up to ~15s. Services and machines share the same building blocks in `dashboard.js` (`entityControls()` → `buildEntityTile()` / `buildEntityRow()`, keyed by kind `svc` / `rm`); stopping either asks for confirmation first (see *Frontend architecture*). Each machine has a `shell_type` config (`linux`, `wsl`, or `cmd`; default `linux`) that controls how SSH commands are sent — WSL requires piping commands via stdin because `wsl.exe` doesn't accept the `-c` flag SSH uses.

**Chart Query Performance**: `query_range()` in `timeseries/db.py` downsamples in two stages, because materializing a whole range in Python made `max_datapoints` cap the *response* but not the *work* — a 30-day window cost the same whether you asked for 100 points or 10,000. Stage 1 buckets inside SQLite (`GROUP BY cast((timestamp-start)/width AS INT)`), emitting each bucket's **min and max** so spikes survive — a per-bucket average silently clips them (measured: a 458.9 W peak on `r16_wattage` read as 378.9 W). Extreme *values* are exact; each is paired with the bucket's first/last timestamp, so x-position can be off by at most one bucket width (~0.1 px at `_BUCKET_OVERSAMPLE = 4`). Stage 2 is the existing LTTB pass, now over a few thousand candidates. `algorithm='average'` uses per-bucket means instead, matching its requested semantics.

Bucketing is gated by `_bucketing_pays()`: aggregation costs several times more per row than a plain index scan, so it only wins when it discards most of the range. Counting the range would cost as much as the query being avoided, so cadence is estimated from a 100-row sample and extrapolated (a short sample means the range is genuinely small, so the count is exact). **Without this gate the default `max_datapoints=10000` got slower**, since 40,000 buckets exceeded the ~30,000 rows a series holds over 30 days — every bucket held ≤1 row, paying `GROUP BY` cost for zero reduction.

The index is `idx_ts_covering (timeseries_id, timestamp, value)`. Including `value` makes it *covering*, so range queries never touch the table; previously each of ~1.3M index hits needed a separate row lookup (3.74s → 1.60s on a 30-day range). It replaced `idx_timeseries_timestamp`, which duplicated the implicit index behind `UNIQUE(timeseries_id, timestamp)` and only cost disk and write throughput. `_init_db()` creates the covering index and drops the old one, so both are applied on startup. Note `_init_db()` runs from `TimeseriesDB.__init__`, and `timeseries/__init__.py` imports `.routes` which instantiates it at module level — so *importing the package with the repo as cwd mutates the live `timeseries.db`*.

Net effect (43 series): 30-day at `max_datapoints=2000` went 6.78s → 2.75s, 7-day at 10,000 went 2.15s → 1.66s. The charts-page default `maxDatapoints` was lowered 10000 → 2000 in `static/charts.js` (~2x the pixel width of a typical chart; 10,000 also made the browser render 262k points). **A saved localStorage value overrides the default**, so existing browsers keep whatever is in Settings.

**Chart Configuration**: The charts page (`/charts`) uses user-defined chart configs instead of auto-grouping by units. Each chart has a name, a list of series IDs, and a `nameManuallySet` flag. Configs are stored in localStorage as `chartConfigs` (array of `{id, name, seriesIds, nameManuallySet, collapsed?}`; **array order is display order**). A "Manage charts" dialog (also "New chart" in the page head and the command palette) lets users create/rename/delete charts and search+add series to each. The same series can appear in multiple charts. Default chart names are auto-generated from shared units or category of contained series. Each chart is a `.chart-wrapper` holding a corner `.drag-handle`, a `.chart-header` (collapse toggle carrying the name; the name is *not* a Plotly title, so a collapsed chart still shows it) and a `.chart-plot` that Plotly draws into. Collapsed charts get no Plotly work at all (`plotChart()` marks them `data-stale`) and are drawn from `lastDataBySeriesId` when expanded. Charts with no data in the range aren't rendered, so a drag reorders only the visible subset — `Sortable.utils.reorderSubset()` deals them back into their slots and hidden charts keep theirs. A render that lands mid-drag (auto-refresh) is deferred to the drop and then uses the *current* `chartConfigs`; rendering the array captured mid-drag silently undid the reorder (caught by the tests). Charts are widgets in a 12-column grid: `layout.js` (attached with `reorder: false`, since order is `chartConfigs`) adds the corner resize grip and persists width/height; the plot fills a resized card and `Plotly.Plots.resize` runs on every resize step. The header carries a CSV download (long format, from `lastDataBySeriesId`) and a fullscreen button; double-click on the plot is left to Plotly's reset-zoom (it used to also toggle fullscreen, both at once). Colors follow a series' slot in its chart config, from the validated `--series-1..8` palette. An `updateCharts()` call that arrives while one is in flight is queued and runs right after (it used to be silently dropped, so e.g. toggling Smooth mid-refresh did nothing).

**Drag-to-reorder (charts, sensor tiles) + chart collapse**: `static/sortable.js` is a shared, dependency-free reorder driver. It uses Pointer Events from a dedicated `.drag-handle` button. The handle is deliberately subtle: a faint (opacity 0.28) 8×12px dot grip drawn with a `radial-gradient`, absolutely positioned in the tile's top-right corner and never on the title/data row. Its button is 26px so it's still easy to hit on a phone. A `⠿` glyph rendered big and uneven, which is why it's a gradient. Only the handle has `touch-action: none`, so pages still scroll and Plotly's touch gestures still work. HTML5 drag-and-drop isn't used because it's unreliable on iOS. A drag has three phases:
- **Lift:** a clone (`.sort-ghost`) is pinned to `<body>` as `position: fixed` and follows the pointer, raised by `scale: 1.03` and a glow, on an opaque background (tiles are see-through). The real tile stays in the list as `.sort-placeholder`: a dashed slot with its content hidden.
- **Slide:** whenever the slot moves, every tile animates (FLIP, Web Animations API) from its old visual spot to its new one.
- **Snap:** on release the ghost glides onto the slot, is removed, and the real tile reappears. A cancelled drag (`pointercancel` or Escape) slides everything back and snaps home.

`isDragging()` stays true until the snap finishes. Auto-scroll kicks in near the screen edges, ArrowUp/Down on a focused handle moves a tile by one (with the same slide), and `prefers-reduced-motion` turns the animations off.

Hard-won details:
- The ghost's position lives in the individual CSS `translate` property and its lift in `scale`, never in `transform`. An animation on the position property overrides the inline value while it runs, so the ghost would freeze during the lift. And CSS composes translate → scale → transform, so a position written in `transform` gets *scaled*: off by 3% of its distance from the viewport top, ~46px for a lower chart.
- The clone's HTML ids are dropped, but its **SVG ids are renamed** (`uniquifySvgIds`) and its `url(#…)` references rewritten. Otherwise Plotly's `clip-path: url(#clip…)` resolves to the original's `<clipPath>`, which is inside the `visibility: hidden` placeholder, and an invisible clip shape clips everything away (the ghost lost its plot line).
- Hit-testing uses **layout** rects captured right after each DOM move (document coordinates, before animations start), not `elementFromPoint`, because sliding tiles are visually displaced and testing against moving targets makes the slot jitter.
- Every animation has a timer fallback (`whenDone`), so a throttled tab can't strand a half-finished drag. Insert-before/after compares the pointer with the target's midpoint (x for same-row grid neighbours, y otherwise), which stops tiles of very different heights from flip-flopping. On the monitor page, sensor order **is** the `selectedSensors` localStorage array (the batch API returns sensors in request order). Sensor tiles are deliberately **not** collapsible (they're already small); only charts collapse. `renderSensorTiles()` reconciles tiles by id in place (it used to rebuild `innerHTML` every refresh), so a refresh can't break a drag. Mid-drag it only updates values. Saving the settings dialog merges the checkbox selection with `mergeSelectionOrder()`, keeping the user's order and appending new picks; checkbox order is category order and would otherwise wipe the drag order. Shared handle, dragging and `.collapse-arrow` styles are at the end of `app.css`. The ghost uses the theme's opaque `--surface-solid`. **Sortables nest** (rows inside a reorderable group card, sensor tiles inside the reorderable sensors widget, widgets inside reorderable sections): the innermost sortable sees the bubbling `pointerdown` first and sets `e.__sortableClaimed`, so an outer one never starts a second drag — every `.drag-handle` therefore needs its own sortable, or its press would drag the enclosing item instead. Tests: `tests/js/sortable.test.js` covers the pure math under Node. `tests/test_sortable.py` renders the **real** `charts.html` and `monitor.html` through Jinja with a stubbed `fetch` and drives real PointerEvents in headless Chromium (charts; sensors at grid and phone-column widths). Under `--virtual-time-budget` neither `requestAnimationFrame` nor the Web Animations clock advances. So the harness's `frame()` races rAF against a timeout, and `flush()` (`document.getAnimations().finish()`) fast-forwards slides before positions are measured. Mid-drag checks assert the ghost/placeholder/slide/snap mechanics directly.

**Frontend architecture (shell, themes, layout)**: Every page extends `templates/base.html`, which owns the header (brand + server hostname from the `inject_server_hostname` context processor, page tabs, connection pill, search, Customize, Settings), the phone tab bar (<760px, replaces the header tabs), the Settings and confirm dialogs, the icon sprite and the shared script order (`viewport-heal.js` first, then vendor libs, `service-links.js`, `app.js`, `sortable.js`, `layout.js`, page script — pinned by `tests/page_scripts.py`-based tests).
- **Design tokens only.** All colors/radii/shadows are CSS custom properties in `static/app.css`, per theme: `graphite` (default dark), `light`, `matrix` (the original green-on-black monospace look, kept as a theme) plus `auto` (follows `prefers-color-scheme`). Components never use raw colors, so the user's **accent** (`--accent`/`--accent-rgb`/`--accent-contrast`, set from JS) applies everywhere. Chart series use `--series-1..8`, a categorical palette validated for colorblind separation against the graphite and light surfaces; status colors (`--ok/--warn/--bad/--info`) are reserved for state.
- **No flash of the default theme.** An inline script in `base.html` `<head>` reads `cockpit.theme`, `cockpit.accent`, `cockpit.bg` (`none|aurora|matrix`) and `cockpit.density` and sets `data-theme`/`data-bg`/`data-density` + accent vars before first paint. `Cockpit.prefs` in `app.js` owns changing them afterwards — **keep the two in sync** (keys + defaults). Old settings migrate implicitly: a custom `foregroundColor` becomes the accent, `compactModeEnabled='false'` means comfortable density (compact stays the default). The matrix rain (`Cockpit.matrix`, setInterval at `matrixAnimationRate`) only runs with `data-bg="matrix"` and pauses while the tab is hidden.
- **Arrangeable everything (`static/layout.js`).** A page's cards live in `.widget-grid` (12 columns; `--w` = column span from the saved size, `--w-md` via container query below 1020px, full width below 600px). `Layout.attach(container, {key, itemSelector, getId, reorder, resize, defaultSize, onResize})` adds the corner drag handle (reorder through `sortable.js`) and a bottom-right resize grip (width snaps to columns, height to 4px; a horizontal-only drag keeps height auto; double-click/Backspace resets; arrow keys resize), restores order + sizes on `apply()`, and persists to `cockpit.layout.<page>.<key>` = `{order, sizes}`. Boolean UI state (collapsed sections/groups) uses `Layout.flag()` under the same prefix, so "Reset layout" clears a page by prefix. **Customize** mode (`body.is-editing`, header button / Settings / palette) shows grips on touch devices, row handles inside group cards, section handles and an edit bar; on desktop the grip also appears on hover.
- **Dashboard rendering rule.** Config items without a `group` are standalone tiles (`svc:<id>`, `auto:<name>`, …); a group with 2+ items is one card with a row per item (`svcgroup:<slug>` etc., rows reorderable in Customize mode, card collapsible); a group with exactly one item renders as a standalone tile labelled with the group name. Sections (Services / Devices / Automations / System) are themselves reorderable (section handle) and collapsible. `display_name`s that are ALL CAPS are shown in title case by `Cockpit.humanizeName()` (acronyms kept), so prefer proper case in configs.
- **Confirm before destructive actions.** Turning a service off, shutting down a remote machine, restarting a service, deleting a chart and resets all go through `Cockpit.confirm()` (a promise-based dialog; `window.confirm` is suppressed in iOS home-screen apps). Stopping Tailscale while the page itself was loaded over Tailscale gets an explicit lock-out warning. Users can turn stop-confirmations off in Dashboard settings (`cockpit.confirmStops`). Starting never asks.
- **Command palette.** Ctrl/⌘+K or `/` opens it (`Cockpit.openPalette()`); pages add actions with `Cockpit.registerCommands(() => [{group, title, subtitle, icon, keywords, danger, run}])` — a function, so titles reflect live state ("Stop X" vs "Start X"). Matching requires every query word as a substring.
- **Connection pill.** Dashboard reflects socket.io state (Live / Reconnecting / Server unreachable; reconnection retries forever with backoff); Monitor and Charts mark it from their HTTP polls (`Cockpit.setConnection('ok'|'offline')`).
- **Cross-device sync.** Layouts, chart configs, sensor picks, monitor/chart/dashboard settings and automation arg history are mirrored to `/api/ui_state` (whitelist `SYNC_EXACT` / `SYNC_PREFIXES` in `app.js`); **appearance stays per device**. localStorage is still the working copy (reads stay synchronous): `Storage.prototype.setItem/removeItem` are wrapped so every write path is captured without changes, batched and POSTed after 600ms (beacon on `pagehide`, backoff on failure). Page scripts start from `C.ready.then(init)` — the first pull, capped at 2.5s — so **never read synced keys at script top level** (monitor.js used to; it now reads them in `initMonitor()`). Server values win except keys with an unsent local edit; a synced key missing on the server is deleted locally only if this device has seen it there before (`cockpit.sync.known`), otherwise uploaded. Changes from other devices arrive on tab focus (and live on the dashboard via the `ui_state_changed` socket event, ignoring the tab's own `origin`) as a "Reload" toast. "Reset layout" flushes the removal before reloading. Toggle: Appearance → "Sync layout across devices" (`cockpit.sync.enabled`, per device). Server store: `utils/ui_state.py` → `ui_state.json` (gitignored), string values only, key regex + size caps, validate-then-apply, atomic replace, `revision` bumps on change.
- **Server controls (first class, every page).** The header power button opens the Server dialog (`Cockpit.server` in `app.js`, markup in `base.html`): webserver/host uptime and running commit (dirty / unpushed chips), **Restart webserver**, **Update & restart** (shows incoming commits from a `git fetch`; disabled when up to date) and **Restart host** (always confirmed — not governed by the stop-confirmation setting). Backend `routes/server_api.py` + `utils/server_control.py`: `GET /api/server/info`, `POST /api/server/check_updates`, `POST /api/server/restart {update?}` (with `update`, `git pull --ff-only` first — never merges/rebases; reinstalls `requirements.txt` into `.venv` if it changed; flags a changed `services/` unit, which still needs `scripts/service_mod.sh --install`; a failed pull returns 409 and does **not** restart), `POST /api/server/reboot {"confirm": "reboot"}` (400 without the token). Restart/reboot run from a detached `sh -c 'sleep 1.5; exec …'` child so the response lands first; that works because the unit uses `KillMode=process` (stopping kills only gunicorn, not the child issuing `systemctl restart`). Unit name: `COCKPIT_SERVICE_UNIT` (default `pi-dashboard.service`). **Restarts take ~4s only because of `gunicorn.conf.py`** (auto-loaded from the repo root, the unit's WorkingDirectory) setting `graceful_timeout = 3`: with gunicorn's default 30s, every open dashboard tab's socket.io connection held shutdown for the full 30s, during which the site was unreachable. While restarting, a full-screen overlay polls `/api/server/info` until a *new* process answers (`webserver_started` changed, or `host_booted` for a reboot), then reloads. These replaced the `reboot` / `restart_webserver` automations (the scripts remain in `automation_scripts/`).
- **Other polish worth keeping:** tile sparklines (service memory, machine watts, CPU/RAM/network history kept client-side in `Cockpit.Series`), per-sensor 40-point sparklines on Monitor (refreshed once a minute, separate from the value poll), automation status chips with live elapsed time (from `started_at`), argument history persisted per automation (`cockpit.history.<name>`, ↑/↓ in the input), copy/expand/"last output" for automation output, `document.title` showing how many services are down, PWA manifest + icons (`static/icons/`, rendered from SVG), Inter self-hosted under `static/vendor/fonts/` (OFL license alongside).

**Backend safety notes** (from the full review):
- `/api/control/<service>` accepts `start|stop|restart`; anything else (or a missing/non-JSON body) is a JSON 400.
- `routes/__init__.py` installs `reject_cross_site_writes()`: any non-GET request a browser marks `Sec-Fetch-Site: cross-site` gets 403 (the dashboard has no login, so otherwise any web page a LAN user opened could fire POSTs at it). curl / sensor gateways send no such header and are unaffected. `run_automation` requires a JSON body.
- `eventlet.monkey_patch()` must stay the **first statement** in `rpi_dashboard.py` (before any import). Blocking non-subprocess work (SQLite chart reads) goes through `utils.subprocess_helper.call_blocking(fn, …)` (tpool under eventlet); the patch state is checked per call.
- Automation state carries `started_at` (epoch seconds) alongside the formatted `completed_at`; output is capped at 1,000,000 characters (tail kept). Cancel marks state under the lock before killing, and a run only writes to its own state dict.
- `automation_scripts/kasa.sh --wattage` exits non-zero with no output on a failed read — **never print 0**: `wait_for_power_idle()` treats <5 W as "PC is off, safe to cut power", so a fake 0 once cut a PC mid-Windows-update. `--on/--off` exit with kasa's status.
- `automation_scripts/media_library.sh` only accepts a single exact `media_dir=` line, and does all root work through **`/usr/local/sbin/cockpit-minidlna`** (source: `scripts/root/cockpit-minidlna`): fixed verbs `list|has|add|remove|restart|rescan`, at most one validated `media_dir=[AVP,]/abs/path` argument, only ever touching `/etc/minidlna.conf` (its `MINIDLNA_CONF` test hook is ignored when running as root). It must be installed **root-owned** — if the dashboard user could edit it, the sudoers line would be a root shell. media_library.sh prints the one-time setup if the helper is missing.
- `/api/weather` adds `feels_like`, `humidity`, `wind_mph`, `wind_dir`, `weather_code`, `is_day` (usually null: wttr.in's observation time is UTC but sunrise is local), `high`/`low` and a ≤3-day `forecast`.
- Never go back to sudoers wildcards over generic tools (the old `sed -i * /etc/minidlna.conf`, `grep * …` entries let the dashboard user edit or read any root file, since sed/grep take extra file arguments). New root needs get their own root-owned helper in `scripts/root/`.
- **Service status is one subprocess per interval**: `get_services_info()` runs a single `systemctl show --property=… -- unit…` for all services (it used to be `is-active` + `show MainPID` per service) and adds `since` (epoch the unit last became active, from `ActiveEnterTimestampMonotonic` + boot time — no timezone parsing), `restarts` (`NRestarts`), `state`, `substate` to each `service_status` entry. On any parse/exit problem the broadcaster falls back to the old per-unit calls. The UI shows "up 3d 4h" and "2× restarted".
- `GET /api/service/<id>/logs?lines=N&priority=…` tails `journalctl -u <unit from config>` (`-o short-iso --no-hostname`, lines clamped 10–2000, priority whitelisted). Needs journal read access, which the dashboard user has via the `adm` group. Shown in the details dialog's Logs tab (filter, level, follow every 5s, error/warn highlighting).
- Tests: `tests/conftest.py` forces `DEBUG_MODE=1` and imports `timeseries` from a scratch dir (so the test run never touches the live `timeseries.db`); the `timeseries_env` fixture gives a temp DB.

### WebSocket Events

- `system_stats` - Pushed every 2s with CPU, RAM, disk, network stats
- `service_status` - Pushed every 5s with service running states (includes remote machine status with `rm_` prefix)
- `device_status` - Pushed every 2s with device status (BluOS players, etc.): state, track, volume, seek position, album art URL, online flag
- `automation_update` - Real-time output streaming from automation scripts
- `remote_machine_progress` - Step-by-step progress during remote machine start/stop operations

**Stale-tab recovery**: WebSockets can go zombie after laptop sleep / NAT timeout / mobile-tab throttling — socket.io still reports `connected` but no messages flow, and a backgrounded tab's heartbeat is throttled so it never detects the dead connection. The dashboard listens for `visibilitychange` and on tab focus pulls fresh state via HTTP (`fetchInitialStatus()` + `fetchInitialSystemStats()`), reconciling without requiring a manual refresh. Live broadcasts resume once the underlying transport recovers.

**iOS 26 stuck-viewport self-heal**: A WebKit regression in iOS 26 (rdar://162396204, webkit.org/b/300523) can leave the viewport that `position: fixed` elements use **shrunk by the keyboard's height after the keyboard is dismissed**. On this site that shows up as the background canvas and the phone tab bar ending mid-screen over a black band of bare `<body>` that scrolling doesn't clear, on any page with a text input (the automation "Arguments" fields, settings dialogs). This is not a CSS problem: WebKit clips fixed content to the stale viewport, so a taller element or `100dvh` cannot cover the band. `static/viewport-heal.js` is loaded **first** on every page and **measures** the fault rather than guessing at triggers. It places an invisible fixed probe (`#viewport-probe`, `top:0; bottom:0`) and compares its height and top with `visualViewport` height and offsetTop and with `innerHeight`. A disagreement over 2px that persists `CONFIRM_MS` (250ms) means the viewport is stuck. It heals with a 1px scroll nudge toward content, then escalates to a jump-to-top-and-back; both put the scroll position back exactly. It stops after `MAX_ATTEMPTS` (4) per episode, so it can never scroll-jitter in a loop. It never acts while a text field is focused (the keyboard is legitimately up), while pinch-zoomed, or when `visualViewport` is absent. Triggers are `focusout` (after a 400ms keyboard-close settle), `visualViewport` resize/scroll, `pageshow`, `orientationchange`, tab-visible, and a 3s safety-net poll that pauses while the tab is hidden. Pending checks are never pulled *earlier* by a later event, and the healer ignores the scroll events its own nudges fire. Append `?vpdebug` to any page URL to see a live overlay of the metrics and heal counts on a device. Tests: `tests/js/viewport_heal.test.js` (Node `node:test`, runs against a simulated buggy WebKit) is driven by `tests/test_viewport_heal.py`, which also loads the real module in headless Chromium to prove a healthy browser reads as consistent (zero nudges) and asserts every rendered page loads the script first.

**Front-end load performance**: JS libraries are self-hosted under `static/vendor/` (socket.io 4.5.4, plotly 2.27.0, the Inter font) instead of loaded from a CDN — a LAN tool must not block initial paint on an external network fetch (this caused a multi-second black screen on mobile). All `<script>` tags use `defer` so HTML parses and the skeleton paints immediately; `defer` preserves execution order, so vendored libs load before the page scripts that depend on them. Static assets are cached aggressively (`SEND_FILE_MAX_AGE_DEFAULT = 30 days`) with cache-busting via the `versioned_static(filename)` Jinja helper (registered as a context processor in `rpi_dashboard.py`), which appends `?v=<file mtime>` so a changed file is re-fetched. Use `versioned_static(...)` instead of `url_for('static', ...)` for CSS/JS asset references in templates.

## Sudoers Requirements

For service control and reboot functionality:
```
$USER ALL=(ALL) NOPASSWD: /bin/systemctl start *, /bin/systemctl stop *, /bin/systemctl restart *
$USER ALL=(ALL) NOPASSWD: /sbin/reboot
```

For the DLNA media-library automation (`automation_scripts/media_library.sh`), install the root-owned helper and allow only it:
```
sudo install -o root -g root -m 0755 scripts/root/cockpit-minidlna /usr/local/sbin/cockpit-minidlna
# /etc/sudoers.d/pi-dashboard-media-library  (mode 0440, edit with: sudo visudo -f ...)
$USER ALL=(root) NOPASSWD: /usr/local/sbin/cockpit-minidlna
```
