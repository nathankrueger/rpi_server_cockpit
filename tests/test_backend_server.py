"""Server controls (routes/server_api.py, utils/server_control.py): restart,
update (git pull --ff-only) + restart, host reboot."""
import subprocess

import pytest


@pytest.fixture
def sc(monkeypatch):
    from utils import server_control
    calls = []
    monkeypatch.setattr(server_control, 'schedule_restart', lambda: calls.append('restart'))
    monkeypatch.setattr(server_control, 'schedule_reboot', lambda: calls.append('reboot'))
    server_control.calls = calls
    return server_control


def test_restart_schedules_after_responding(client, sc):
    r = client.post('/api/server/restart', json={})
    assert r.status_code == 200 and r.get_json()['restarting'] is True
    assert sc.calls == ['restart']


def test_update_pulls_then_restarts(client, sc, monkeypatch):
    monkeypatch.setattr(sc, 'pull_update', lambda: sc.calls.append('pull') or {'updated': True, 'commits': [1]})
    r = client.post('/api/server/restart', json={'update': True})
    assert r.status_code == 200 and r.get_json()['update']['updated'] is True
    assert sc.calls == ['pull', 'restart']


def test_failed_pull_does_not_restart(client, sc, monkeypatch):
    def boom():
        raise sc.ServerControlError('Not possible to fast-forward, aborting.')
    monkeypatch.setattr(sc, 'pull_update', boom)
    r = client.post('/api/server/restart', json={'update': True})
    assert r.status_code == 409 and 'fast-forward' in r.get_json()['error']
    assert sc.calls == []


@pytest.mark.parametrize('body', [None, {}, {'confirm': 'yes'}, {'confirm': True}])
def test_reboot_requires_explicit_confirmation(client, sc, body):
    r = client.post('/api/server/reboot', json=body) if body is not None else \
        client.post('/api/server/reboot', data='x', content_type='text/plain')
    assert r.status_code == 400
    assert sc.calls == []


def test_reboot_with_confirmation(client, sc):
    r = client.post('/api/server/reboot', json={'confirm': 'reboot'})
    assert r.status_code == 200 and r.get_json()['rebooting'] is True
    assert sc.calls == ['reboot']


def test_power_actions_are_cross_site_guarded(client, sc):
    for path, body in [('/api/server/restart', {}), ('/api/server/reboot', {'confirm': 'reboot'})]:
        assert client.post(path, json=body, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert sc.calls == []


def test_spawn_later_detaches_and_delays(monkeypatch):
    from utils import server_control
    seen = {}

    def fake_popen(argv, **kw):
        seen.update(argv=argv, kw=kw)

    monkeypatch.setattr(server_control.subprocess, 'Popen', fake_popen)
    server_control.schedule_reboot()
    assert seen['argv'][:2] == ['/bin/sh', '-c'] and 'sleep' in seen['argv'][2]
    assert seen['argv'][-3:] == ['sudo', '-n', '/sbin/reboot']
    assert seen['kw']['start_new_session'] is True
    server_control.schedule_restart()
    assert seen['argv'][-4:] == ['sudo', '-n', 'systemctl', 'restart', server_control.SERVICE_UNIT][-4:]


def _fake_git(monkeypatch, sc, responses):
    """responses: {first git arg(s) tuple-prefix: stdout}"""
    calls = []

    def git(*args, timeout=20):
        calls.append(args)
        for prefix, out in responses:
            if args[:len(prefix)] == prefix:
                return out() if callable(out) else out
        raise AssertionError(f'unexpected git {args}')

    monkeypatch.setattr(sc, '_git', git)
    return calls


def test_pull_update_reports_commits_and_reinstalls_requirements(monkeypatch, tmp_path):
    from utils import server_control as sc
    heads = iter(['aaaaaaa1', 'bbbbbbb2'])
    calls = _fake_git(monkeypatch, sc, [
        (('rev-parse', 'HEAD'), lambda: next(heads)),
        (('pull', '--ff-only'), 'Updating aaaaaaa..bbbbbbb\nFast-forward'),
        (('log',), 'bbbbbbb\t1700000000\tNate\tAdd thing'),
        (('diff', '--name-only'), 'requirements.txt\nservices/pi-dashboard.service\nstatic/app.js'),
    ])
    pip = tmp_path / 'pip'
    pip.write_text('')
    monkeypatch.setattr(sc, 'VENV_PIP', str(pip))
    ran = []
    monkeypatch.setattr(sc, '_run', lambda cmd, **kw: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0, '', ''))
    res = sc.pull_update()
    assert res['updated'] and res['from'] == 'aaaaaaa' and res['to'] == 'bbbbbbb'
    assert res['commits'] == [{'hash': 'bbbbbbb', 'time': 1700000000, 'author': 'Nate', 'subject': 'Add thing'}]
    assert res['requirements_installed'] and res['unit_changed'] and res['changed_files'] == 3
    assert ran and ran[0][1:3] == ['install', '-q']
    assert ('pull', '--ff-only') in calls


def test_pull_update_noop_when_up_to_date(monkeypatch):
    from utils import server_control as sc
    _fake_git(monkeypatch, sc, [(('rev-parse', 'HEAD'), 'samesame'), (('pull', '--ff-only'), 'Already up to date.')])
    res = sc.pull_update()
    assert res['updated'] is False and res['commits'] == []


