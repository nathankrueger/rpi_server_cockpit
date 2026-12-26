#!/usr/bin/env python3
"""Page-load benchmark: what a person waits for when they open a page.

Drives the system Chromium (headless) over the DevTools protocol on a pipe
(``--remote-debugging-pipe``: stdlib only, no Playwright/Puppeteer), loads each
page cold (fresh profile: empty HTTP cache and localStorage) and warm (the same
profile again: what a phone reopening the app sees), and times the milestones a
user actually waits for — not just the browser's ``load`` event:

  ttfb      the HTML's first byte
  fcp       first contentful paint (the shell: header, skeletons)
  dcl       DOMContentLoaded (every deferred script has run)
  ready     the page's own content is on screen, with real data:
              /         service status dots + system stats + devices/automations
              /monitor  services glance + system figures + sensor values
              /charts   every expanded chart drawn
  external  /monitor's weather and stocks (third-party APIs; reported, never part of ready)

Slow links are Chromium's network emulation (``Network.emulateNetworkConditions``):
per-request latency plus a bandwidth cap. It adds no TCP handshakes or loss,
so a real link is somewhat worse than the same profile here.

  lan        unthrottled (this host to itself: the floor)
  wifi       100 Mbit / 40 Mbit, 8 ms   (a laptop or phone on the home WiFi)
  tailnet    20 Mbit / 10 Mbit, 60 ms   (a decent remote link through tailscale)
  lte-low    1.5 Mbit / 0.5 Mbit, 250 ms (LTE with low bars, over tailnet)

  any other link spelled DOWN/RTT[/UP] as tc spells a rate: 5mbit/120ms, 800kbit/300ms/200kbit

The page's writes never reach the server: a script injected before the page's
own blocks every same-origin non-GET request except the read-only POSTs the
pages use for queries, so benchmarking the live dashboard can't change its
synced UI state, run an automation or toggle a service.

Usage:
  python scripts/bench_page_load.py                                   # all pages, lan + lte-low, 3 runs
  python scripts/bench_page_load.py --url http://127.0.0.1:5000 --link lan,wifi,tailnet,lte-low --runs 5
  python scripts/bench_page_load.py --pages /monitor --link lte-low --device phone --json /tmp/out.json
  python scripts/bench_page_load.py --pages / --runs 1 --waterfall    # every request, timed
"""
import argparse
import json
import os
import re
import shutil
import statistics
import subprocess
import sys
import tempfile
import threading
import time

LINKS = {
    'lan': None,
    'wifi': {'down': 100e6, 'up': 40e6, 'rtt': 8},
    'tailnet': {'down': 20e6, 'up': 10e6, 'rtt': 60},
    'lte-low': {'down': 1.5e6, 'up': 0.5e6, 'rtt': 250},
}

DEVICES = {
    'desktop': {'width': 1280, 'height': 900, 'deviceScaleFactor': 1, 'mobile': False},
    'phone': {'width': 390, 'height': 844, 'deviceScaleFactor': 3, 'mobile': True},
}

# Same-origin POSTs that only read (queries with a body); every other non-GET is blocked.
READ_POSTS = ['/api/timeseries/data/batch', '/api/timeseries/minmax', '/api/timeseries/analyze', '/api/weather', '/api/stocks/',
              '/socket.io/']


def link_of(name):
    if name in LINKS:
        return LINKS[name]

    def bits(r):
        m = re.fullmatch(r'(\d+(?:\.\d+)?)(bit|kbit|mbit|gbit)', r or '')
        return float(m.group(1)) * {'bit': 1, 'kbit': 1e3, 'mbit': 1e6, 'gbit': 1e9}[m.group(2)] if m else None

    parts = name.split('/')
    down = bits(parts[0]) if parts else None
    rtt = re.fullmatch(r'(\d+)ms', parts[1]) if len(parts) > 1 else None
    up = bits(parts[2]) if len(parts) > 2 else (down / 4 if down else None)
    if not down or not up or not rtt:
        raise SystemExit(f'--link {name}: one of {", ".join(LINKS)} or DOWN/RTT[/UP] like 5mbit/120ms')
    return {'down': down, 'up': up, 'rtt': int(rtt.group(1))}


