"""
Service alerts (notify/services.py): a watched service that goes down or is
restarted without anyone asking is reported; one stopped or restarted on
request (the dashboard's buttons, or systemctl anywhere, as the journal
records) is not. Also the dashboard reporting its own unexpected restart when
it's back (notify/host_state.py classify_restart + notify/system.py), the
journal parsing, crash-loop coalescing, persistence across dashboard restarts
and reboots.

Runs against the fake systemd in conftest's notify_env (`env.watch`).
"""
import json

import pytest

from notify import host_state
from notify.services import (BOOT_SETTLE_S, CRASH_QUIET_S, DASHBOARD, ServiceWatcher, describe,
                             restart_gap, stop_requested)
from notify.store import StoreError, validate_services
from utils.service_utils import parse_unit_events

T = 1_800_000_000.0


def up(restarts=0, since=T - 3600):
    return {'running': True, 'state': 'active', 'substate': 'running', 'restarts': restarts, 'since': since}


def down(state='failed', substate=None, restarts=0):
    return {'running': False, 'state': state, 'substate': substate or ('failed' if state == 'failed' else 'dead'),
            'restarts': restarts, 'since': None}


def ev(kind, at, **kw):
    return {'at': at, 'kind': kind, 'job': kw.get('job'), 'result': kw.get('result'),
            'exit_code': kw.get('code'), 'exit_status': kw.get('status'), 'n_restarts': kw.get('n')}


def crash_events(at, code='exited', status='1', result='exit-code'):
    return [ev('exited', at, code=code, status=status), ev('failed', at, result=result)]


@pytest.fixture
def w(notify_env):
    env = notify_env
    env.watch.services = [
        {'id': 'gateway', 'service_name': 'gateway', 'display_name': 'Gateway'},
        {'id': 'smbd', 'service_name': 'smbd', 'display_name': 'Samba'},
        {'id': 'me', 'service_name': 'pi-dashboard.service', 'display_name': 'Dashboard'},
    ]
    env.watch.status = {'gateway': up(), 'smbd': up()}
    env.svc.config.update(lambda raw: raw.update(
        channels=[{'id': 'p', 'type': 'fake', 'name': 'P', 'target': 'x'}],
        services={'watch': ['gateway', 'smbd', 'me'], 'hold': '30s'}))
    env.w = env.svc.services
    env.host = env.w.host
    return env


def titles(sent):
    return [n.title for n in sent]


def unit_state(env, sid):
    return env.svc.state.service_states()['units'][sid]


# ---------------------------------------------------------------- asked for: silent
def test_first_sight_is_the_baseline(w):
    w.watch.status['smbd'] = down('inactive')
    assert w.w.tick(T) == []
    assert unit_state(w, 'gateway')['up'] is True and unit_state(w, 'smbd')['up'] is False
    assert w.w.tick(T + 60) == []                     # down from the start: nothing to say


