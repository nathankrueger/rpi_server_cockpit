"""
Watching remote machines (machines/): what the config may say, what the loops'
output means (recorded from a Pi, an AMD mini PC and a Windows PC in
tests/fixtures/machines/), a connection's whole life with a scripted session,
only while somebody is looking (utils/onlookers.py), what's asked of a machine then,
the real Linux loop on this machine, and starting / stopping / reading a
service through the routes.
"""
import json
import pathlib
import re
import shutil
import subprocess
import threading
import time
from types import SimpleNamespace

import pytest

from machines import parse, scripts, service, watcher
from machines.config import is_watched, services_of
from machines.watcher import RESTING
from utils.network_utils import get_primary_interface
from utils.onlookers import LEASE_S, Onlookers
from utils.remote_shell import Session, ssh_command

FIXTURES = pathlib.Path(__file__).parent / 'fixtures' / 'machines'
GB = 1024 ** 3

PI = {'id': 'pi', 'host': '10.0.0.5', 'ssh_user': 'me', 'services': [
    {'id': 'web', 'name': 'pycatalog_webapp', 'kind': 'systemd-user', 'display_name': 'PyCatalog', 'link_url': 'http://{host}:8000'},
    {'id': 'tailscale', 'name': 'tailscaled'}]}
AMD = {'id': 'amd', 'host': '10.0.0.6', 'ssh_user': 'me', 'services': PI['services'] + [
    {'id': 'samba', 'name': 'smbd', 'control': False}]}
PC = {'id': 'pc', 'host': '10.0.0.7', 'ssh_user': 'me', 'shell_type': 'wsl', 'services': [
    {'id': 'comfyui', 'kind': 'windows-task', 'name': 'comfyui', 'port': 8188, 'process': 'ComfyUI\\main.py', 'on_demand': True,
     'log_file': 'E:\\comfy\\comfyui.log'},
    {'id': 'sidekick', 'kind': 'windows-task', 'name': 'sidekick', 'port': 8484},
    {'id': 'tailscale', 'kind': 'windows-service', 'name': 'Tailscale'}]}


def lines(name):
    return (FIXTURES / f'{name}.txt').read_text().splitlines()


def samples(parser, text):
    return [s for s in map(parser.feed, text) if s]


# ------------------------------------------------------------------- config

@pytest.mark.parametrize('machine, on', [
    ({'ssh_user': 'me'}, False),                                        # just a power switch, as before
    ({'ssh_user': 'me', 'monitor': True}, True),
    ({'ssh_user': 'me', 'services': [{'id': 'a', 'name': 'a'}]}, True),
    ({'ssh_user': 'me', 'services': [{'id': 'a', 'name': 'a'}], 'monitor': False}, False),
    ({'ssh_user': 'me', 'services': [{'id': 'a'}]}, False),             # nothing usable in it
    ({'monitor': True}, False),                                         # no way in
])
def test_watching_is_opt_in(machine, on):
    assert is_watched(dict(machine, id='m')) is on


@pytest.mark.parametrize('svc, problem', [
    ({'name': 'a'}, 'needs an id'), ({'id': 'a b', 'name': 'a'}, 'needs an id'), ({'id': 'ok', 'name': 'a'}, 'needs an id'),
    ({'id': 'a'}, 'needs the name'), ({'id': 'a', 'name': 'x"y'}, 'needs the name'), ({'id': 'a', 'name': 'x\ny'}, 'needs the name'), ({'id': 'a', 'name': '--now'}, 'needs the name'),
    ({'id': 'a', 'name': 'a', 'kind': 'windows-task'}, 'kind must be one of systemd, systemd-user'),
    ({'id': 'a', 'name': 'a', 'port': '80'}, 'port must'), ({'id': 'a', 'name': 'a', 'port': True}, 'port must'), ('junk', 'needs an id'),
])
def test_a_service_that_cannot_work_is_left_out_and_said(svc, problem):
    said = []
    out = services_of({'id': 'm', 'services': [{'id': 'ok', 'name': 'fine'}, svc]}, said.append)
    assert [s['id'] for s in out] == ['ok'] and out[0]['kind'] == 'systemd'
    assert len(said) == 1 and problem in said[0]


def test_a_disabled_service_is_left_out_quietly():
    said = []
    assert services_of({'id': 'm', 'services': [{'id': 'a', 'name': 'a', 'enabled': False}]}, said.append) == [] and not said


# ------------------------------------------------------------------ parsing

def test_a_pi():
    first, second = samples(parse.Linux(services_of(PI)), lines('linux-pi'))
    assert first['stats']['cpu'] is None, 'a share of the time needs two looks'
    s = second['stats']
    assert 0 < s['cpu'] < 5 and s['cores'] == 4 and s['os'].startswith('Debian') and s['load'] == [0.10, 0.10, 0.03]
    assert s['mem_total'] == 8256576 * 1024 and 0.9 * GB < s['mem_used'] < 1.2 * GB
    assert s['temp_c'] == pytest.approx(60.05) and s['gpus'] == []
    web = second['services']['web']
    assert web['running'] and web['memory_bytes'] == 292519936 and web['restarts'] == 0
    assert web['age'] == pytest.approx(669606.54 - 11.292755)
    assert second['services']['tailscale']['running']