# Injected before any page script. Records milestones as the first time each
# predicate holds (checked on every DOM mutation batch, and every 25ms), and
# blocks writes. Predicates read only the DOM, so they measure old and new code alike.
INSTRUMENT = r"""
(() => {
  const READ_POSTS = %(read_posts)s;
  const B = window.__bench = { marks: {}, blocked: [] };
  const sameOrigin = (u) => { try { return new URL(u, location.href).origin === location.origin; } catch (e) { return false; } };
  const pathOf = (u) => { try { return new URL(u, location.href).pathname; } catch (e) { return ''; } };
  const isWrite = (method, url) => method && method.toUpperCase() !== 'GET' && method.toUpperCase() !== 'HEAD'
      && sameOrigin(url) && !READ_POSTS.some(p => pathOf(url).startsWith(p));
  const origFetch = window.fetch;
  window.fetch = function (input, init) {
    const url = typeof input === 'string' ? input : (input && input.url) || String(input);
    const method = (init && init.method) || (input && input.method) || 'GET';
    if (isWrite(method, url)) {
      B.blocked.push(method + ' ' + pathOf(url));
      return Promise.resolve(new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }));
    }
    return origFetch.apply(this, arguments);
  };
  if (navigator.sendBeacon) navigator.sendBeacon = function (url) { B.blocked.push('BEACON ' + pathOf(url)); return true; };

  const txt = (sel) => { const el = document.querySelector(sel); return el ? el.textContent.trim() : ''; };
  const has = (sel) => !!document.querySelector(sel);
  const filled = (sel) => { const t = txt(sel); return t !== '' && !t.startsWith('—') && !t.startsWith('--'); };
  const sectionDone = (gridSel) => {  // rendered, or hidden because it has nothing (never: not parsed yet)
    const grid = document.querySelector(gridSel);
    if (!grid || document.readyState === 'loading') return false;
    const section = grid.closest('.section');
    return (section && section.classList.contains('empty-hidden')) || (grid.children.length > 0 && !grid.querySelector('.skeleton'));
  };
  const PAGES = {
    '/': {
      services: () => has('#services-grid .dot.ok, #services-grid .dot.bad') && !has('#services-grid .skeleton-card'),
      system: () => filled('#cpu-value') && filled('#ram-value'),
      devices: () => sectionDone('#devices-grid'),
      automations: () => sectionDone('#automations-grid'),
    },
    '/monitor': {
      status: () => has('#service-indicators') && !has('#service-indicators .skeleton') && filled('#cpu-status'),
      sensors: () => has('#sensor-data .sensor-item .sensor-value') ? [...document.querySelectorAll('#sensor-data .sensor-item .sensor-value')].every(e => /\d/.test(e.textContent))
                     : has('#sensor-data .sensor-data-empty') && !!window.__bench.marks.status,
    },
    '/charts': {
      charts: () => {
        const wraps = [...document.querySelectorAll('#charts-container .chart-wrapper:not(.collapsed)')];
        if (!wraps.length) return has('#charts-container .empty-state, #charts-container .error-message');
        return wraps.every(w => { const p = w.querySelector('.chart-plot'); return p && p.dataset.plotted === '1'; });
      },
    },
  };
  const EXTERNAL = {
    '/monitor': {
      weather: () => { const t = txt('.weather-temp'); return t !== '' && t !== '--°'; },
      stocks: () => has('#stock-chart .main-svg, [data-widget-id="stocks"] .main-svg'),
    },
  };
  const preds = PAGES[location.pathname] || {};
  const ext = EXTERNAL[location.pathname] || {};
  function check() {
    const now = performance.now();
    for (const [k, f] of Object.entries(preds)) if (!(k in B.marks)) { try { if (f()) B.marks[k] = now; } catch (e) {} }
    for (const [k, f] of Object.entries(ext)) if (!(k in B.marks)) { try { if (f()) B.marks[k] = now; } catch (e) {} }
    if (!('ready' in B.marks) && Object.keys(preds).every(k => k in B.marks)) B.marks.ready = now;
  }
  let queued = false;
  const mo = new MutationObserver(() => { if (!queued) { queued = true; queueMicrotask(() => { queued = false; check(); }); } });
  const start = () => { mo.observe(document.documentElement, { subtree: true, childList: true, characterData: true, attributes: true }); check(); };
  if (document.documentElement) start(); else document.addEventListener('readystatechange', start, { once: true });
  setInterval(check, 25);
  B.expected = Object.keys(preds).concat(['ready']);
  B.external = Object.keys(ext);
})();
"""

