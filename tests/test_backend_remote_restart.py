"""Remote machine restart: full stop sequence, a pause, then the start sequence;
never powers on a machine whose shutdown didn't complete."""
import time
import types

import pytest


@pytest.fixture
def machine(monkeypatch):
    import routes.remote_machines_api as api
    events, calls = [], []
    monkeypatch.setattr(api, 'get_remote_machine_config', lambda mid: {
        'id': mid, 'host': '10.0.0.9', 'ssh_user': 'me', 'plug_ip': '10.0.0.10'} if mid == 'pc' else None)
    monkeypatch.setattr(api, 'find_machine_host', lambda cfg, exclude=(), **k: cfg['host'])
    monkeypatch.setattr(api, 'ssh_shutdown', lambda *a, **k: (calls.append('ssh_shutdown'), (True, ''))[1])
    monkeypatch.setattr(api, 'wait_for_offline', lambda *a, **k: calls.append('wait_offline') or True)
    monkeypatch.setattr(api, 'control_kasa_plug', lambda action, **k: (calls.append(f'plug_{action}'), (True, ''))[1])
    monkeypatch.setattr(api, '_emit_progress', lambda mid, msg, state=None: events.append((msg, state)))
    # the route's own clock only (patching time.sleep globally would also no-op wait_done below)
    monkeypatch.setattr(api, 'time', types.SimpleNamespace(sleep=lambda s: calls.append(f'sleep_{s}'), time=time.time))
    monkeypatch.setattr(api, 'RESTART_OFF_WAIT_S', 5)

    def wait_done():
        for _ in range(200):
            with api.remote_machine_ops_lock:
                if 'pc' not in api.remote_machine_operations:
                    return
            time.sleep(0.01)
        raise AssertionError('operation never finished')

    return api, events, calls, wait_done


def test_restart_runs_stop_then_waits_then_starts(client, machine, monkeypatch):
    api, events, calls, wait_done = machine
    monkeypatch.setattr(api, 'wait_for_power_idle', lambda **k: calls.append('power_idle') or True)
    r = client.post('/api/remote_machine/control/pc', json={'action': 'restart'})
    assert r.status_code == 200
    wait_done()
    assert calls == ['ssh_shutdown', 'wait_offline', 'power_idle', 'plug_off',   # full off sequence
                     'sleep_5',                                                  # fully off: wait 5s
                     'plug_off', 'sleep_3', 'plug_on']                           # on sequence (power cycle)
    assert events[-1] == ('PLUG ON — BOOTING...', 'done')
    assert ('OFFLINE', None) in events, 'mid-restart OFFLINE is not the end of the operation'


def test_restart_never_powers_on_if_shutdown_did_not_finish(client, machine, monkeypatch):
    api, events, calls, wait_done = machine
    monkeypatch.setattr(api, 'wait_for_power_idle', lambda **k: False)  # still drawing power (update?)
    client.post('/api/remote_machine/control/pc', json={'action': 'restart'})
    wait_done()
    assert 'plug_on' not in calls and 'plug_off' not in calls
    assert events[-1] == ('STILL DRAWING POWER — PLUG LEFT ON', 'failed')


def test_stop_failure_is_signalled(client, machine, monkeypatch):
    api, events, calls, wait_done = machine
    monkeypatch.setattr(api, 'wait_for_power_idle', lambda **k: False)
    client.post('/api/remote_machine/control/pc', json={'action': 'stop'})
    wait_done()
    assert events[-1][1] == 'failed', 'the UI needs this to stop showing "pending"'


def test_stop_success_is_done(client, machine, monkeypatch):
    api, events, calls, wait_done = machine
    monkeypatch.setattr(api, 'wait_for_power_idle', lambda **k: True)
    client.post('/api/remote_machine/control/pc', json={'action': 'stop'})
    wait_done()
    assert events[-1] == ('OFFLINE', 'done')


def test_unknown_action_rejected(client, machine):
    assert client.post('/api/remote_machine/control/pc', json={'action': 'reboot'}).status_code == 400