def test_an_amd_gpu_and_several_units():
    second = samples(parse.Linux(services_of(AMD)), lines('linux-amd'))[1]
    assert second['stats']['gpus'] == [{'name': 'AMD GPU', 'util': 0, 'mem_used': 100794368, 'mem_total': 2 * GB, 'temp_c': None, 'watts': None}]
    assert set(second['services']) == {'web', 'tailscale', 'samba'}
    assert second['services']['web']['restarts'] == 6
    assert second['services']['samba']['memory_bytes'] != second['services']['tailscale']['memory_bytes']


def unit(**props):
    p = dict({'Id': 'tailscaled.service', 'LoadState': 'loaded', 'ActiveState': 'active', 'SubState': 'running', 'NRestarts': '0',
              'ActiveEnterTimestampMonotonic': '5000000', 'Result': 'success'}, **props)
    text = ['@up 105.0 1.0'] + [f'@systemd {k}={v}' for k, v in p.items()] + ['@end']
    return samples(parse.Linux(services_of(PI)), text)[0]['services']['tailscale']


def test_units_that_are_not_running():
    assert unit()['age'] == 100
    off = unit(ActiveState='inactive', SubState='dead', Rss='0')
    assert (off['running'], off['state'], off['age'], off['memory_bytes']) == (False, 'inactive', None, None)
    assert unit(ActiveState='failed', Result='exit-code')['result'] == 'exit-code'
    assert unit(ActiveState='activating', SubState='start')['starting']
    assert not unit(ActiveState='activating', SubState='auto-restart')['starting'], 'waiting to be restarted isn’t starting'
    assert unit(LoadState='not-found', ActiveState='inactive')['missing']


def test_a_windows_pc():
    second = samples(parse.Windows(services_of(PC)), lines('windows'))[1]
    s = second['stats']
    assert s['os'] == 'Windows 11 Pro' and s['cores'] == 32 and s['mem_total'] == 68423811072
    assert s['gpus'] == [{'name': 'GeForce RTX 4090', 'util': 0, 'mem_used': 672 * 1024 ** 2, 'mem_total': 24564 * 1024 ** 2, 'temp_c': 35, 'watts': 7.25}]
    assert s['waiting'] == pytest.approx(0.0334876251 * 32)
    svc = second['services']
    assert svc['sidekick']['running'] and svc['sidekick']['memory_bytes'] == 154812416 and not svc['sidekick']['silent']
    assert svc['tailscale']['running'] and svc['tailscale']['age'] > 15000
    # ended by somebody (0x41306): stopped, not failed
    assert not svc['comfyui']['running'] and svc['comfyui']['state'] == 'inactive' and not svc['comfyui']['missing']


def task(**r):
    p = parse.Windows(services_of(PC))
    p.feed('@win {"os": "Microsoft Windows 11 Pro", "cores": 8}')
    return p.feed('@sample ' + json.dumps({'mem': [8, 4], 'svc': {'comfyui': r}}))['services']['comfyui']


def test_what_a_windows_task_says():
    assert task(state=4, listening=True, mem=5, age=60)['running']
    started = task(state=4, listening=False)
    assert started['running'] and started['silent'], 'running, but its port says nothing yet'
    by_hand = task(state=3, listening=True, result=0x41306)
    assert by_hand['running'], 'started from a terminal: the port answers, the task isn’t running'
    crashed = task(state=3, listening=False, result=1)
    assert (crashed['running'], crashed['state'], crashed['result']) == (False, 'failed', 'exit code 1')
    for fine in (0, 0x41301, 0x41303, 0x41306, -2147020576):
        assert task(state=3, listening=False, result=fine)['state'] == 'inactive', hex(fine)
    assert task(listening=False)['missing']


def test_network_rates():
    first, second = samples(parse.Linux(services_of(PI)), lines('linux-pi'))
    assert first['stats']['net'] == {'adapter': 'wlan1', 'down_mbps': None, 'up_mbps': None}, 'a rate needs two looks'
    assert second['stats']['net'] == {'adapter': 'wlan1', 'down_mbps': pytest.approx(12, abs=0.01), 'up_mbps': pytest.approx(1, abs=0.01)}
    # Windows counts from before its first sample
    first, second = samples(parse.Windows(services_of(PC)), lines('windows'))
    assert first['stats']['net'] == {'adapter': 'Wi-Fi', 'down_mbps': pytest.approx(8), 'up_mbps': pytest.approx(0.8)}
    assert second['stats']['net']['down_mbps'] == pytest.approx(37e6 * 8 / 1e6 / 3)
    assert samples(parse.Linux(services_of(AMD)), lines('linux-amd'))[1]['stats']['net'] is None, 'no way out, no traffic'


def test_no_rate_is_made_up_across_a_change():
    t = parse._Traffic()
    t.rates('wlan1', 100, 100, 1)
    assert t.rates('wlan0', 9e9, 9e9, 2)['down_mbps'] is None, 'another adapter'
    assert t.rates('wlan0', 5, 5, 3)['down_mbps'] is None, 'its counter began again'
    assert t.rates('wlan0', 5 + 125000, 5, 4) == {'adapter': 'wlan0', 'down_mbps': 1.0, 'up_mbps': 0.0}
    assert t.rates(None, None, None, None) is None and t.rates('wlan0', 9e9, 9e9, 5)['down_mbps'] is None


