"""Shared fixtures for backend tests.

DEBUG_MODE is forced on before anything imports app_state, so background work
spawned by routes (automations, remote-machine power ops) runs on plain threads
instead of eventlet greenthreads, which would never run without a hub.
"""
import os
import pathlib
import sys
import tempfile

os.environ.setdefault('DEBUG_MODE', '1')
# the weather forecast's settings (timeseries/forecast.py): never the install's own
os.environ.setdefault('COCKPIT_FORECAST_CONFIG',
                      os.path.join(tempfile.mkdtemp(prefix='cockpit-forecast-'), 'forecast.json'))
# and the speed test's logins and results (iperf/store.py)
_iperf = tempfile.mkdtemp(prefix='cockpit-iperf-')
os.environ.setdefault('COCKPIT_IPERF_CONFIG', os.path.join(_iperf, 'iperf.json'))
os.environ.setdefault('COCKPIT_IPERF_STATE', os.path.join(_iperf, 'iperf_state.json'))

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


@pytest.fixture
def notify_env(timeseries_pkg, tmp_path, monkeypatch):
    """A NotifyService on temp files and a temp TimeseriesDB, installed as the
    process-wide service (so the /api/notify/* routes use it), with a `fake`
    channel type that records what it's asked to send and a fake systemd for
    the service watcher (`watch`). Nothing is started."""
    from types import SimpleNamespace

    from notify import channels as ch
    from notify.core import NotifyService, set_service
    from timeseries.db import TimeseriesDB

    class FakeChannel(ch.Channel):
        type = 'fake'
        label = 'Fake'
        fields = [ch.Field('target', 'Target', 'text', required=True),
                  ch.Field('secret', 'Secret', 'secret')]
        sent = []
        fail = None   # set to a ChannelError to make sends fail

        def summary(self):
            return f"fake:{self.cfg.get('target')}"

        def send(self, n, link=None):
            if FakeChannel.fail:
                raise FakeChannel.fail
            FakeChannel.sent.append((dict(self.cfg), n, link))

    monkeypatch.setitem(ch.CHANNEL_TYPES, 'fake', FakeChannel)
    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    builtin = [{'id': 'cpu_temp', 'name': 'CPU Temperature', 'units': '°F'}]
    renames = []
    # A fake systemd for the service watcher: the services config, the status
    # the broadcaster would have cached, the journal (None = unreadable), the boot
    watch = SimpleNamespace(services=[], status={}, events={}, journal=True, boot_id='boot-a', uptime=86400.0)

    def unit_events(unit, since=None, this_boot=False, user=False):
        if not watch.journal:
            return None
        return [dict(e) for e in watch.events.get(unit, []) if since is None or e['at'] >= since]

    svc = NotifyService(str(tmp_path / 'notifications.json'), str(tmp_path / 'notify_state.json'),
                        str(tmp_path / 'host_state.json'), db=lambda: db, builtin_meta=lambda: builtin,
                        renames=lambda seq: [r for r in renames if r['seq'] > seq], sending_enabled=True,
                        watcher={'services': lambda: watch.services,
                                 'status': lambda: {k: dict(v) for k, v in watch.status.items()},
                                 'unit_events': unit_events, 'boot_id': lambda: watch.boot_id,
                                 'uptime': lambda: watch.uptime, 'own_unit': 'pi-dashboard.service'})
    set_service(svc)
    try:
        yield SimpleNamespace(svc=svc, db=db, renames=renames, builtin=builtin, path=tmp_path, fake=FakeChannel,
                              watch=watch)
    finally:
        set_service(None)