def test_a_stop_someone_asked_for_is_silent(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('inactive')
    w.watch.events['gateway'] = [ev('stopping', T + 2, job='stop'), ev('deactivated', T + 3),
                                 ev('stopped', T + 3, job='stop')]
    assert w.w.tick(T + 5) == []
    assert w.w.tick(T + 40) == []                     # judged: a stop job → asked for
    assert unit_state(w, 'gateway')['down']['expected'] is True
    assert w.w.tick(T + 3600) == []                   # and it stays that way
    w.watch.status['gateway'] = up(since=T + 4000)
    assert w.w.tick(T + 4000) == []                   # started again: no "running again" for a planned stop
    assert unit_state(w, 'gateway')['down'] is None


def test_the_dashboards_own_stop_counts_even_without_the_journal(w):
    w.watch.journal = False
    w.w.tick(T)
    w.svc.services.note_request('gateway', 'stop', now=T + 1)
    w.watch.status['gateway'] = down('inactive')
    w.watch.status['smbd'] = down('inactive')
    sent = w.w.tick(T + 5) + w.w.tick(T + 40)
    # gateway was stopped here; smbd wasn't, and without the journal that's all we know
    assert titles(sent) == [f'Samba on {w.host} is down']
    assert sent[0].message.endswith("It wasn't stopped from the dashboard.")


def test_a_short_outage_is_not_reported(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('inactive')
    assert w.w.tick(T + 5) == []
    w.watch.status['gateway'] = up(since=T + 15)
    assert w.w.tick(T + 15) == [] and w.w.tick(T + 60) == []


def test_starting_or_stopping_isnt_judged_until_it_settles(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('deactivating', 'stop-sigterm')
    w.w.tick(T + 5)
    assert w.w.tick(T + 80) == []                     # still stopping: systemd will settle it
    w.watch.status['gateway'] = down('failed')
    w.watch.events['gateway'] = crash_events(T + 85, code='killed', status='9', result='timeout')
    sent = w.w.tick(T + 90)
    assert titles(sent) == [f'Gateway on {w.host} is down'] and 'timed out' in sent[0].message


# ---------------------------------------------------------------- unexpected: reported
def test_an_unexpected_failure_is_reported_after_hold_then_recovers(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('failed')
    w.watch.events['gateway'] = crash_events(T + 3)
    assert w.w.tick(T + 5) == []
    assert w.w.tick(T + 30) == []                     # held: down at T+5, hold 30s
    n, = w.w.tick(T + 36)
    assert n.title == f'Gateway on {w.host} is down'
    assert n.message.startswith('It exited with status 1 at ') and 'Nobody stopped it, here or with systemctl.' in n.message
    assert (n.priority, n.severity, n.source, n.key) == ('high', 'critical', 'service', 'service:gateway')
    assert w.w.tick(T + 600) == []                    # repeat "0": once
    w.watch.status['gateway'] = up(since=T + 900)
    r, = w.w.tick(T + 905)
    assert r.title == f'Gateway on {w.host} is running again' and r.severity == 'ok' and r.priority == 'default'
    assert 'after 15 min down.' in r.message
    hist = w.svc.state.history()
    assert [e['source'] for e in hist] == ['service', 'service']
    assert unit_state(w, 'gateway')['last_event']['kind'] == 'recovered'


def test_running_again_can_be_turned_off(w):
    w.svc.config.update(lambda raw: raw['services'].update(notify_recovered=False))
    w.w.tick(T)
    w.watch.status['gateway'] = down('failed')
    w.w.tick(T + 5)
    assert len(w.w.tick(T + 40)) == 1
    w.watch.status['gateway'] = up()
    assert w.w.tick(T + 100) == []


def test_a_restart_that_leaves_it_failed_is_unexpected(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('failed')
    w.watch.events['gateway'] = [ev('stopping', T + 1, job='stop'), ev('stopped', T + 2, job='restart'),
                                 ev('started', T + 2, job='start')] + crash_events(T + 3, status='2')
    w.w.tick(T + 5)
    n, = w.w.tick(T + 40)
    assert 'exited with status 2' in n.message


def test_waiting_to_be_restarted_counts_as_down(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('activating', 'auto-restart')
    w.watch.events['gateway'] = crash_events(T + 2) + [ev('restart_scheduled', T + 2, n=1)]
    w.w.tick(T + 5)
    n, = w.w.tick(T + 40)
    assert 'systemd is trying to restart it.' in n.message


def test_reminders_while_down(w):
    w.svc.config.update(lambda raw: raw['services'].update(repeat='1h'))
    w.w.tick(T)
    w.watch.status['gateway'] = down('failed')
    w.watch.events['gateway'] = crash_events(T + 3)
    w.w.tick(T + 5)
    assert len(w.w.tick(T + 40)) == 1
    assert w.w.tick(T + 1800) == []
    n, = w.w.tick(T + 40 + 3600)
    assert n.title == f'Still down: Gateway on {w.host}' and n.message == 'Down for 1h (it exited with status 1).'
    assert w.w.tick(T + 40 + 5400) == []


# ---------------------------------------------------------------- systemd restarted it
def test_systemd_restarting_it_is_reported_once_then_summed_up(w):
    w.w.tick(T)
    w.watch.events['gateway'] = crash_events(T + 2, code='killed', status='9', result='signal') + [
        ev('restart_scheduled', T + 7, n=1), ev('stopped', T + 7, job='restart'), ev('started', T + 7, job='start')]
    w.watch.status['gateway'] = up(restarts=1, since=T + 7)   # never seen down: the poll missed it
    n, = w.w.tick(T + 10)
    assert n.title == f'Gateway on {w.host} restarted unexpectedly'
    assert n.message.startswith('It was killed by SIGKILL at ') and n.message.endswith('; systemd started it again 5 s later.')
    assert (n.priority, n.severity) == ('default', 'warning')
    # a crash loop: counted, not sent
    for i, t in enumerate(range(20, 600, 60)):
        w.watch.status['gateway'] = up(restarts=2 + i)
        assert w.w.tick(T + t) == []
    count = unit_state(w, 'gateway')['restarts'] - 1
    w.watch.events['gateway'] += crash_events(T + 590, status='3')
    s, = w.w.tick(T + 10 + CRASH_QUIET_S)
    assert s.title == n.title
    assert s.message.startswith(f'It restarted {count} more times since ') and s.message.endswith('Last time it exited with status 3.')
    # then quiet again
    assert w.w.tick(T + 10 + 2 * CRASH_QUIET_S) == []
    assert unit_state(w, 'gateway')['crash'] is None


def test_restarts_during_a_reported_outage_are_folded_into_it(w):
    w.w.tick(T)
    w.watch.status['gateway'] = down('failed')
    w.w.tick(T + 5)
    assert len(w.w.tick(T + 40)) == 1
    w.watch.status['gateway'] = down('activating', 'auto-restart', restarts=3)
    assert w.w.tick(T + 60) == []
    w.watch.status['gateway'] = up(restarts=4)
    r, = w.w.tick(T + 120)
    assert r.message.endswith('systemd restarted it 4 times meanwhile.')


def test_a_manual_reset_of_the_counter_isnt_a_crash(w):
    w.watch.status['gateway'] = up(restarts=5)
    w.w.tick(T)
    w.watch.status['gateway'] = up(restarts=0)
    assert w.w.tick(T + 5) == []
    w.watch.status['gateway'] = up(restarts=1)
    assert len(w.w.tick(T + 10)) == 1


# ---------------------------------------------------------------- persistence
def test_what_happened_while_the_dashboard_was_away_is_reported(w):
    w.watch.status['smbd'] = up(restarts=2)
    w.w.tick(T)
    # the dashboard restarts; meanwhile gateway died and smbd was restarted by systemd
    fresh = ServiceWatcher(w.svc, services=lambda: w.watch.services, status=lambda: dict(w.watch.status),
                           unit_events=lambda unit, since=None, this_boot=False, user=False: [dict(e) for e in w.watch.events.get(unit, [])],
                           boot_id=lambda: w.watch.boot_id, uptime=lambda: w.watch.uptime, own_unit='pi-dashboard.service')
    w.watch.status['gateway'] = down('failed')
    w.watch.events['gateway'] = crash_events(T + 100)
    w.watch.status['smbd'] = up(restarts=3)
    first = fresh.tick(T + 300)
    assert titles(first) == [f'Samba on {w.host} restarted unexpectedly']
    n, = fresh.tick(T + 340)
    assert n.title == f'Gateway on {w.host} is down' and 'exited with status 1' in n.message


def test_after_a_reboot_what_was_running_must_come_back(w):
    w.watch.status['smbd'] = down('inactive')
    w.w.tick(T)                                        # gateway up, smbd stopped
    boot = T + 1000
    w.watch.boot_id, w.watch.uptime = 'boot-b', 20.0
    w.watch.status['gateway'] = down('inactive', restarts=0)
    w.watch.events['gateway'] = []
    assert w.w.tick(boot + 20) == []
    assert w.w.tick(boot + BOOT_SETTLE_S - 1) == []    # units get BOOT_SETTLE_S from boot
    n, = w.w.tick(boot + BOOT_SETTLE_S)
    assert n.message == f"It was running before {w.host} rebooted and hasn't come back."
    assert w.svc.state.service_states()['boot_id'] == 'boot-b'
    w.watch.status['gateway'] = up(since=boot + 400)
    assert titles(w.w.tick(boot + 400)) == [f'Gateway on {w.host} is running again']


def test_unwatching_forgets_and_the_dashboards_own_unit_is_never_watched_here(w):
    w.w.tick(T)
    units = w.svc.state.service_states()['units']
    assert set(units) == {'gateway', 'smbd'}            # 'me' is pi-dashboard.service: see the self-check
    w.svc.config.update(lambda raw: raw['services'].update(watch=['smbd']))
    w.watch.status['gateway'] = down('failed')
    w.w.tick(T + 5)
    assert w.w.tick(T + 100) == []
    assert set(w.svc.state.service_states()['units']) == {'smbd'}


def test_the_view_lists_the_dashboard_first(w):
    w.w.tick(T)
    v = w.w.view()
    assert v['settings']['hold'] == '30s' and 'hold_s' not in v['settings']
    assert [s['id'] for s in v['services']] == [DASHBOARD, 'gateway', 'smbd']
    assert v['services'][0]['unit'] == 'pi-dashboard.service' and v['services'][0]['watched'] is True
    assert v['services'][1]['watched'] is True and v['services'][1]['running'] is True


# ---------------------------------------------------------------- the dashboard itself
@pytest.fixture
def dash(w, monkeypatch):
    w.hs_path = str(w.path / 'host_state.json')
    monkeypatch.setattr(host_state, 'read_boot_id', lambda: 'boot-a')
    monkeypatch.setattr(host_state, 'read_uptime', lambda: 5000.0)
    w.identity = [4242, 100]
    monkeypatch.setattr(host_state, 'process_identity', lambda: tuple(w.identity))
    w.svc.system.now = lambda: T + 400
    return w


def write(env, **rec):
    open(env.hs_path, 'w').write(json.dumps({'boot_id': 'boot-a', 'booted_at': T - 86400, **rec}))


def dash_sent(env):
    return [e for e in env.svc.state.history() if e['key'] == f'service:{DASHBOARD}']


def test_classify_restart():
    seen = {'alive_at': T, 'started_at': T - 50, 'master_pid': 100}
    assert host_state.classify_restart(None) is None
    assert host_state.classify_restart({'clean_stop_at': T}) is None          # never ran
    assert host_state.classify_restart({**seen, 'clean_stop_at': T + 1}, 100)['how'] == 'clean'
    assert host_state.classify_restart({**seen, 'restart_requested_at': T - 5}, 100)['how'] == 'requested'
    assert host_state.classify_restart({**seen, 'restart_requested_at': T - 3600}, 100)['how'] == 'worker'
    assert host_state.classify_restart(seen, 100) == {'how': 'worker', 'last_seen': T, 'prev_started_at': T - 50}
    assert host_state.classify_restart(seen, 200)['how'] == 'process'
    assert host_state.classify_restart(seen, None)['how'] == 'process'       # not under gunicorn


def test_a_clean_restart_is_silent(dash):
    write(dash, alive_at=T, clean_stop_at=T + 2, master_pid=99)
    dash.svc.system.startup()
    assert dash_sent(dash) == []
    rec = json.loads(open(dash.hs_path).read())
    assert (rec['pid'], rec['master_pid'], rec['clean_stop_at']) == (4242, 100, None)


def test_gunicorn_replacing_its_worker_is_reported(dash):
    write(dash, alive_at=T, master_pid=100, pid=4000)
    dash.svc.system.startup()
    e, = dash_sent(dash)
    assert e['title'] == f'Dashboard on {dash.host} restarted unexpectedly'
    assert e['message'].startswith('Its worker process stopped without a clean shutdown and gunicorn started a new one.')
    assert 'Last heard from at' in e['message'] and e['source'] == 'service' and e['severity'] == 'warning'
    assert dash.svc.system.last_restart['how'] == 'worker'


def test_the_service_going_away_is_reported_with_systemds_reason(dash):
    write(dash, alive_at=T, master_pid=99)
    dash.watch.events['pi-dashboard.service'] = crash_events(T + 30, code='killed', status='9', result='signal') + [
        ev('restart_scheduled', T + 35, n=1), ev('started', T + 35)]
    dash.svc.system.startup()
    e, = dash_sent(dash)
    assert e['message'].startswith('It stopped without a clean shutdown (it was killed by SIGKILL) and was started again.')


@pytest.mark.parametrize('end', [
    [ev('stopping', T + 30, job='stop')] + crash_events(T + 120, 'killed', '9', 'timeout'),   # systemctl stop, then a kill
    [ev('stopping', T + 30, job='stop')] + crash_events(T + 120, 'killed', '9', 'timeout')    # systemctl restart, same
    + [ev('stopped', T + 120, job='restart'), ev('started', T + 121, job='start')],
])
def test_a_stop_that_was_asked_for_but_not_clean_is_silent(dash, end):
    write(dash, alive_at=T, master_pid=99)
    dash.watch.events['pi-dashboard.service'] = end
    dash.svc.system.startup()
    assert dash_sent(dash) == []


def test_restart_buttons_mark_the_request_and_the_mark_is_used_once(dash):
    write(dash, alive_at=T, master_pid=99)
    assert host_state.mark_restart_requested(dash.hs_path)
    assert json.loads(open(dash.hs_path).read())['restart_requested_at']
    write(dash, alive_at=T, master_pid=99, restart_requested_at=T - 2)
    dash.svc.system.startup()
    assert dash_sent(dash) == [] and dash.svc.system.last_restart['how'] == 'requested'
    assert 'restart_requested_at' not in json.loads(open(dash.hs_path).read())
    dash.identity = [5000, 100]                        # next run: same master, no clean stop, no request
    dash.svc.system.startup()
    assert len(dash_sent(dash)) == 1


def test_dashboard_restarts_can_be_turned_off(dash):
    dash.svc.config.update(lambda raw: raw['services'].update(dashboard=False))
    write(dash, alive_at=T, master_pid=100)
    dash.svc.system.startup()
    assert dash_sent(dash) == []


def test_a_dashboard_crash_loop_is_summed_up(dash):
    write(dash, alive_at=T, master_pid=100)
    dash.svc.system.startup()
    for i in range(3):                                 # three more unclean restarts within the quiet period
        dash.identity = [5000 + i, 100]
        dash.svc.system.startup()
    assert len(dash_sent(dash)) == 1
    dash.svc.services.tick(T + 400 + CRASH_QUIET_S)
    first, summary = dash_sent(dash)
    assert summary['message'].startswith('It restarted 3 more times since ')


def test_only_the_gunicorn_master_marks_a_clean_stop(monkeypatch):
    monkeypatch.delenv('SERVER_SOFTWARE', raising=False)
    assert host_state.is_gunicorn_worker() is False
    assert host_state.process_identity()[1] is None
    monkeypatch.setenv('SERVER_SOFTWARE', 'gunicorn/24.1.1')
    assert host_state.is_gunicorn_worker() is True


# ---------------------------------------------------------------- journal and wording
JOURNAL = '\n'.join(json.dumps(d) for d in [
    {'__REALTIME_TIMESTAMP': '1800000002000000', 'MESSAGE_ID': '98e322203f7a4ed290d09fe03c09fe15', 'UNIT': 'gateway.service',
     'EXIT_CODE': 'dumped', 'EXIT_STATUS': '11'},
    {'__REALTIME_TIMESTAMP': '1800000002000100', 'MESSAGE_ID': 'd9b373ed55a64feb8242e02dbe79a49c', 'UNIT': 'gateway.service',
     'UNIT_RESULT': 'core-dump'},
    {'__REALTIME_TIMESTAMP': '1800000007000000', 'MESSAGE_ID': '5eb03494b6584870a536b337290809b3', 'UNIT': 'gateway.service',
     'N_RESTARTS': '1'},
    {'__REALTIME_TIMESTAMP': '1800000007000100', 'MESSAGE_ID': '9d1aaa27d60140bd96365438aad20286', 'UNIT': 'gateway.service',
     'JOB_TYPE': 'restart'},
    {'__REALTIME_TIMESTAMP': '1800000007000200', 'MESSAGE_ID': '39f53479d3a045ac8e11786248231fbf', 'UNIT': 'gateway.service',
     'JOB_TYPE': 'start'},
    {'__REALTIME_TIMESTAMP': '1800000008000000', 'MESSAGE_ID': '39f53479d3a045ac8e11786248231fbf', 'UNIT': 'other.service'},
    {'__REALTIME_TIMESTAMP': '1800000009000000', 'MESSAGE_ID': 'ffffffffffffffffffffffffffffffff', 'UNIT': 'gateway.service'},
]) + '\nnot json\n'


def test_parse_unit_events_reads_systemds_own_messages():
    evs = parse_unit_events(JOURNAL, 'gateway.service')
    assert [e['kind'] for e in evs] == ['exited', 'failed', 'restart_scheduled', 'stopped', 'started']
    assert evs[0]['at'] == 1_800_000_002.0 and evs[0]['exit_code'] == 'dumped' and evs[2]['n_restarts'] == 1
    assert describe(evs) == ('crashed with SIGSEGV', 1_800_000_002.0)
    assert restart_gap(evs) == pytest.approx(5.0001)
    assert stop_requested(evs) is False


def test_describe_and_stop_requested():
    assert describe([]) == (None, None)
    assert describe(crash_events(T, result='oom-kill', code='killed', status='9'))[0] == 'was killed for running out of memory'
    assert describe([ev('failed', T, result='something-new')])[0] == 'failed (something-new)'
    assert stop_requested([ev('stopping', T, job='stop')]) is True
    assert stop_requested([ev('stopped', T, job='stop')]) is True
    assert stop_requested([ev('stopping', T, job='stop'), ev('started', T + 1)]) is False
    assert stop_requested([ev('stopping', T, job='stop'), ev('stopped', T + 1, job='restart')]) is False
    assert stop_requested(None) is False


def test_validate_services():
    v = validate_services({})
    assert v['watch'] == [] and v['dashboard'] is True and v['hold_s'] == 30 and v['repeat_s'] == 0
    assert validate_services({'watch': ['a', 'a', 'b'], 'hold': '2m', 'repeat': '1h'})['watch'] == ['a', 'b']
    for bad, msg in (({'watch': 'a'}, 'list'), ({'watch': [1]}, 'list'), ({'dashboard': 'yes'}, 'true or false'),
                     ({'priority': 'loud'}, 'one of'), ({'hold': '2h'}, 'at most 1h'), ({'repeat': '1m'}, 'at least 5m'),
                     ({'hold': 'soon'}, 'not a duration')):
        with pytest.raises(StoreError, match=msg):
            validate_services(bad)


def test_a_broken_services_section_is_reported_and_defaults_apply(notify_env):
    notify_env.svc.config.update(lambda raw: raw.update(services={'hold': 'x'}))
    cfg = notify_env.svc.config.get()
    assert cfg['services']['hold'] == '30s' and any('services.hold' in e for e in cfg['errors'])