def test_check_for_updates_lists_incoming(monkeypatch):
    from utils import server_control as sc
    _fake_git(monkeypatch, sc, [
        (('fetch',), ''),
        (('rev-list', '--left-right', '--count'), '2\t1'),
        (('log',), 'c1\t1700000000\tA\tOne\nc2\t1700000100\tB\tTwo'),
        (('status',), ''),
    ])
    res = sc.check_for_updates()
    assert res['behind'] == 2 and res['ahead'] == 1 and res['dirty'] is False
    assert [c['hash'] for c in res['incoming']] == ['c1', 'c2']


def test_server_info_route(client, monkeypatch):
    from utils import server_control as sc
    monkeypatch.setattr(sc, 'get_info', lambda: {'service_unit': 'u', 'git': {'branch': 'main'}})
    assert client.get('/api/server/info').get_json()['git']['branch'] == 'main'


# ------------------------------------------------- client scroll-jump reports

@pytest.fixture
def jump_log(monkeypatch):
    from routes import server_api
    monkeypatch.setattr(server_api, '_client_log_times', [])
    monkeypatch.setattr(server_api, '_client_log_recent', server_api.collections.deque(maxlen=server_api._CLIENT_LOG_KEEP))
    return server_api


def test_scroll_jump_report_is_logged(client, jump_log, caplog):
    with caplog.at_level('WARNING', logger='routes.server_api'):
        r = client.post('/api/client/scroll_jump', json={'page': '/monitor', 'dy': -248, 'resized': [{'el': '#x', 'dh': -248}]})
    assert r.status_code == 200 and r.get_json()['logged'] is True
    assert 'scroll-jump' in caplog.text and '"dy":-248' in caplog.text


@pytest.mark.parametrize('data,status', [('not json', 400), ('[1, 2]', 400), ('{"x": "' + 'a' * 40000 + '"}', 413)])
def test_scroll_jump_rejects_bad_reports(client, jump_log, data, status):
    r = client.post('/api/client/scroll_jump', data=data, content_type='application/json')
    assert r.status_code == status


def test_scroll_jump_reports_are_rate_limited(client, jump_log):
    logged = [client.post('/api/client/scroll_jump', json={'n': i}).get_json()['logged'] for i in range(25)]
    assert logged.count(True) == jump_log._CLIENT_LOG_PER_MIN and logged[-1] is False



def test_scroll_jump_reports_can_be_read_back(client, jump_log):
    """A machine whose journal you can't reach: its reports over HTTP."""
    assert client.get('/api/client/scroll_jumps').get_json() == {'reports': []}
    client.post('/api/client/scroll_jump', json={'page': '/', 'dy': -122})
    client.post('/api/client/scroll_jump', data='not json', content_type='application/json')
    client.post('/api/client/scroll_jump', json={'page': '/monitor', 'dy': -248})
    got = client.get('/api/client/scroll_jumps').get_json()['reports']
    assert [r['report'] for r in got] == [{'page': '/', 'dy': -122}, {'page': '/monitor', 'dy': -248}]
    assert all(r['at'] > 0 and 'from' in r for r in got)


def test_scroll_jump_read_back_keeps_only_the_latest(client, jump_log, monkeypatch):
    monkeypatch.setattr(jump_log, '_client_log_recent', jump_log.collections.deque(maxlen=3))
    for i in range(5):
        client.post('/api/client/scroll_jump', json={'n': i})
    assert [r['report']['n'] for r in client.get('/api/client/scroll_jumps').get_json()['reports']] == [2, 3, 4]


# ------------------------------------------------------ client load reports

@pytest.fixture
def load_log(monkeypatch):
    from routes import server_api
    monkeypatch.setattr(server_api, '_load_log_times', [])
    monkeypatch.setattr(server_api, '_load_log_recent', server_api.collections.deque(maxlen=server_api._CLIENT_LOG_KEEP))
    return server_api


def test_load_report_is_logged_and_read_back(client, load_log, caplog):
    """A phone's slow load, as it measured it, readable from here."""
    assert client.get('/api/client/load_reports').get_json() == {'reports': []}
    report = {'page': '/', 'standalone': True, 'nav': {'responseStart': 2210, 'responseEnd': 2290,
                                                       'domContentLoadedEventEnd': 2700, 'loadEventEnd': 2900},
              'paints': {'first-contentful-paint': 2750},
              'safeArea': {'standalone': True, 'guess': [62, 0, 34, 0], 'timeline': [],
                           'settled': {'t': 118, 'why': 'insets', 'insets': [62, 0, 34, 0]}}}
    with caplog.at_level('WARNING', logger='routes.server_api'):
        r = client.post('/api/client/load_report', json=report)
    assert r.status_code == 200 and r.get_json()['logged'] is True
    assert 'load-report' in caplog.text and 'standalone' in caplog.text and 'firstByte=2210' in caplog.text
    assert 'fcp=2750' in caplog.text and 'insets=guessed,62/0/34/0@118ms' in caplog.text
    got = client.get('/api/client/load_reports').get_json()['reports']
    assert [g['report'] for g in got] == [report] and got[0]['at'] > 0


@pytest.mark.parametrize('data,status', [('not json', 400), ('[1, 2]', 400), ('{"x": "' + 'a' * 40000 + '"}', 413)])
def test_load_report_rejects_bad_reports(client, load_log, data, status):
    assert client.post('/api/client/load_report', data=data, content_type='application/json').status_code == status


def test_load_reports_are_rate_limited(client, load_log):
    logged = [client.post('/api/client/load_report', json={'n': i}).get_json()['logged'] for i in range(25)]
    assert logged.count(True) == load_log._CLIENT_LOG_PER_MIN and logged[-1] is False