@pytest.mark.parametrize('said, temp', [(57, 57), (0xFFFFFFFF, None), (0, None), (None, None)])
def test_a_cpu_temperature_where_windows_has_one(said, temp):
    p = parse.Windows([])
    assert p.feed('@sample ' + json.dumps({'mem': [8, 4], 'temp': said}))['stats']['temp_c'] == temp


def test_junk_between_samples_is_ignored():
    p = parse.Windows(services_of(PC))
    assert [p.feed(x) for x in ('', 'wsl: something', '@sample {not json', '@err x')] == [None] * 4
    assert parse.nvidia('No devices were found') is None
    assert parse.nvidia('Quadro, [N/A], 1, 2, [N/A], [N/A]')['util'] is None


# --------------------------------------------------------------- the scripts

def test_the_powershell_bootstrap_survives_three_shells():
    """cmd.exe, bash and PowerShell each read it: one double quote breaks it."""
    boot = scripts._BOOT
    assert '"' not in boot and '%' not in boot
    script = scripts.windows_script(scripts.windows_loop(services_of(PC)), wsl=True)
    assert script.splitlines()[0].startswith('cd /mnt/c; exec ') and script.endswith('\n#go\n')
    assert script.splitlines().count('#go') == 1
    assert scripts.windows_script('x', wsl=False) == 'x\n#go\n'


def test_names_stay_data_in_both_shells():
    svc = {'kind': 'systemd', 'name': 'a; rm -rf $HOME'}
    assert "stop 'a; rm -rf $HOME'" in scripts.linux_control(svc, 'stop')
    assert "O''Brien" in scripts.windows_logs({'log_file': "C:\\O'Brien.log"}, 50)


@pytest.mark.parametrize('script', [scripts.linux_loop(services_of(AMD)), scripts.linux_loop([]),
                                    scripts.linux_control(PI['services'][0] | {'kind': 'systemd-user'}, 'restart'),
                                    scripts.linux_details({'kind': 'systemd', 'name': 'x'}), scripts.linux_logs({'kind': 'systemd', 'name': 'x'}, 5)])
def test_linux_scripts_parse(script):
    assert subprocess.run(['bash', '-n'], input=script, text=True, capture_output=True).stderr == ''


def test_the_loop_never_sweeps_hwmon():
    """Reading every sensor hangs a Pi 5 (see CLAUDE.md): one sensor, by its name."""
    assert not re.search(r'temp\*_input|cat [^|]*hwmon\*/', scripts.linux_loop([]))


@pytest.mark.skipif(not pathlib.Path('/proc/stat').exists(), reason='Linux only')
def test_the_real_loop_here():
    """bash runs it on this machine: a sample at once, a second one soon (a share
    of the time needs two), the next when asked, and nothing left once its stdin
    closes."""
    services = [{'id': 'none', 'kind': 'systemd', 'name': 'no-such-unit-here'}, {'id': 'log', 'kind': 'systemd', 'name': 'systemd-journald'}]
    session, parser, got = Session(['bash', '-s'], scripts.linux_loop(services, tick=30)), parse.Linux(services), []

    def until(n):
        end = time.time() + 15
        while len(got) < n and time.time() < end:
            got.extend(samples(parser, session.read()))
            time.sleep(0.05)
        assert len(got) == n

    until(2)
    pid = session._proc.pid
    asked = time.time()
    session.send()
    until(3)
    assert time.time() - asked < 10, 'a line on stdin is answered now, not at the next tick'
    stats = got[1]['stats']
    if get_primary_interface():
        assert stats['net']['adapter'] == get_primary_interface() and stats['net']['down_mbps'] >= 0 and stats['net']['up_mbps'] >= 0
    assert 0 <= stats['cpu'] <= 100 and stats['mem_total'] > stats['mem_used'] > 0 and len(stats['load']) == 3 and stats['up'] > 0
    if shutil.which('systemctl') and got[1]['services']:
        assert got[1]['services']['none']['missing']
        assert got[1]['services']['log']['running'] and got[1]['services']['log']['memory_bytes'] > 0
    session.close()
    end = time.time() + 5
    while not session.ended and time.time() < end:
        time.sleep(0.05)
    assert session.ended and not pathlib.Path(f'/proc/{pid}').exists()


# --------------------------------------------------------------- the watcher

class FakeSession:
    all = []

    def __init__(self, cmd, script):
        self.cmd, self.script, self.lines, self.sent = cmd, script, [], 0
        self.ended = self.closed = self.killed = False
        FakeSession.all.append(self)

    def read(self):
        out, self.lines = self.lines, []
        return out

    def send(self, line=''):
        self.sent += 1

    def close(self):
        self.closed = True

    def kill(self):
        self.killed = True


@pytest.fixture
def watch():
    """A watcher on a clock of ours: w.at(seconds) ticks it then."""
    FakeSession.all = []

    def make(machine):
        clock = SimpleNamespace(now=1000.0)
        w = watcher.Watcher(machine, session=FakeSession, now=lambda: clock.now)

        def at(t, host='10.0.0.5', say=()):
            clock.now = 1000.0 + t
            if say:
                FakeSession.all[-1].lines += list(say)
            return w.tick(host)
        w.at = at
        return w
    return make


