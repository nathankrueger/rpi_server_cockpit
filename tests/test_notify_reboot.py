"""
Reboot alerts (notify/host_state.py + notify/system.py): a new boot_id means
the host rebooted, classified from the previous boot's record as requested
(the Restart host button), clean (a normal shutdown, e.g. `sudo reboot`) or a
crash (no clean stop). Also the clock-sync wait, the pending report surviving
a dashboard that dies before notifying, the markers, the gunicorn on_exit hook
and the Restart host button's marker.
"""
import json
import runpy

import pytest

from notify import host_state

BOOT_A = 'aaaaaaaa-1111'
BOOT_B = 'bbbbbbbb-2222'
T = 1_800_000_000.0


@pytest.fixture
def host(notify_env, monkeypatch):
    """Fake /proc: a boot id and uptime the test controls; the clock synced."""
    env = notify_env
    env.boot = {'id': BOOT_A, 'uptime': 30.0, 'synced': True}
    monkeypatch.setattr(host_state, 'read_boot_id', lambda: env.boot['id'])
    monkeypatch.setattr(host_state, 'read_uptime', lambda: env.boot['uptime'])
    monkeypatch.setattr(host_state, 'clock_synced', lambda: env.boot['synced'])
    env.hs_path = str(env.path / 'host_state.json')
    env.svc.config.update(lambda raw: raw.update(channels=[{'id': 'p', 'type': 'fake', 'name': 'P', 'target': 'x'}]))
    return env


def record(env):
    return json.loads(open(env.hs_path).read())


def write(env, **rec):
    open(env.hs_path, 'w').write(json.dumps(rec))


def sent(env):
    return [e for e in env.svc.state.history() if e['source'] == 'system']


def test_first_run_and_webserver_restarts_are_silent(host):
    mon = host.svc.system
    assert mon.startup() is None
    assert record(host)['boot_id'] == BOOT_A
    host_state.mark_clean_stop(host.hs_path)          # a webserver restart: clean stop...
    assert record(host)['clean_stop_at']
    assert mon.startup() is None                       # ...same boot: nothing to say
    assert record(host)['clean_stop_at'] is None       # and it's running again
    assert sent(host) == []


def test_crash_is_reported_with_high_priority(host):
    write(host, boot_id=BOOT_A, booted_at=T - 5 * 86400, alive_at=T)
    host.boot.update(id=BOOT_B, uptime=50.0)
    host.svc.system.now = lambda: T + 150
    host.svc.system.startup()
    entry, = sent(host)
    assert entry['title'].endswith('rebooted unexpectedly') and entry['priority'] == 'high'
    assert "didn't shut down cleanly" in entry['message']
    assert 'down 1 min' in entry['message'] and 'It had been up 5d.' in entry['message']
    rec = record(host)
    assert rec['boot_id'] == BOOT_B and rec['booted_at'] == T + 100 and 'pending_reboot' not in rec
    assert rec['last_reboot']['how'] == 'crash'


def test_clean_reboot_not_from_the_dashboard(host):
    write(host, boot_id=BOOT_A, booted_at=T - 3600, alive_at=T - 30, clean_stop_at=T)
    host.boot['id'] = BOOT_B
    host.svc.system.startup()
    entry, = sent(host)
    assert entry['title'].endswith('rebooted') and entry['priority'] == 'default'
    assert entry['message'].startswith('Clean shutdown at') and 'not from the dashboard' in entry['message']
    assert record(host)['last_reboot']['how'] == 'clean'


def test_reboot_from_the_button_is_silent_unless_asked(host):
    write(host, boot_id=BOOT_A, booted_at=T - 3600, alive_at=T - 20, reboot_requested_at=T - 10, clean_stop_at=T)
    host.boot['id'] = BOOT_B
    host.svc.system.startup()
    assert sent(host) == [] and record(host)['last_reboot']['how'] == 'requested'

    host.svc.config.update(lambda raw: raw.update(system={'notify_dashboard_reboot': True}))
    write(host, boot_id=BOOT_B, booted_at=T, alive_at=T + 100, reboot_requested_at=T + 90, clean_stop_at=T + 100)
    host.boot['id'] = 'cccc'
    host.svc.system.startup()
    entry, = sent(host)
    assert entry['title'].endswith('is back online') and entry['priority'] == 'low'


