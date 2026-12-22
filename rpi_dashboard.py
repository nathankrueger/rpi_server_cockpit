"""
Raspberry Pi Dashboard - Main Entry Point

This is the top-level application file that:
1. Initializes Flask and SocketIO
2. Registers all blueprints
3. Starts background threads
4. Provides the WSGI application entry point
"""
import os

# Monkey patch for eventlet (only in production). This must run before *any*
# other import: modules below create threading.Lock()s at import time and
# utils.subprocess_helper picks its tpool strategy from the patch state, so
# patching after importing them (as this file used to) left real OS locks and
# un-offloaded subprocess calls in place whenever the app was started with
# `python rpi_dashboard.py` instead of gunicorn's eventlet worker (which
# patches before loading this module). DEBUG_MODE is read straight from the
# environment for the same reason - importing app_state first would defeat it.
if os.environ.get('DEBUG_MODE') != '1':
    import eventlet
    eventlet.monkey_patch()

import socket

import psutil  # noqa: E402
from datetime import timedelta  # noqa: E402

from flask import Flask, url_for  # noqa: E402
from flask_socketio import SocketIO  # noqa: E402

from app_state import DEBUG_MODE, set_socketio  # noqa: E402
from utils import init_server_config  # noqa: E402
from routes import register_blueprints  # noqa: E402
from socketio_handlers import register_socketio_handlers  # noqa: E402
from background import start_all_background_threads  # noqa: E402

# Create Flask app
app = Flask(__name__)
# Generate a random secret key on startup for Flask session management
app.config['SECRET_KEY'] = os.environ.get('FLASK_SECRET_KEY', os.urandom(24).hex())

# Cache static assets aggressively in the browser. Stale assets are avoided via the
# cache-busting ?v=<mtime> query appended by the versioned_static() Jinja helper below.
app.config['SEND_FILE_MAX_AGE_DEFAULT'] = timedelta(days=30)


@app.context_processor
def inject_versioned_static():
    """Expose versioned_static() to templates.

    Appends a ?v=<file mtime> query to static URLs so browsers can cache assets for a
    long time but still re-fetch them when the file changes.
    """
    def versioned_static(filename):
        url = url_for('static', filename=filename)
        try:
            mtime = int(os.stat(os.path.join(app.static_folder, filename)).st_mtime)
            return f"{url}?v={mtime}"
        except OSError:
            return url
    return dict(versioned_static=versioned_static)


@app.context_processor
def inject_server_hostname():
    """Expose the server's hostname to every page (header brand + <title>), so
    it renders server-side instead of popping in once the first stats arrive."""
    # server_started pins the page to this process: a page resumed after a
    # restart reloads itself (static/app.js) so it never runs stale code.
    return dict(server_hostname=socket.gethostname(),
                server_started=psutil.Process(os.getpid()).create_time())

# Create SocketIO with appropriate async mode
async_mode = 'threading' if DEBUG_MODE else 'eventlet'
socketio = SocketIO(app, cors_allowed_origins="*", async_mode=async_mode)

# Store socketio instance in app_state for use by other modules
set_socketio(socketio)

# Initialize server config
init_server_config()

# Register all blueprints (routes)
register_blueprints(app)

# Register timeseries blueprint
from timeseries import timeseries_bp
app.register_blueprint(timeseries_bp)

# Register SocketIO event handlers
register_socketio_handlers(socketio)

# Start all background monitoring threads
start_all_background_threads()

# gzip every static file once now, so no page load waits on compressing one
from utils.http_compression import warm_static_cache  # noqa: E402
socketio.start_background_task(warm_static_cache, app.static_folder)

# Start timeseries data collector
from timeseries import start_collector
start_collector()

# Data management: resume any operation a crash interrupted, then run the
# nightly retention schedule (timeseries/data_jobs.py)
from timeseries.data_jobs import start_data_maintenance  # noqa: E402
from timeseries.data_routes import get_runner  # noqa: E402
start_data_maintenance(get_runner())

# Weather stations: any number of Ambient Weather Network / Weather Underground
# sources whose readings are chart series (timeseries/sources.py; none until
# Charts → Data → Sources connects one, kept in gitignored config/sources/)
from timeseries.sources import start_sources  # noqa: E402
start_sources()

# The weather forecast for this place (Open-Meteo; off until Charts → Data →
# Sources sets the location, kept in gitignored config/forecast.json)
from timeseries.forecast import start_forecast  # noqa: E402
start_forecast()

# Notifications: delivery (ntfy, ...), threshold alerts on chart data, and the
# host-rebooted-unexpectedly check (notify/; config/notifications.json)
from notify import start_notifications  # noqa: E402
start_notifications()


def create_app():
    """WSGI application wrapper for gunicorn deployment."""
    return app


if __name__ == '__main__':
    socketio.run(app, host='0.0.0.0', port=5000, debug=True, allow_unsafe_werkzeug=True)
