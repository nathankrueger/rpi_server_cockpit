"""The dashboard's own services when one is the user's (`"kind": "systemd-user"`):
every question and command goes to the user's systemd, and to nobody else's."""
import json
import os
import subprocess

import pytest

from utils import service_utils

WEB = {'id': 'web', 'service_name': 'webapp', 'kind': 'systemd-user', 'display_name': 'Web'}
GW = {'id': 'gw', 'service_name': 'gateway', 'display_name': 'Gateway'}


@pytest.fixture
def ran(monkeypatch):
    """What was run: [(argv, XDG_RUNTIME_DIR it was given)]."""
    calls = []

    def run(cmd, **kw):
        calls.append((cmd, (kw.get('env') or {}).get('XDG_RUNTIME_DIR')))
        return subprocess.CompletedProcess(cmd, 0, stdout='', stderr='')

    monkeypatch.delenv('XDG_RUNTIME_DIR', raising=False)      # as in the dashboard's own unit
    monkeypatch.setattr(service_utils, '_run', run)
    return calls


def test_the_users_systemd_is_asked_without_sudo_and_told_where_it_is(ran):
    here = f'/run/user/{os.getuid()}'
    assert service_utils.control_service('webapp', 'restart', user=True) == (True, '')
    service_utils.check_service_status('webapp', user=True)
    service_utils.get_service_details('webapp', user=True)
    assert ran == [(['systemctl', '--user', 'restart', 'webapp'], here),
                   (['systemctl', '--user', 'is-active', 'webapp'], here),
                   (['systemctl', '--user', 'status', '--no-pager', 'webapp'], here)]
    ran.clear()
    service_utils.control_service('gateway', 'stop')
    service_utils.get_service_details('gateway')
    assert ran == [(['sudo', 'systemctl', 'stop', 'gateway'], None),
                   (['systemctl', 'status', '--no-pager', 'gateway'], None)]


def test_a_login_sessions_own_runtime_dir_is_kept(ran, monkeypatch):
    monkeypatch.setenv('XDG_RUNTIME_DIR', '/run/elsewhere')
    service_utils.check_service_status('webapp', user=True)
    assert ran[0][1] == '/run/elsewhere'


def test_logs_come_from_the_right_journal(ran):
    service_utils.get_service_logs('webapp', user=True)
    service_utils.get_service_logs('gateway')
    assert ran[0][0][:3] == ['journalctl', '--user-unit', 'webapp']
    assert ran[1][0][:3] == ['journalctl', '-u', 'gateway']


@pytest.mark.parametrize('name, full', [('gateway', 'gateway.service'), ('gateway.service', 'gateway.service'),
                                        ('backup.timer', 'backup.timer'), ('my.app', 'my.app.service')])
def test_the_journal_is_asked_by_full_name(monkeypatch, name, full):
    """A journal field matches only the whole name: `UNIT=gateway` finds nothing."""
    asked = []

    def run(cmd, **kw):
        asked.append(cmd)
        field = 'USER_UNIT' if any(a.startswith('USER_UNIT=') for a in cmd) else 'UNIT'
        line = {'MESSAGE_ID': 'de5b426a63be47a7b6ac3eaac82e2f6f', field: full, 'JOB_TYPE': 'stop',
                '__REALTIME_TIMESTAMP': '1797375218061820'}
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(line) + '\n', stderr='')

    monkeypatch.setattr(service_utils, '_run', run)
    for user, match in ((False, ['_PID=1', f'UNIT={full}']),
                        (True, [f'_SYSTEMD_UNIT=user@{os.getuid()}.service', '_COMM=systemd', f'USER_UNIT={full}'])):
        events = service_utils.get_unit_events(name, user=user)
        assert [e['kind'] for e in events] == ['stopping']
        assert asked[-1][-len(match):] == match


def test_the_status_of_both_kinds_and_one_failing_alone(monkeypatch):
    import background.service_broadcaster as sb
    asked = []

    def info(names, user=False):
        asked.append((names, user))
        if user and broken:
            raise RuntimeError('Failed to connect to bus')
        return {n: {'running': True, 'state': 'active', 'by': 'user' if user else 'system'} for n in names}

    monkeypatch.setattr(sb, 'get_services_info', info)
    monkeypatch.setattr(sb, 'check_service_status', lambda name, user=False: not user)
    broken = False
    both = [GW, WEB, {'id': 'web2', 'service_name': 'webapp'}]      # one name, two units
    status = {**sb._unit_statuses(both, user=False), **sb._unit_statuses(both, user=True)}
    assert asked == [(['gateway', 'webapp'], False), (['webapp'], True)]
    assert {k: v['by'] for k, v in status.items()} == {'gw': 'system', 'web2': 'system', 'web': 'user'}
    broken = True
    assert sb._unit_statuses(both, user=False)['gw']['state'] == 'active'
    assert sb._unit_statuses(both, user=True) == {'web': {'running': False, 'memory_bytes': None}}


def test_no_user_units_no_question(ran):
    import background.service_broadcaster as sb
    assert sb._unit_statuses([], user=True) == {} and sb._unit_statuses([GW], user=True) == {}
    assert ran == []


def test_the_routes_ask_the_right_systemd(client, monkeypatch):
    import routes.services_api as api
    seen = []
    monkeypatch.setattr(api, 'get_service_config', lambda sid: {'web': WEB, 'gw': GW}.get(sid))
    monkeypatch.setattr(api, 'note_service_request', lambda *a: None)
    monkeypatch.setattr(api, 'control_service', lambda name, action, user=False, **kw: seen.append((action, name, user)) or (True, ''))
    monkeypatch.setattr(api, 'get_service_logs', lambda name, user=False, **kw: seen.append(('logs', name, user)) or 'x\n')
    monkeypatch.setattr(api, 'service_details', lambda name, user=False: seen.append(('details', name, user)) or 'about it')
    for sid in ('web', 'gw'):
        assert client.post(f'/api/control/{sid}', json={'action': 'restart'}).get_json()['success'] is True
        assert client.get(f'/api/service/{sid}/logs').get_json()['output'] == 'x\n'
        assert client.get(f'/api/service/details/{sid}').get_json() == {'success': True, 'output': 'about it', 'service': sid}
    assert seen == [(what, name, user) for name, user in (('webapp', True), ('gateway', False))
                    for what in ('restart', 'logs', 'details')]


def test_an_alert_reads_the_users_journal(notify_env):
    from tests.test_notify_services import T, crash_events, down, up
    env, asked = notify_env, []
    watcher = env.svc.services
    monkey = watcher._events

    def events(unit, since=None, this_boot=False, user=False):
        asked.append((unit, user))
        return monkey(unit, since, this_boot, user=user)

    watcher._events = events
    env.watch.services = [WEB, GW]
    env.watch.status = {'web': up(), 'gw': up()}
    env.svc.config.update(lambda raw: raw.update(services={'watch': ['web', 'gw'], 'hold': '30s'}))
    watcher.tick(T)
    env.watch.status = {'web': down('failed'), 'gw': down('failed')}
    env.watch.events = {'webapp': crash_events(T + 1), 'gateway': crash_events(T + 1)}
    sent = watcher.tick(T + 5) + watcher.tick(T + 40)
    assert sorted(n.title.split(' on ')[0] for n in sent) == ['Gateway', 'Web']
    assert set(asked) == {('webapp', True), ('gateway', False)}