def pi_sample(n=1):
    text = lines('linux-pi')
    ends = [i for i, x in enumerate(text) if x == '@end']
    return text[:ends[0] + 1] if n == 1 else text[ends[0] + 1:]


def test_a_connection_opens_reads_and_closes(watch):
    w = watch(PI)
    assert w.state == 'connecting', 'nobody has asked yet: that isn’t off'
    assert w.at(0, host=None) and w.state == 'off' and not w.at(0.5, host=None) and not FakeSession.all
    assert w.at(1) and w.state == 'connecting'
    assert FakeSession.all[0].cmd == ssh_command('10.0.0.5', 'me') and '@end' in FakeSession.all[0].script
    assert w.at(2, say=pi_sample()) and w.state == 'live' and w.message is None
    assert not w.at(3), 'nothing new: nothing to tell anyone'
    p = w.public()
    assert p['stats']['cpu'] is None and p['stats']['mem_percent'] == pytest.approx(13.3, abs=0.1) and not p['stats']['load_estimated']
    assert p['services']['web']['since'] == pytest.approx(1002 - (669603.52 - 11.29), abs=0.2)
    since = p['services']['web']['since']
    w.at(5.4, say=pi_sample(2))
    assert w.public()['stats']['cpu'] > 0
    assert w.public()['services']['web']['since'] == since, 'the same moment each time, though each is measured a little apart'
    json.dumps(w.public())
    # shut down: let go of at once, and nothing old is kept
    assert w.at(6, host=None)
    assert FakeSession.all[0].closed and w.public() == {'state': 'off', 'message': None, 'stats': None, 'services': {}}


def test_nobody_looking_no_connection(watch):
    w = watch(PI)
    assert not w.at(0, host=RESTING) and w.state == 'connecting' and not FakeSession.all
    w.at(1), w.at(2, say=pi_sample())
    assert w.just_heard_from()
    assert w.at(3, host=RESTING) and FakeSession.all[0].closed
    p = w.public()
    assert not w.just_heard_from() and p['state'] == 'connecting' and p['services'] == {}
    # which numbers there will be, for a card that shouldn't grow when they come; but none of them
    s = p['stats']
    assert s['cores'] == 4 and s['mem_total'] == 8256576 * 1024 and s['net'] == {'adapter': 'wlan1', 'down_mbps': None, 'up_mbps': None}
    assert [s[k] for k in ('cpu', 'load', 'mem_used', 'mem_percent', 'temp_c', 'booted', 'at')] == [None] * 7
    assert not w.at(4, host=RESTING) and len(FakeSession.all) == 1
    w.at(500)
    assert len(FakeSession.all) == 2, 'and at once when somebody looks'
    w.at(501, say=pi_sample())
    assert w.state == 'live' and w.public()['stats']['mem_used']


def test_a_visit_is_not_a_login_attempt(watch):
    """A failure is tried again when somebody comes to look; a refused login
    waits as long as ever, however often the page is opened."""
    w = watch(PI)
    w.at(0)
    FakeSession.all[0].lines.append('Permission denied (publickey).')
    FakeSession.all[0].ended = True
    w.at(1)
    for t in range(2, 58, 4):
        w.at(t, host=RESTING), w.at(t + 1)
    assert w.state == 'login' and len(FakeSession.all) == 1
    w = watch(PI)
    n = len(FakeSession.all)
    for t in (0, 5):
        w.at(t)
        FakeSession.all[-1].ended = True
        w.at(t + 1)
    assert w.state == 'error' and len(FakeSession.all) == n + 2
    w.at(7, host=RESTING), w.at(8)
    assert w.state == 'connecting' and len(FakeSession.all) == n + 3


def test_a_lost_connection_is_made_again_with_the_numbers_still_up(watch):
    w = watch(PI)
    w.at(0), w.at(1, say=pi_sample())
    FakeSession.all[0].ended = True
    w.at(2)
    assert w.state == 'connecting' and w.stats and len(FakeSession.all) == 1
    w.at(3)
    assert len(FakeSession.all) == 1, 'not at once'
    w.at(5.1)
    assert len(FakeSession.all) == 2
    w.at(6, say=pi_sample())
    assert w.state == 'live'


def test_a_silent_connection_is_dropped_and_old_numbers_go(watch):
    w = watch(PI)
    w.at(0), w.at(1, say=pi_sample())
    w.at(20)
    assert w.state == 'live' and w.stats
    assert w.at(22) and FakeSession.all[0].killed and w.stats is None


def test_a_machine_still_booting_gets_longer_for_its_first_sample(watch):
    w = watch(PI)
    w.at(0), w.at(40)
    assert not FakeSession.all[0].killed
    w.at(46)
    assert FakeSession.all[0].killed


def test_failures_say_why_and_back_off(watch):
    w = watch(PI)
    opened = []
    for t in range(0, 400):
        n = len(FakeSession.all)
        w.at(t)
        if len(FakeSession.all) > n:
            opened.append(t)
            FakeSession.all[-1].lines.append('bash: no such thing')
            FakeSession.all[-1].ended = True
        if len(opened) == 1:
            assert w.state == 'connecting', 'once is not worth a word'
    assert w.state == 'error' and w.message == 'bash: no such thing'
    gaps = [b - a for a, b in zip(opened, opened[1:])]
    assert gaps[0] < 6 and gaps[-1] >= 60 and gaps == sorted(gaps)


