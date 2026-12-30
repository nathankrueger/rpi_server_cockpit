"""Boot data: a page's first GETs, answered inside the page itself.

Every page used to load, run its scripts, and only then ask the server for what
to draw: the cross-device UI state, then (once that landed) the series-rename
log, then its configs, then their status. Four round trips in a row, after the
scripts, before anything real was on screen: on LTE over tailnet (~250 ms RTT)
over a second of waiting on a page that needs a few KB of data.

Now the server answers those GETs while it renders the HTML: render_page()
embeds {url: JSON body} as <script type="application/json" id="cockpit-boot">,
and Cockpit.fetchJSON() (static/app.js) hands each URL's body to the first
request for it, so the first render needs no round trip. Later requests for the
same URL (refreshes, polls) go to the network as before.

Each answer comes from dispatching the URL through the app's real route (in a
nested request context), so it is byte-for-byte what the API would have said and
can't drift from it. Only cheap GETs belong here: every one listed reads an
in-memory cache, a config file or a small table, and a slow one would delay the
whole page. A URL that fails (non-200, exception) is left out, and the page
fetches it as it always did.
"""
import logging

from flask import current_app, render_template
from werkzeug.exceptions import HTTPException

log = logging.getLogger(__name__)

# Every page: the sync pull behind Cockpit.ready, and the rename log the page
# applies before reading saved chart/sensor ids (both in static/app.js).
COMMON = ['/api/ui_state', '/api/timeseries/renames']

PAGES = {
    'index.html': ['/api/services', '/api/remote_machines', '/api/devices', '/api/automations',
                   '/api/remote_machines/status', '/api/status', '/api/system', '/api/devices/status'],
    'monitor.html': ['/api/services', '/api/status', '/api/system', '/api/timeseries/list', '/api/notify/rules'],
    'charts.html': ['/api/timeseries/list', '/api/notify/rules', '/api/timeseries/analyses'],
    'iperf.html': ['/api/iperf'],
}


def boot_responses(template):
    """{url: JSON body} for the GETs `template`'s page makes first."""
    app = current_app._get_current_object()
    out = {}
    for url in COMMON + PAGES.get(template, []):
        try:
            with app.test_request_context(url, method='GET'):
                resp = app.make_response(app.dispatch_request())
                if resp.status_code == 200 and resp.is_json:
                    out[url] = resp.get_json()
        except HTTPException as e:  # e.g. a blueprint this app doesn't register
            log.warning('boot data: %s answered %s', url, e.code)
        except Exception:  # never let boot data break the page: it just fetches instead
            log.exception('boot data: %s failed', url)
    return out


def render_page(template, **context):
    """render_template() with the page's boot data, never cached by the browser.

    no-cache: the HTML now carries live state, so a copy must never be reused
    without asking the server (there's no validator, so asking = a fresh page).
    The back/forward cache is unaffected (pages there are kept alive, not refetched).
    """
    resp = current_app.make_response(render_template(template, boot=boot_responses(template), **context))
    resp.headers['Cache-Control'] = 'no-cache'
    return resp