COLLECT = r"""
(() => {
  const n = performance.getEntriesByType('navigation')[0] || {};
  const p = {}; performance.getEntriesByType('paint').forEach(e => { p[e.name] = e.startTime; });
  return JSON.stringify({
    ttfb: n.responseStart, dcl: n.domContentLoadedEventEnd, load: n.loadEventEnd || null,
    fcp: p['first-contentful-paint'] || null,
    marks: window.__bench ? window.__bench.marks : {},
    expected: window.__bench ? window.__bench.expected : [],
    external: window.__bench ? window.__bench.external : [],
    blocked: window.__bench ? window.__bench.blocked : [],
  });
})()
"""


class CDP:
    """Chromium's DevTools protocol over --remote-debugging-pipe (fd 3 in, fd 4 out, NUL-framed JSON)."""

    def __init__(self, chrome):
        self.profile = tempfile.mkdtemp(prefix='bench-chromium-')
        to_chrome_r, self._w = os.pipe()
        self._r, from_chrome_w = os.pipe()

        def wire():
            a, b = os.dup(to_chrome_r), os.dup(from_chrome_w)
            os.dup2(a, 3)
            os.dup2(b, 4)

        self.proc = subprocess.Popen(
            [chrome, '--headless=new', '--remote-debugging-pipe', '--no-sandbox', '--disable-gpu',
             '--disable-dev-shm-usage', '--no-first-run', '--no-default-browser-check',
             '--disable-background-networking', '--disable-component-update', '--disable-sync',
             # else it asks the desktop keyring for its cookie key, and with that
             # locked every http load waits for good (file:// pages don't)
             '--password-store=basic',
             '--disable-features=Translate,MediaRouter,OptimizationHints',
             f'--user-data-dir={self.profile}', 'about:blank'],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # wire() runs before close_fds, which then keeps exactly 0-4
            preexec_fn=wire, pass_fds=(3, 4))
        os.close(to_chrome_r)
        os.close(from_chrome_w)
        self._id = 0
        self._lock = threading.Lock()
        self._waiters = {}
        self._events = []
        self._ev_cv = threading.Condition()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()

    def _read(self):
        buf = b''
        while True:
            try:
                chunk = os.read(self._r, 1 << 16)
            except OSError:
                break
            if not chunk:
                break
            buf += chunk
            while b'\0' in buf:
                raw, buf = buf.split(b'\0', 1)
                msg = json.loads(raw)
                if 'id' in msg:
                    w = self._waiters.pop(msg['id'], None)
                    if w:
                        w['msg'] = msg
                        w['ev'].set()
                else:
                    with self._ev_cv:
                        self._events.append(msg)
                        self._ev_cv.notify_all()

    def send(self, method, params=None, session=None, timeout=60):
        with self._lock:
            self._id += 1
            mid = self._id
        msg = {'id': mid, 'method': method, 'params': params or {}}
        if session:
            msg['sessionId'] = session
        w = {'ev': threading.Event()}
        self._waiters[mid] = w
        os.write(self._w, json.dumps(msg).encode() + b'\0')
        if not w['ev'].wait(timeout):
            raise TimeoutError(method)
        m = w['msg']
        if 'error' in m:
            raise RuntimeError(f"{method}: {m['error']}")
        return m.get('result', {})

    def drain(self, session):
        """Take (and forget) the events recorded so far for one session."""
        with self._ev_cv:
            mine = [e for e in self._events if e.get('sessionId') == session]
            self._events = [e for e in self._events if e.get('sessionId') != session]
        return mine

    def close(self):
        try:
            self.send('Browser.close', timeout=5)
        except Exception:
            pass
        try:
            self.proc.wait(5)
        except Exception:
            self.proc.kill()
        shutil.rmtree(self.profile, ignore_errors=True)