def test_a_refused_login_is_not_hammered(watch):
    w = watch(PI)
    w.at(0)
    FakeSession.all[0].lines.append('me@10.0.0.5: Permission denied (publickey,password).')
    FakeSession.all[0].ended = True
    assert w.at(1) and w.state == 'login' and 'ssh_user' in w.message
    w.at(59)
    assert len(FakeSession.all) == 1
    w.at(62)
    assert len(FakeSession.all) == 2 and w.state == 'login', 'it still says so while it tries'
    FakeSession.all[1].lines.append('Permission denied')
    FakeSession.all[1].ended = True
    w.at(63), w.at(600)
    assert len(FakeSession.all) == 2
    w.poke()                                # somebody opened its details
    w.at(601)
    assert len(FakeSession.all) == 3
    w.at(602, say=pi_sample())
    assert w.state == 'live' and w.message is None


def pc_sample(**services):
    d = json.loads(lines('windows')[1][8:])
    for sid, r in services.items():
        d['svc'][sid] = r
    return d


def test_a_model_server_starts_then_answers_or_does_not(watch):
    w = watch(PC)
    say = lambda t, **k: w.at(t, say=[lines('windows')[0], '@sample ' + json.dumps(pc_sample(**k))]) and w.public()['services']['comfyui']  # noqa: E731
    w.at(0)
    assert FakeSession.all[0].cmd[-1] == 'me@10.0.0.5', 'WSL takes no command'
    s = say(1, comfyui={'state': 4, 'listening': False, 'age': 1})
    assert s['running'] and s['starting'] and 'health' not in s
    s = say(20, comfyui={'state': 4, 'listening': True, 'age': 18, 'mem': 7})
    assert s['running'] and not s['starting'] and s['memory_bytes'] == 7
    # it hangs: no answer for longer than any of them takes to load
    s = say(30, comfyui={'state': 4, 'listening': False, 'age': 29})
    assert s['starting']
    s = say(40 + watcher.SETTLE_S, comfyui={'state': 4, 'listening': False, 'age': 39 + watcher.SETTLE_S})
    assert not s['starting'] and s['health'] == {'ok': False, 'summary': 'Not answering on port 8188', 'since': 1030.0}
    s = say(45 + watcher.SETTLE_S, comfyui={'state': 4, 'listening': True, 'age': 44 + watcher.SETTLE_S})
    assert 'health' not in s


def test_windows_load_is_worked_out_like_linux(watch):
    w = watch(PC)
    w.at(0)
    for t in range(1, 181, 3):              # idle, then 32 busy cores and 8 waiting for 3 min
        d = dict(pc_sample(), busy=0 if t < 4 else 100, queue=0 if t < 4 else 8)
        w.at(t, say=[lines('windows')[0], '@sample ' + json.dumps(d)])
    one, five, fifteen = w.stats['load']
    assert w.stats['load_estimated'] and 'waiting' not in w.stats
    assert 36 < one < 40 and 16 < five < 20 and 5 < fifteen < 9     # 40 × (1 − e^(−3)), …^(−3/5), …^(−3/15)


# ----------------------------------------------------- a service, by request

@pytest.fixture
def api(client, monkeypatch):
    """The routes on three machines of ours; every ssh is recorded, not made."""
    ran, answer = [], SimpleNamespace(code=0, out='', err='', host='10.0.0.5')

    def run(cmd, **kw):
        ran.append((cmd, kw['input']))
        return subprocess.CompletedProcess(cmd, answer.code, answer.out, answer.err)
    plain = {'id': 'plain', 'host': '10.0.0.9'}
    ms = [PI, AMD, PC, plain]
    m = service.Machines(lambda: ms, find_host=lambda machine: answer.host, run=run, session=FakeSession)
    monkeypatch.setattr(service, '_machines', m)
    monkeypatch.setattr('routes.remote_machines_api.get_all_remote_machines', lambda: ms)
    return SimpleNamespace(client=client, ran=ran, answer=answer, machines=m,
                           act=lambda path, action='stop': client.post(f'/api/remote_machine/{path}', json={'action': action}))


def test_the_page_gets_what_it_draws_and_no_more(api):
    got = {m['id']: m for m in api.client.get('/api/remote_machines').get_json()}
    assert got['plain']['watch'] is None
    web, tail = got['pi']['watch']['services']
    assert web == {'id': 'web', 'display_name': 'PyCatalog', 'service_name': 'pycatalog_webapp', 'kind': 'systemd-user',
                   'link_url': 'http://{host}:8000', 'on_demand': False, 'control': True, 'logs': True}
    assert tail['display_name'] == 'tailscaled'
    assert [s['logs'] for s in got['pc']['watch']['services']] == [True, False, False], 'Windows has a log only where a file is named'
    assert [s['control'] for s in got['amd']['watch']['services']] == [True, True, False]
    assert 'ssh_user' not in json.dumps(got) and 'log_file' not in json.dumps(got)
    assert set(api.client.get('/api/remote_machines/status').get_json()) == {'pi', 'amd', 'pc'}


def test_linux_services_are_controlled(api):
    assert api.act('pi/service/web', 'restart').get_json() == {'success': True, 'error': None}
    assert api.act('pi/service/tailscale').get_json()['success']
    assert 'systemctl --user restart pycatalog_webapp' in api.ran[0][1]
    assert 'sudo -n systemctl stop tailscaled;' in api.ran[1][1]
    assert api.ran[0][0] == ssh_command('10.0.0.5', 'me')


