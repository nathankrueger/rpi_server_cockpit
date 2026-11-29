"""Shared fixtures for backend tests.

DEBUG_MODE is forced on before anything imports app_state, so background work
spawned by routes (automations, remote-machine power ops) runs on plain threads
instead of eventlet greenthreads, which would never run without a hub.
"""
import os
import pathlib
import sys

os.environ.setdefault('DEBUG_MODE', '1')

ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402


@pytest.fixture(scope='session')
def flask_app():
    """The real route blueprints on a bare Flask app.

    No SocketIO instance (get_socketio() is None, so emits are skipped), no
    background threads, and no timeseries blueprint (see timeseries_env).
    """
    from flask import Flask
    from routes import register_blueprints

    app = Flask(__name__, template_folder=str(ROOT / 'templates'),
                static_folder=str(ROOT / 'static'))
    app.config['TESTING'] = True
    register_blueprints(app)
    return app


@pytest.fixture
def client(flask_app):
    return flask_app.test_client()


@pytest.fixture(scope='session')
def timeseries_pkg(tmp_path_factory):
    """Import the timeseries package without touching the repo's timeseries.db.

    timeseries.routes opens TimeseriesDB('timeseries.db') - a path relative to
    the cwd - at import time, so import it from a scratch directory.
    """
    if 'timeseries' in sys.modules:
        import timeseries
        return timeseries
    scratch = tmp_path_factory.mktemp('ts_import')
    old_cwd = os.getcwd()
    os.chdir(scratch)
    try:
        import timeseries
    finally:
        os.chdir(old_cwd)
    return timeseries


@pytest.fixture
def timeseries_env(timeseries_pkg, tmp_path, monkeypatch):
    """(client, db) for the timeseries blueprint backed by a fresh temp DB."""
    from flask import Flask
    from routes import reject_cross_site_writes
    from timeseries import routes as ts_routes
    from timeseries.db import TimeseriesDB

    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    monkeypatch.setattr(ts_routes, 'timeseries_db', db)

    app = Flask('ts_test')
    app.config['TESTING'] = True
    app.before_request(reject_cross_site_writes)
    app.register_blueprint(ts_routes.timeseries_bp)
    return app.test_client(), db
