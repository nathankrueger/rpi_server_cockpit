"""Remote machines with more than one address (`alt_hosts`): a Pi that is on the
LAN through a USB WiFi dongle (one address) or its onboard WiFi (another) is
online, and can be shut down, at whichever of them answers."""
import socket
import subprocess
import time
import types

import pytest

import utils.remote_machine_utils as rmu


@pytest.fixture(autouse=True)
def fresh_memory(monkeypatch):
    monkeypatch.setattr(rmu, '_last_answered', {})


@pytest.fixture
def listener():
    """A real TCP listener on 127.0.0.1 standing in for an SSH port. The same
    port on 127.0.0.2 (also loopback on Linux) has nothing listening, so a
    connect there is refused: an address the machine isn't on."""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(('127.0.0.1', 0))
    srv.listen(8)
    yield srv.getsockname()[1]
    srv.close()


# --- config -------------------------------------------------------------------

@pytest.mark.parametrize('cfg,expected', [
    ({'host': '192.168.1.113'}, ['192.168.1.113']),
    ({'host': '192.168.1.113', 'alt_hosts': ['192.168.1.112']}, ['192.168.1.113', '192.168.1.112']),
    ({'host': '192.168.1.113', 'alt_hosts': '192.168.1.112'}, ['192.168.1.113', '192.168.1.112']),
    ({'host': 'a', 'alt_hosts': ['a', ' b ', '', None, 'b']}, ['a', 'b']),
    ({'alt_hosts': ['192.168.1.112']}, ['192.168.1.112']),
    ({'host': None}, []),
    ({}, []),
])
def test_resolve_hosts(cfg, expected):
    assert rmu.resolve_hosts(cfg) == expected


# --- finding the address it answers at ----------------------------------------------

def test_online_at_the_alternate_when_the_preferred_address_is_gone(listener):
    """Real sockets: the dongle's address refuses, the onboard one answers."""
    cfg = {'id': 'pi', 'host': '127.0.0.2', 'alt_hosts': ['127.0.0.1'], 'ssh_port': listener}
    assert rmu.find_machine_host(cfg, retries=0) == '127.0.0.1'


def test_offline_only_when_no_address_answers(listener):
    cfg = {'id': 'pi', 'host': '127.0.0.2', 'alt_hosts': ['127.0.0.3'], 'ssh_port': listener}
    assert rmu.find_machine_host(cfg, retries=0) is None


def test_the_address_that_answered_is_tried_first_next_time(monkeypatch):
    up = {'192.168.1.112'}
    probes = []
    monkeypatch.setattr(rmu, 'check_machine_online',
                        lambda h, port=22, **k: probes.append(h) or h in up)
    cfg = {'id': 'pi', 'host': '192.168.1.113', 'alt_hosts': ['192.168.1.112']}

    assert rmu.find_machine_host(cfg) == '192.168.1.112'
    assert probes == ['192.168.1.113', '192.168.1.112']

    probes.clear()
    assert rmu.find_machine_host(cfg) == '192.168.1.112'
    assert probes == ['192.168.1.112'], 'steady state: one connect, no timeout on the missing address'

    # dongle plugged back in and onboard wifi dropped: falls over to it
    up = {'192.168.1.113'}
    probes.clear()
    assert rmu.find_machine_host(cfg) == '192.168.1.113'
    assert probes == ['192.168.1.112', '192.168.1.113']


def test_exclude_skips_an_address(monkeypatch):
    monkeypatch.setattr(rmu, 'check_machine_online', lambda h, port=22, **k: True)
    cfg = {'id': 'pi', 'host': 'a', 'alt_hosts': ['b']}
    assert rmu.find_machine_host(cfg) == 'a'
    assert rmu.find_machine_host(cfg, exclude=['a']) == 'b'
    assert rmu.find_machine_host(cfg, exclude=['a', 'b']) is None


def test_wait_for_offline_waits_for_every_address(monkeypatch):
    up = {'b'}
    monkeypatch.setattr(rmu, 'check_machine_online', lambda h, port=22, **k: h in up)
    monkeypatch.setattr(rmu.time, 'sleep', lambda s: up.clear())  # it goes down after one poll
    assert rmu.wait_for_offline(['a', 'b'], timeout=5) is True
    assert not up, 'returned while an address still answered'
    up.add('b')
    monkeypatch.setattr(rmu.time, 'sleep', lambda s: None)
    assert rmu.wait_for_offline(['a', 'b'], timeout=0.05) is False
    assert rmu.wait_for_offline('a', timeout=0.05) is True  # a bare host string still works


# --- ssh exit status -------------------------------------------------------------

@pytest.mark.parametrize('rc,stderr,ok', [
    (0, '', True),
    (255, 'Connection to 192.168.1.112 closed by remote host.', True),   # the shutdown drops it
    (255, 'client_loop: send disconnect: Broken pipe', True),
    (255, '', True),
    (255, 'ssh: connect to host 192.168.1.113 port 22: No route to host', False),
    (255, 'ssh: connect to host 192.168.1.113 port 22: Connection refused', False),
    (255, 'ssh: connect to host 192.168.1.113 port 22: Connection timed out', False),
    (255, 'ssh: Could not resolve hostname pi5ap.local: Name or service not known', False),
    (255, 'nkrueger@192.168.1.113: Permission denied (publickey,password).', False),
    (255, '@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\nHost key verification failed.', False),
    (1, 'sudo: a password is required', False),
])
def test_ssh_shutdown_tells_a_dropped_connection_from_one_that_never_happened(monkeypatch, rc, stderr, ok):
    monkeypatch.setattr(rmu, '_run', lambda cmd, **k: subprocess.CompletedProcess(cmd, rc, '', stderr))
    success, error = rmu.ssh_shutdown('192.168.1.113', 'me', 'sudo shutdown now')
    assert success is ok
    assert (error == '') is ok