def test_no_right_to_says_what_to_allow(api):
    api.answer.code, api.answer.err = 1, 'sudo: a password is required\n'
    error = api.act('pi/service/tailscale').get_json()['error']
    allow = 'me ALL=(root) NOPASSWD: /usr/bin/systemctl stop tailscaled'
    assert error.endswith(allow)
    # sudo compares arguments one by one: what's run is what the line allows, word for word
    assert allow.split('/usr/bin/')[1] in api.ran[-1][1]
    api.answer.err = 'Failed to stop x.service: Unit x.service not loaded.\n'
    assert api.act('pi/service/tailscale').get_json() == {'success': False, 'error': 'Failed to stop x.service: Unit x.service not loaded.'}


def test_windows_services_are_controlled(api):
    api.answer.out = 'some noise\n@ok\n'
    assert api.act('pc/service/comfyui', 'start').get_json()['success']
    assert "$act = 'start'" in api.ran[0][1] and '"process": "ComfyUI\\\\main.py"' in api.ran[0][1]
    api.answer.out = '@err It ended right away (exit code 1)\n'
    assert api.act('pc/service/comfyui', 'start').get_json()['error'] == 'It ended right away (exit code 1)'
    api.answer.out, api.answer.err = '', 'wsl: note\nssh: connect to host x: No route to host\n'
    assert 'No route' in api.act('pc/service/comfyui', 'start').get_json()['error']