def test_an_old_button_press_does_not_excuse_a_later_crash(host):
    # Restart host was pressed, the reboot never happened, and two days later it crashed
    write(host, boot_id=BOOT_A, booted_at=T - 5 * 86400, alive_at=T, reboot_requested_at=T - 2 * 86400)
    host.boot['id'] = BOOT_B
    host.svc.system.startup()
    assert sent(host)[0]['title'].endswith('rebooted unexpectedly')


def test_reboot_alerts_can_be_turned_off(host):
    host.svc.config.update(lambda raw: raw.update(system={'reboot_alert': False}))
    write(host, boot_id=BOOT_A, booted_at=T - 3600, alive_at=T)
    host.boot['id'] = BOOT_B
    host.svc.system.startup()
    assert sent(host) == [] and record(host)['last_reboot']['how'] == 'crash'


def test_a_report_survives_a_dashboard_that_dies_before_notifying(host):
    write(host, boot_id=BOOT_A, booted_at=T - 3600, alive_at=T)
    host.boot['id'] = BOOT_B
    host_state.begin_boot(host.hs_path)               # ...and then the dashboard died
    assert record(host)['pending_reboot']['how'] == 'crash'
    host.svc.system.startup()                          # same boot, next start
    assert len(sent(host)) == 1 and 'pending_reboot' not in record(host)
    host.svc.system.startup()
    assert len(sent(host)) == 1                        # once


def test_waits_for_the_clock_only_early_in_a_boot(host):
    mon = host.svc.system
    clock = {'t': T}
    sleeps = []
    mon.now = lambda: clock['t']

    def sleep(s):
        sleeps.append(s)
        clock['t'] += s
    mon.sleep = sleep
    host.boot.update(synced=False, uptime=40.0)
    mon.wait_for_clock()
    assert sum(sleeps) >= 180 and sum(sleeps) <= 190      # gave up after CLOCK_WAIT_S
    sleeps.clear()
    host.boot.update(synced=False, uptime=3600.0)
    mon.wait_for_clock()
    assert sleeps == []                                    # long past boot: don't wait
    host.boot.update(synced=True, uptime=40.0)
    mon.wait_for_clock()
    assert sleeps == []


def test_markers_only_touch_this_boots_record(host):
    write(host, boot_id=BOOT_A, alive_at=T)
    assert host_state.heartbeat(T + 60, host.hs_path) and record(host)['alive_at'] == T + 60
    assert host_state.mark_reboot_requested(host.hs_path) and record(host)['reboot_requested_at'] > 0
    host.boot['id'] = BOOT_B
    assert not host_state.heartbeat(T + 120, host.hs_path)
    assert not host_state.mark_clean_stop(host.hs_path)
    assert record(host)['alive_at'] == T + 60
    assert not host_state.heartbeat(path=str(host.path / 'missing.json'))   # no file: no-op, no error


def test_gunicorn_on_exit_marks_a_clean_stop(host, monkeypatch):
    calls = []
    monkeypatch.setattr(host_state, 'mark_clean_stop', lambda *a: calls.append(a))
    conf = runpy.run_path(str(host_state.REPO + '/gunicorn.conf.py'))
    conf['on_exit'](server=None)
    assert calls == [()]
    assert conf['graceful_timeout'] == 3


def test_restart_host_button_records_the_request(monkeypatch):
    from utils import server_control as sc
    marks, spawned = [], []
    monkeypatch.setattr(host_state, 'mark_reboot_requested', lambda *a: marks.append(a))
    monkeypatch.setattr(sc, '_spawn_later', lambda cmd: spawned.append(cmd))
    sc.schedule_reboot()
    assert marks == [()] and spawned == [['sudo', '-n', '/sbin/reboot']]
    # a failure to record never blocks the reboot
    monkeypatch.setattr(host_state, 'mark_reboot_requested', lambda *a: 1 / 0)
    sc.schedule_reboot()
    assert len(spawned) == 2