def requests_from(events):
    """Network events → one row per request: url, ms from the document request, KB, cached."""
    reqs, t0 = {}, None
    for e in events:
        m, p = e['method'], e.get('params', {})
        if m == 'Network.requestWillBeSent':
            r = reqs.setdefault(p['requestId'], {})
            r.update(url=p['request']['url'], method=p['request']['method'], type=p.get('type'), start=p['timestamp'])
            if t0 is None and p.get('type') == 'Document':
                t0 = p['timestamp']
        elif m == 'Network.responseReceived':
            r = reqs.setdefault(p['requestId'], {})
            resp = p['response']
            r['status'] = resp.get('status')
            r['cached'] = bool(resp.get('fromDiskCache') or resp.get('fromMemoryCache') or resp.get('fromPrefetchCache'))
            r['encoding'] = {k.lower(): v for k, v in (resp.get('headers') or {}).items()}.get('content-encoding', '')
            r['ttfb'] = p['timestamp']
        elif m == 'Network.requestServedFromCache':
            reqs.setdefault(p['requestId'], {})['cached'] = True
        elif m == 'Network.loadingFinished':
            r = reqs.setdefault(p['requestId'], {})
            r['end'] = p['timestamp']
            r['bytes'] = p.get('encodedDataLength', 0)
        elif m == 'Network.loadingFailed':
            r = reqs.setdefault(p['requestId'], {})
            r['end'] = p['timestamp']
            r['failed'] = p.get('errorText') or 'failed'
    t0 = t0 or min((r['start'] for r in reqs.values() if 'start' in r), default=0)
    out = []
    for r in reqs.values():
        if 'start' not in r:
            continue
        out.append({
            'url': r['url'], 'method': r['method'], 'type': r.get('type'),
            'start': (r['start'] - t0) * 1000,
            'resp': (r['ttfb'] - t0) * 1000 if 'ttfb' in r else None,
            'end': (r['end'] - t0) * 1000 if 'end' in r else None,
            'kb': (r.get('bytes') or 0) / 1024, 'cached': r.get('cached', False),
            'status': r.get('status'), 'encoding': r.get('encoding', ''), 'failed': r.get('failed'),
        })
    out.sort(key=lambda x: x['start'])
    return out


def load_once(cdp, session, url, timeout_s):
    """Navigate and wait for the page's 'ready' mark (or the timeout). Returns the numbers."""
    cdp.drain(session)
    cdp.send('Page.navigate', {'url': url}, session)
    deadline = time.monotonic() + timeout_s
    result = None
    while time.monotonic() < deadline:
        time.sleep(0.05)
        try:
            val = cdp.send('Runtime.evaluate', {'expression': COLLECT, 'returnByValue': True}, session, timeout=10)
            result = json.loads(val['result']['value'])
        except Exception:
            continue
        if 'ready' in result['marks'] and all(k in result['marks'] for k in result['external']):
            break
        if 'ready' in result['marks'] and time.monotonic() > deadline - timeout_s * 0.5:
            break  # externals are slow/failing: don't hold the run hostage to them
    time.sleep(0.3)  # let the requests in flight at ready land in the log
    try:
        val = cdp.send('Runtime.evaluate', {'expression': COLLECT, 'returnByValue': True}, session, timeout=10)
        result = json.loads(val['result']['value'])
    except Exception:
        pass
    result = result or {'marks': {}, 'expected': [], 'external': []}
    result['timed_out'] = 'ready' not in result['marks']
    try:  # main-thread busy time for this document (counters reset on navigation)
        m = {x['name']: x['value'] for x in cdp.send('Performance.getMetrics', {}, session)['metrics']}
        result['cpu'] = {k: m.get(k + 'Duration', 0) * 1000 for k in ('Script', 'Layout', 'RecalcStyle', 'Task')}
    except Exception:
        result['cpu'] = {}
    events = cdp.drain(session)
    result['requests'] = requests_from(events)
    result['errors'] = [
        (e['params'].get('exceptionDetails', {}).get('exception', {}).get('description')
         or e['params'].get('exceptionDetails', {}).get('text', ''))[:300]
        for e in events if e['method'] == 'Runtime.exceptionThrown']
    return result