# --- the stop sequence ------------------------------------------------------------

@pytest.fixture
def pi5ap(monkeypatch):
    import routes.remote_machines_api as api
    cfg = {'id': 'pi5ap', 'host': '192.168.1.113', 'alt_hosts': ['192.168.1.112'],
           'ssh_user': 'me', 'shutdown_command': 'sudo shutdown now', 'plug_ip': '10.0.0.10'}
    up = {'192.168.1.112'}
    ssh_calls, offline_waits, events = [], [], []
    ssh_result = {}
    monkeypatch.setattr(api, 'get_remote_machine_config', lambda mid: cfg if mid == 'pi5ap' else None)
    monkeypatch.setattr(rmu, 'check_machine_online', lambda h, port=22, **k: h in up)
    monkeypatch.setattr(api, 'ssh_shutdown', lambda host, *a, **k: (
        ssh_calls.append(host), ssh_result.get(host, (True, '')))[1])
    monkeypatch.setattr(api, 'wait_for_offline', lambda hosts, port, timeout: offline_waits.append(list(hosts)) or True)
    monkeypatch.setattr(api, 'wait_for_power_idle', lambda **k: True)
    monkeypatch.setattr(api, 'control_kasa_plug', lambda action, **k: (True, ''))
    monkeypatch.setattr(api, '_emit_progress', lambda mid, msg, state=None: events.append((msg, state)))
    monkeypatch.setattr(api, 'time', types.SimpleNamespace(sleep=lambda s: None, time=time.time))

    def wait_done():
        for _ in range(200):
            with api.remote_machine_ops_lock:
                if 'pi5ap' not in api.remote_machine_operations:
                    return
            time.sleep(0.01)
        raise AssertionError('operation never finished')

    return types.SimpleNamespace(api=api, up=up, ssh_calls=ssh_calls, ssh_result=ssh_result,
                                 offline_waits=offline_waits, events=events, wait_done=wait_done)


def test_stop_shuts_down_at_the_address_that_answers(client, pi5ap):
    """The dongle is elsewhere: pi5ap is only at .112. It used to SSH .113 only,
    read ssh's 'No route to host' (rc 255) as success, then wait out the power
    check while the Pi kept running."""
    r = client.post('/api/remote_machine/control/pi5ap', json={'action': 'stop'})
    assert r.status_code == 200
    pi5ap.wait_done()
    assert pi5ap.ssh_calls == ['192.168.1.112']
    assert pi5ap.offline_waits == [['192.168.1.113', '192.168.1.112']], 'off = gone from every address'
    assert ('SENDING SHUTDOWN TO 192.168.1.112...', None) in pi5ap.events
    assert pi5ap.events[-1] == ('OFFLINE', 'done')


def test_stop_tries_the_next_address_when_ssh_fails_at_one(client, pi5ap):
    """Both answer, but .113 isn't pi5ap any more (its lease went to another
    box): ssh refuses its host key, so the shutdown goes to .112."""
    pi5ap.up.add('192.168.1.113')
    pi5ap.ssh_result['192.168.1.113'] = (False, 'Host key verification failed.')
    client.post('/api/remote_machine/control/pi5ap', json={'action': 'stop'})
    pi5ap.wait_done()
    assert pi5ap.ssh_calls == ['192.168.1.113', '192.168.1.112']
    assert ('SSH FAILED — WAITING...', None) not in pi5ap.events


def test_stop_reports_ssh_failed_when_no_address_answers(client, pi5ap):
    pi5ap.up.clear()
    client.post('/api/remote_machine/control/pi5ap', json={'action': 'stop'})
    pi5ap.wait_done()
    assert pi5ap.ssh_calls == []
    assert ('SSH FAILED — WAITING...', None) in pi5ap.events


def test_details_name_the_address_it_answers_at(client, pi5ap):
    out = client.get('/api/remote_machine/details/pi5ap').get_json()['output']
    assert 'Host: 192.168.1.113:22' in out
    assert 'Alternate hosts: 192.168.1.112' in out
    assert 'Status: ONLINE at 192.168.1.112' in out
    pi5ap.up.clear()
    assert 'Status: OFFLINE' in client.get('/api/remote_machine/details/pi5ap').get_json()['output']


# --- the status poller --------------------------------------------------------------

class _OneRound(BaseException):
    """Ends the poller's endless loop after one round (its sleep is outside its
    `except Exception`)."""


def test_poller_reports_online_at_an_alternate_address(monkeypatch, listener):
    import background.service_broadcaster as sb
    machines = [
        {'id': 'pi5ap', 'host': '127.0.0.2', 'alt_hosts': ['127.0.0.1'], 'ssh_port': listener},
        {'id': 'gone', 'host': '127.0.0.2', 'alt_hosts': ['127.0.0.3'], 'ssh_port': listener},
        {'id': 'single', 'host': '127.0.0.1', 'ssh_port': listener},
        {'id': 'nohost'},
    ]
    monkeypatch.setattr(sb, 'get_all_remote_machines', lambda: machines)
    monkeypatch.setattr(sb, '_poll_wattage', lambda pool, ms: None)
    monkeypatch.setattr(sb, '_rm_status', {})
    monkeypatch.setattr(sb, 'get_socketio', lambda: None)
    sb.onlookers.look()

    def stop(s):
        raise _OneRound
    monkeypatch.setattr(sb, 'time', types.SimpleNamespace(sleep=stop, time=time.time, monotonic=time.monotonic))
    with pytest.raises(_OneRound):
        sb._remote_machine_poller()
    assert sb._rm_status == {'pi5ap': True, 'gone': False, 'single': True, 'nohost': False}