def test_what_cannot_be_done(api):
    assert api.act('pi/service/nope').status_code == 404
    assert api.act('nope/service/web').status_code == 404
    assert api.act('plain/service/web').status_code == 404
    for body in ({'action': 'reboot'}, {}, [1]):
        assert api.client.post('/api/remote_machine/pi/service/web', json=body).status_code == 400
    assert 'only shown here' in api.act('amd/service/samba').get_json()['error']
    assert not api.ran, 'none of that reached a machine'
    api.answer.host = None
    assert api.act('pi/service/web').get_json() == {'success': False, 'error': 'The machine is off'}
    r = api.client.post('/api/remote_machine/pi/service/web', json={'action': 'stop'}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403


def test_details_and_logs(api):
    api.answer.out = '\x1b[0;1;32m●\x1b[0m tailscaled.service\n'
    assert api.client.get('/api/remote_machine/pi/service/tailscale/details').get_json()['output'] == '● tailscaled.service\n'
    api.client.get('/api/remote_machine/pi/service/web/logs?lines=99999')
    assert '--user-unit=pycatalog_webapp -n 2000' in api.ran[-1][1]
    api.answer.out = 'noise\n@out one\n@out   two\n'
    assert api.client.get('/api/remote_machine/pc/service/comfyui/logs').get_json()['output'] == 'one\n  two'
    assert "'E:\\comfy\\comfyui.log'" in api.ran[-1][1]
    assert api.client.get('/api/remote_machine/pc/service/tailscale/logs').status_code == 404
    assert api.client.get('/api/remote_machine/pi/service/web/logs?lines=x').status_code == 400
    assert api.client.get('/api/remote_machine/pi/service/web/other').status_code == 404
    api.answer.host = None
    assert api.client.get('/api/remote_machine/pi/service/web/details').status_code == 502


def test_a_log_that_is_nobody_elses_business():
    """`logs: false`: no Logs tab, no route to it, and no last lines of it in the details."""
    ran = []
    pi = dict(PI, services=[{'id': 'proxy', 'name': 'my-proxy', 'logs': False}, {'id': 'web', 'name': 'web'}])
    m = service.Machines(lambda: [pi], find_host=lambda machine: '10.0.0.5', session=FakeSession,
                         run=lambda cmd, **kw: ran.append(kw['input']) or subprocess.CompletedProcess(cmd, 0, 'ok', ''))
    assert [s['logs'] for s in service.describe(pi)['services']] == [False, True]
    with pytest.raises(service.NotFound):
        m.logs('pi', 'proxy', 50)
    assert not ran
    m.details('pi', 'proxy'), m.details('pi', 'web')
    assert '--lines=0 -- my-proxy' in ran[0] and '--lines' not in ran[1]


def test_a_machine_on_its_way_down_is_let_go(monkeypatch):
    from background import machine_watcher as mw
    monkeypatch.setattr(mw, 'last_answered', lambda mid: '10.0.0.5')
    monkeypatch.setattr(mw, 'remote_machine_online', lambda mid: True)
    ops = {}
    monkeypatch.setattr(mw, 'remote_machine_operations', ops)
    assert mw._host(PI) == '10.0.0.5'
    ops['pi'] = 'starting'
    assert mw._host(PI) == '10.0.0.5'
    for op in ('stopping', 'restarting'):
        ops['pi'] = op
        assert mw._host(PI) is None, 'no connection of ours in the way of a shutdown'
    ops.clear()
    monkeypatch.setattr(mw, 'remote_machine_online', lambda mid: False)
    assert mw._host(PI) is None
    monkeypatch.setattr(mw, 'remote_machine_online', lambda mid: None)
    assert mw._host(PI) is RESTING, 'not asked yet: not off'


# ------------------------------------------------- only while somebody looks

class Done(BaseException):
    """Ends an endless loop."""


def ends(*a):
    raise Done


def test_a_look_holds_for_a_while():
    clock = SimpleNamespace(now=100.0)
    there = Onlookers(now=lambda: clock.now)
    assert not there.anyone()
    there.look()
    clock.now += LEASE_S - 1
    assert there.anyone()
    there.look()
    clock.now += LEASE_S - 1
    assert there.anyone()
    clock.now += 2
    assert not there.anyone()


def test_a_look_wakes_whoever_waits():
    there, woke = Onlookers(), threading.Event()
    threading.Thread(target=lambda: (there.wait(), woke.set()), daemon=True).start()
    assert not woke.wait(0.2)
    there.look()
    assert woke.wait(2)


def test_the_page_is_what_looks(api, monkeypatch):
    """Its first look, then its word every 20 s."""
    from flask import Flask
    from flask_socketio import SocketIO

    import socketio_handlers
    there = Onlookers()
    monkeypatch.setattr('routes.devices_api.onlookers', there)
    monkeypatch.setattr(socketio_handlers, 'onlookers', there)
    monkeypatch.setattr('routes.devices_api.get_all_devices', lambda: [])
    for path in ('/api/remote_machines', '/api/status', '/api/remote_machines/status', '/api/devices/status'):
        assert api.client.get(path).status_code == 200
    assert not there.anyone(), 'these are in every page’s HTML, also with its Devices folded'
    assert set(api.client.get('/api/devices/look').get_json()['machines']) == {'pi', 'amd', 'pc'}
    assert there.anyone()
    there._until = 0
    app = Flask('t')
    io = SocketIO(app, async_mode='threading')
    socketio_handlers.register_socketio_handlers(io)
    page = io.test_client(app)
    assert not there.anyone(), 'being connected isn’t looking: a tab in the background is'
    page.emit('look_at_devices')
    assert there.anyone()


@pytest.fixture
def poller(monkeypatch):
    import background.service_broadcaster as sb
    asked, sent = [], []
    cache = {'web': {'running': True}, 'internet': True, 'rm_pi': {'running': True}}
    p = SimpleNamespace(sb=sb, asked=asked, sent=sent, cache=cache, up={'pi'}, heard=set(), anyone=True)
    plugged = dict(PC, plug_ip='10.0.0.8')
    monkeypatch.setattr(sb, 'get_all_remote_machines', lambda: [PI, plugged])
    monkeypatch.setattr(sb, 'find_machine_host', lambda m, **kw: asked.append(m['id']) or ('10.0.0.5' if m['id'] in p.up else None))
    monkeypatch.setattr(sb, 'read_plug_wattage', lambda **kw: asked.append('plug') or 42.0)
    monkeypatch.setattr(sb, 'watched_machines', lambda: SimpleNamespace(just_heard_from=lambda mid: mid in p.heard))
    monkeypatch.setattr(sb, '_rm_status', {})
    monkeypatch.setattr(sb, '_rm_watts', {})
    monkeypatch.setattr(sb, 'service_status_cache', cache)
    monkeypatch.setattr(sb, 'get_socketio', lambda: SimpleNamespace(emit=lambda name, status, **kw: sent.append(status)))
    monkeypatch.setattr(sb, 'onlookers', SimpleNamespace(anyone=lambda: p.anyone, wait=ends))
    monkeypatch.setattr(sb, 'time', SimpleNamespace(sleep=ends, time=time.time, monotonic=time.monotonic))

    def run():
        with pytest.raises(Done):
            sb._remote_machine_poller()
    p.run = run
    return p


def test_nobody_there_nobody_is_asked(poller):
    poller.sb._rm_status.update(pi=True, pc=True)
    poller.sb._rm_watts.update(pc=300.0)
    poller.anyone = False
    poller.run()
    assert poller.asked == []
    assert poller.sb.remote_machine_online('pi') is None, 'what was true then may not be when the next one looks'
    assert not poller.sb._rm_watts and poller.sb._machine_entries() == {}
    # the next round of service statuses takes them out of the cache
    assert 'rm_pi' not in poller.sb._keep_status({'web': {'running': True}}) and 'rm_pi' not in poller.cache and poller.cache['internet']


def test_somebody_looks_and_hears_at_once(poller):
    poller.run()
    assert sorted(poller.asked) == ['pc', 'pi', 'plug']
    last = poller.sent[-1]
    assert last['rm_pi']['running'] is True and last['rm_pc'] == {'running': False, 'memory_bytes': None, 'type': 'remote_machine', 'watts': 42.0}
    assert last['web'] == {'running': True} and last['internet'] is True, 'the whole status, as always'
    n = len(poller.sent)
    poller.sb._check_machine(PI), poller.sb._check_machine(PC)
    assert len(poller.sent) == n, 'nothing new'
    poller.up.add('pc')
    poller.sb._check_machine(PC)
    assert len(poller.sent) == n + 1 and poller.sent[-1]['rm_pc']['running'], 'it has booted'


def test_a_machine_that_is_talking_is_not_asked(poller):
    poller.heard.add('pi')
    poller.run()
    assert 'pi' not in poller.asked and poller.sb.remote_machine_online('pi') is True


def test_the_watcher_lets_go_and_waits(monkeypatch):
    from background import machine_watcher as mw
    here, hosts = [True, True, False], []
    fake = SimpleNamespace(watchers={'pi': 1}, tick=lambda host_of: hosts.append(host_of(PI)))
    monkeypatch.setattr(mw.service, 'machines', lambda: fake)
    monkeypatch.setattr(mw.service, 'emit', lambda changed: None)
    monkeypatch.setattr(mw, 'remote_machine_online', lambda mid: True)
    monkeypatch.setattr(mw, 'last_answered', lambda mid: '10.0.0.5')
    monkeypatch.setattr(mw, 'onlookers', SimpleNamespace(anyone=lambda: here.pop(0), wait=ends))
    monkeypatch.setattr(mw, 'time', SimpleNamespace(sleep=lambda s: None))
    with pytest.raises(Done):
        mw._watch()
    assert hosts == ['10.0.0.5', '10.0.0.5', RESTING], 'it lets go of them before it waits'


def test_a_machine_without_a_power_switch(client, monkeypatch):
    fixed = {'id': 'fixed', 'host': '10.0.0.9', 'ssh_user': 'me', 'control': False}
    monkeypatch.setattr('routes.remote_machines_api.get_all_remote_machines', lambda: [fixed, PI])
    monkeypatch.setattr('routes.remote_machines_api.get_remote_machine_config', lambda mid: fixed)
    assert [m['control'] for m in client.get('/api/remote_machines').get_json()] == [False, True]
    for action in ('stop', 'restart', 'start'):
        r = client.post('/api/remote_machine/control/fixed', json={'action': action})
        assert r.status_code == 409 and 'no power switch' in r.get_json()['error']


# ------------------------------------------------------- the players, likewise

@pytest.fixture
def players(monkeypatch):
    """The players' loop, one round at a time, on a player that can be asked."""
    import app_state
    import background.device_broadcaster as db
    p = SimpleNamespace(db=db, asked=[], sent=[], there=Onlookers(), cache={}, heard=threading.Event(), up=True)

    def status(device):
        p.asked.append(device['id'])
        if not p.up:
            raise OSError('timed out')
        return {'state': 'play', 'playing': True, 'volume': 12, 'image': None}
    monkeypatch.setattr(db, 'get_all_devices', lambda: [{'id': 'amp', 'type': 'bluos'}])
    monkeypatch.setattr(db, 'get_status_for', status)
    monkeypatch.setattr(db, 'onlookers', p.there)
    monkeypatch.setattr(db, 'device_status_cache', p.cache)
    monkeypatch.setattr(db, 'device_status_heard', p.heard)
    monkeypatch.setattr(db, 'get_socketio', lambda: SimpleNamespace(emit=lambda name, status, **kw: p.sent.append(status)))
    monkeypatch.setattr(db, 'time', SimpleNamespace(sleep=ends))
    monkeypatch.setattr(app_state, 'server_config', {'device_status_interval': 2})
    return p


def test_nobody_looks_no_player_is_asked(players, monkeypatch):
    players.cache['amp'] = {'volume': 55}
    players.heard.set()
    monkeypatch.setattr(players.there, 'wait', ends)
    with pytest.raises(Done):
        players.db.device_status_broadcaster()
    assert players.asked == [] and players.sent == []
    assert players.cache == {} and not players.heard.is_set(), 'an old volume isn’t what the next one to look is told'


@pytest.mark.parametrize('up', [True, False])
def test_somebody_looks_and_the_player_is_asked(players, up):
    players.up = up
    players.there.look()
    with pytest.raises(Done):
        players.db.device_status_broadcaster()
    assert players.asked == ['amp'] and players.heard.is_set()
    assert players.cache['amp']['online'] is up and players.sent[0]['amp'].get('volume') == (12 if up else None)


def test_a_look_answers_with_the_players_as_they_are(client, monkeypatch):
    import routes.devices_api as api
    there, cache, heard = Onlookers(), {}, threading.Event()
    monkeypatch.setattr(api, 'onlookers', there)
    monkeypatch.setattr(api, 'device_status_cache', cache)
    monkeypatch.setattr(api, 'device_status_heard', heard)
    monkeypatch.setattr(api, 'get_all_devices', lambda: [{'id': 'amp', 'type': 'bluos'}])

    def answers():
        there.wait()
        time.sleep(0.05)
        cache['amp'] = {'volume': 12}
        heard.set()
    threading.Thread(target=answers, daemon=True).start()
    assert client.get('/api/devices/look').get_json()['players'] == {'amp': {'volume': 12}}, 'it waited for it'
    cache.clear(), heard.clear()
    monkeypatch.setattr(api, 'FIRST_ANSWER_S', 0.05)
    assert client.get('/api/devices/look').get_json()['players'] == {}, 'but not for long: it comes with the event'


def test_a_locked_windows_account_is_said_to_be_one(watch):
    for machine, says in ((PC, 'may have locked me'), (PI, 'Connection reset by 10.0.0.5 port 22')):
        w = watch(machine)
        for t in range(12):
            w.at(t)
            FakeSession.all[-1].lines.append('Connection reset by 10.0.0.5 port 22')
            FakeSession.all[-1].ended = True
        assert w.state == 'error' and says in w.message, (machine['id'], w.state, w.message)