def run_page(cdp, base, page, link, device, timeout_s):
    """One cold load (fresh context) and one warm load (same context again)."""
    ctx = cdp.send('Target.createBrowserContext', {'disposeOnDetach': True})['browserContextId']
    target = cdp.send('Target.createTarget', {'url': 'about:blank', 'browserContextId': ctx})['targetId']
    session = cdp.send('Target.attachToTarget', {'targetId': target, 'flatten': True})['sessionId']
    try:
        cdp.send('Network.enable', {}, session)
        cdp.send('Page.enable', {}, session)
        cdp.send('Runtime.enable', {}, session)
        cdp.send('Performance.enable', {'timeDomain': 'threadTicks'}, session)
        dev = DEVICES[device]
        cdp.send('Emulation.setDeviceMetricsOverride', dev, session)
        if dev['mobile']:
            cdp.send('Emulation.setTouchEmulationEnabled', {'enabled': True, 'maxTouchPoints': 5}, session)
        if link:
            cdp.send('Network.emulateNetworkConditions', {
                'offline': False, 'latency': link['rtt'],
                'downloadThroughput': link['down'] / 8, 'uploadThroughput': link['up'] / 8,
            }, session)
        cdp.send('Page.addScriptToEvaluateOnNewDocument',
                 {'source': INSTRUMENT % {'read_posts': json.dumps(READ_POSTS)}}, session)
        url = base.rstrip('/') + page
        cold = load_once(cdp, session, url, timeout_s)
        cdp.send('Page.navigate', {'url': 'about:blank'}, session)
        time.sleep(0.2)
        warm = load_once(cdp, session, url, timeout_s)
        return cold, warm
    finally:
        try:
            cdp.send('Target.closeTarget', {'targetId': target})
        except Exception:
            pass
        try:
            cdp.send('Target.disposeBrowserContext', {'browserContextId': ctx})
        except Exception:
            pass


def summarize(r):
    reqs = r['requests']
    net = [q for q in reqs if not q['cached'] and not q['url'].startswith('data:')]
    doc = next((q for q in reqs if q['type'] == 'Document'), None)
    return {
        # the document's response start from the network log: navigation timing
        # doesn't include Chromium's emulated latency
        'ttfb': doc['resp'] if doc and doc.get('resp') is not None else r.get('ttfb'),
        'fcp': r.get('fcp'), 'dcl': r.get('dcl'),
        'ready': r['marks'].get('ready'),
        'marks': r['marks'],
        'requests': len(reqs), 'network_requests': len(net),
        'kb': sum(q['kb'] for q in reqs),
        'timed_out': r['timed_out'], 'blocked': r.get('blocked', []),
        'cpu_task': r.get('cpu', {}).get('Task'), 'cpu_script': r.get('cpu', {}).get('Script'),
    }


def med(vals):
    vals = [v for v in vals if v is not None]
    return statistics.median(vals) if vals else None


def fmt(ms):
    if ms is None:
        return '      —'
    return f'{ms / 1000:6.2f}s' if ms >= 1000 else f'{ms:5.0f}ms'


