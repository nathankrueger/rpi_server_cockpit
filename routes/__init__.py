"""Blueprint registration for all routes."""
from flask import jsonify, request

from utils import http_compression

from .pages import pages_bp
from .services_api import services_bp
from .system_api import system_bp
from .automations_api import automations_bp
from .external_api import external_bp
from .remote_machines_api import remote_machines_bp
from .devices_api import devices_bp
from .claude_api import claude_bp
from .ui_state_api import ui_state_bp
from .server_api import server_bp
from .notify_api import notify_bp
from .iperf_api import iperf_bp

# Methods that never change state, so they need no cross-site check.
_SAFE_METHODS = {'GET', 'HEAD', 'OPTIONS'}


def reject_cross_site_writes():
    """Refuse state-changing requests that a browser marks as cross-site.

    The dashboard has no login, so without this any web page a LAN/Tailscale
    user happens to open could fire a "simple" (no-preflight) POST at it -
    e.g. cancel an automation, or trigger one on an endpoint that doesn't
    insist on a JSON body. Browsers stamp every request with Sec-Fetch-Site;
    the dashboard's own pages send 'same-origin'. Non-browser clients (curl,
    sensor gateways posting to /api/timeseries/ingest) send no such header and
    are unaffected, as are older browsers that don't send it (fail open).
    'same-site' is allowed so another service on the same host/tailnet can
    still link in.
    """
    if request.method in _SAFE_METHODS:
        return None
    if request.headers.get('Sec-Fetch-Site', '').lower() == 'cross-site':
        return jsonify({'success': False, 'error': 'Cross-site request refused'}), 403
    return None


def register_blueprints(app):
    """Register all blueprints with the Flask app."""
    # App-level, so it also covers blueprints registered outside this function
    # (the timeseries blueprint).
    app.before_request(reject_cross_site_writes)
    # gzip for /static and every text response (utils/http_compression.py)
    http_compression.init_app(app)

    app.register_blueprint(pages_bp)
    app.register_blueprint(services_bp)
    app.register_blueprint(system_bp)
    app.register_blueprint(automations_bp)
    app.register_blueprint(external_bp)
    app.register_blueprint(remote_machines_bp)
    app.register_blueprint(devices_bp)
    app.register_blueprint(claude_bp)
    app.register_blueprint(ui_state_bp)
    app.register_blueprint(server_bp)
    app.register_blueprint(notify_bp)
    app.register_blueprint(iperf_bp)