def print_waterfall(r, title):
    print(f'\n  waterfall: {title}')
    for q in r['requests']:
        path = re.sub(r'^https?://[^/]+', '', q['url'])
        if len(path) > 70:
            path = path[:67] + '...'
        tag = 'cache' if q['cached'] else (q['encoding'] or 'raw')
        if q.get('failed'):
            tag = 'FAIL'
        end = f"{q['end']:7.0f}" if q['end'] is not None else '      …'
        print(f"    {q['start']:7.0f} → {end} ms  {q['kb']:8.1f} KB {tag:5s} {q['method']:4s} {path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('--url', default='http://127.0.0.1:5000')
    ap.add_argument('--pages', default='/,/monitor,/charts')
    ap.add_argument('--link', default='lan,lte-low')
    ap.add_argument('--device', default='desktop', choices=sorted(DEVICES))
    ap.add_argument('--runs', type=int, default=3)
    ap.add_argument('--timeout', type=float, default=90, help='seconds to wait for ready, per load')
    ap.add_argument('--chrome', default=shutil.which('chromium') or shutil.which('chromium-browser') or '/usr/bin/chromium')
    ap.add_argument('--json', help='write every run (with its request log) here')
    ap.add_argument('--waterfall', action='store_true', help='print every request of the last run')
    args = ap.parse_args()

    pages = [p.strip() for p in args.pages.split(',') if p.strip()]
    links = [(name, link_of(name)) for name in args.link.split(',') if name.strip()]
    cdp = CDP(args.chrome)
    all_runs = []
    try:
        cdp.send('Browser.getVersion', timeout=30)
        print(f'{args.url}  device={args.device}  runs={args.runs}  (median; ready = the page\'s data on screen)')
        print(f"{'page':9s} {'link':9s} {'cache':5s} {'ttfb':>7s} {'fcp':>7s} {'dcl':>7s} {'ready':>7s}  {'reqs':>4s} {'KB':>7s} {'cpu':>7s}  milestones")
        for name, link in links:
            for page in pages:
                cold_runs, warm_runs = [], []
                for i in range(args.runs):
                    cold, warm = run_page(cdp, args.url, page, link, args.device, args.timeout)
                    cold_runs.append(cold)
                    warm_runs.append(warm)
                    all_runs.append({'page': page, 'link': name, 'device': args.device, 'run': i,
                                     'cold': cold, 'warm': warm})
                for label, runs in (('cold', cold_runs), ('warm', warm_runs)):
                    s = [summarize(r) for r in runs]
                    keys = [k for k in runs[-1].get('expected', []) + runs[-1].get('external', []) if k != 'ready']
                    marks = '  '.join(f"{k}={fmt(med([x['marks'].get(k) for x in s])).strip()}" for k in keys)
                    to = sum(x['timed_out'] for x in s)
                    print(f"{page:9s} {name:9s} {label:5s} {fmt(med([x['ttfb'] for x in s]))} {fmt(med([x['fcp'] for x in s]))} "
                          f"{fmt(med([x['dcl'] for x in s]))} {fmt(med([x['ready'] for x in s]))}  "
                          f"{med([x['network_requests'] for x in s]):4.0f} {med([x['kb'] for x in s]):7.0f} {fmt(med([x['cpu_task'] for x in s]))}  {marks}"
                          + (f'  TIMEOUT x{to}' if to else ''), flush=True)
                if args.waterfall:
                    print_waterfall(cold_runs[-1], f'{page} {name} cold')
                    print_waterfall(warm_runs[-1], f'{page} {name} warm')
                errors = sorted({e for r in cold_runs + warm_runs for e in r.get('errors', [])})
                for e in errors:
                    print(f'          PAGE ERROR: {e}')
                blocked = sorted({b for r in cold_runs + warm_runs for b in r.get('blocked', [])})
                if blocked:
                    print(f'          (writes blocked: {", ".join(blocked)})')
    finally:
        cdp.close()
    if args.json:
        with open(args.json, 'w') as f:
            json.dump(all_runs, f, indent=1)
        print(f'wrote {args.json}')


if __name__ == '__main__':
    main()
