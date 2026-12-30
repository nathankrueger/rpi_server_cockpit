"""
The iPerf cockpit's backend (iperf/, routes/iperf_api.py).

  * parsing: what real machines printed (tests/fixtures/iperf, addresses changed)
  * nodes: which machines there are, which adapters reach which, logins
  * the runner: a test's course, and every way it can end, with scripted sessions
  * real processes: a job leaves nothing behind however its connection ends, and
    a whole test over loopback with the real iperf3
"""
import json
import pathlib
import shutil
import subprocess
import threading
import time

import pytest

from iperf import nodes as nodes_mod
from iperf import parse, scripts
from iperf.nodes import NodeError, Nodes, linked, own_peers
from iperf.runner import Runner, RunError
from iperf.store import MAX_HISTORY, Store
from utils.remote_shell import Session, ssh_command

FIX = pathlib.Path(__file__).parent / 'fixtures' / 'iperf'
PI = (FIX / 'probe-pi.txt').read_text()         # Pi 5: on-board WiFi + a USB 3 stick, CUBIC
MINI = (FIX / 'probe-mini.txt').read_text()     # mini PC: a USB 2 WiFi stick, a VPN's veth, BBR

# Not recorded: written from the tools' documented output.
WSL = """@os Linux
@host r16
@iperf iperf 3.16 (cJSON 1.7.15)
@binddev 1
@model
@wsl 1
@cc cubic
@ccallowed reno cubic
@qdisc mq
@route default via 172.20.0.1 dev eth0 proto kernel
@if eth0
@addr 172.20.5.9/20
@mtu 1500
@physical 1
@speed 10000
@driver hv_netvsc
@tc qdisc mq 0: root
@tc qdisc fq_codel 0: parent :1 limit 10240p
@gw 172.20.0.1 00:15:5d:00:00:01
@done
"""
MAC = """@os Darwin
@host book.local
@iperf iperf 3.17.1 (cJSON 1.7.15)
@model Mac15,3
@route default via 192.168.1.1 dev en0
@if en0
@addr 192.168.1.77 0xffffff00
@mtu 1500
@physical 1
@port Wi-Fi
@gw 192.168.1.1 2:0:0:0:0:1
@if en5
@addr 169.254.9.9 0xffff0000
@mtu 1500
@physical 1
@port USB 10/100/1000 LAN
@if utun4
@addr 100.64.0.77 0xffffffff
@mtu 1280
@done
"""


def adapter(facts, name):
    return next(a for a in facts['adapters'] if a['name'] == name)


# ------------------------------------------------------------------ parsing

def test_interval_and_summary_lines():
    lines = (FIX / 'server-2-streams.txt').read_text().splitlines()
    got = [x for x in (parse.iperf_line(line, 2) for line in lines) if x]
    assert [(x['start'], x['end'], x['mbps'], x['role']) for x in got] == [
        (0.0, 0.5, 44161, None), (0.5, 1.0, 34973, None), (0.0, 1.0, 39562, 'receiver')]
    # one stream: its own lines count, and with two only the sum does
    assert parse.iperf_line(lines[7], 1)['mbps'] == 22081
    assert parse.iperf_line(lines[7], 2) is None

    got = [x for x in (parse.iperf_line(line, 2) for line in (FIX / 'client-2-streams.txt').read_text().splitlines()) if x]
    assert [x['retr'] for x in got] == [0, 1, 1, None]
    assert [x['role'] for x in got] == [None, None, 'sender', 'receiver']

    got = [x for x in (parse.iperf_line(line) for line in (FIX / 'client-reverse.txt').read_text().splitlines()) if x]
    assert [(x['mbps'], x['role'], x['retr']) for x in got] == [
        (48573, None, None), (45169, None, None), (46870, 'sender', 0), (46871, 'receiver', None)]


@pytest.mark.parametrize('line, want', [
    ('Server listening on 5202 (test #1)', 5202), ('Server listening on 5201', 5201), ('-----', None)])
def test_listening_port(line, want):
    assert parse.listening_port(line) == want


def test_small_lines():
    assert parse.iperf_error('iperf3: error - unable to connect to server: Connection refused') == 'unable to connect to server: Connection refused'
    assert parse.iperf_error('iperf Done.') is None
    assert parse.ping_ms('64 bytes from 192.168.1.9: icmp_seq=1 ttl=64 time=3.42 ms') == 3.42
    assert parse.ping_ms('Request timeout for icmp_seq 0') is None


@pytest.mark.parametrize('line, want', [
    ('pong from far (100.64.0.9) via 203.0.113.7:41641 in 79ms', {'type': 'direct', 'relay': None}),
    ('pong from pi (100.64.0.13) via 192.168.1.113:41641 in 4ms', {'type': 'lan', 'relay': None}),
    ('pong from pi (100.64.0.13) via [fd00::1]:41641 in 4ms', {'type': 'lan', 'relay': None}),
    ('pong from far (100.64.0.9) via DERP(sea) in 95ms', {'type': 'relay', 'relay': 'sea'}),
    ('direct connection not established', None)])
def test_tailscale_path_says_how_never_where(line, want):
    # documentation addresses count as private to Python: use a plain public one
    line = line.replace('203.0.113.7', '8.8.4.4')
    assert parse.tailscale_path(line) == want


def test_probe_pi():
    f = parse.probe(PI)
    assert (f['model'], f['os'], f['iperf'], f['cc'], f['cc_allowed'], f['qdisc'], f['bind_dev'], f['wsl']) == (
        'Raspberry Pi 5 Model B', 'Linux', '3.12', 'cubic', ['reno', 'cubic'], 'pfifo_fast', True, False)
    # the one traffic leaves by first, Tailscale last
    assert [a['name'] for a in f['adapters']] == ['wlan1', 'wlan0', 'tailscale0']
    stick, board, ts = f['adapters']
    assert (stick['label'], stick['product'], stick['driver'], stick['usb'], stick['default']) == (
        'USB WiFi adapter', 'MediaTek MT7921U', 'mt7921u', 'USB 3 (5 Gbps)', True)
    assert stick['wifi'] == {'bssid': '02:00:00:00:00:a5', 'band': '5 GHz', 'width': 80, 'gen': 'WiFi 6',
                             'signal': -52, 'tx': 961, 'rx': 1081}
    assert (board['label'], board['product'], board['bus'], board['wifi']['tx'], board['default']) == (
        'On-board WiFi', None, 'onboard', 390, False)
    assert (ts['kind'], ts['net'], ts['addr']) == ('tailscale', 'tailnet', '100.64.0.13')


def test_probe_mini_pc():
    f = parse.probe(MINI)
    assert (f['model'], f['iperf'], f['cc'], f['qdisc']) == ('AI Series', '3.16', 'bbr', 'fq')
    # the VPN's veth isn't somewhere to test from
    assert [a['name'] for a in f['adapters']] == ['wlx020000000130', 'tailscale0']
    assert f['adapters'][0]['usb'] == 'USB 2 (480 Mbps)'      # half of what its radio could do
    assert f['adapters'][0]['bus'] == 'usb'                   # though its path starts with pci-
    assert f['adapters'][1]['qdisc'] == 'fq'


def test_probe_wsl_and_mac():
    f = parse.probe(WSL)
    assert f['wsl'] and f['model'] is None
    assert (f['adapters'][0]['label'], f['adapters'][0]['qdisc'], f['adapters'][0]['speed']) == ('On-board Ethernet', 'fq_codel', 10000)

    f = parse.probe(MAC)
    assert (f['os'], f['iperf'], f['cc'], f['cc_allowed'], f['bind_dev']) == ('macOS', '3.17', None, [], False)
    assert [(a['name'], a['label']) for a in f['adapters']] == [
        ('en0', 'On-board WiFi'), ('en5', 'USB Ethernet adapter'), ('utun4', 'Tailscale')]
    assert adapter(f, 'en0')['net'] == '192.168.1.0/24'
    assert adapter(f, 'en0')['gw'] == '02:00:00:00:00:01'     # as Linux writes it


@pytest.mark.parametrize('text', ['', 'bash: line 1: syntax error', '@os Linux\n@cc bbr\n', PI.replace('@done\n', ''),
                                  "'bash' is not recognized as an internal or external command"])
def test_probe_cut_short_is_no_answer(text):
    assert parse.probe(text) is None


def test_probe_skips_names_and_addresses_that_arent():
    f = parse.probe('@os Linux\n@if -x;reboot\n@addr 192.168.1.4/24\n@physical 1\n@if eth0\n@addr nonsense\n@physical 1\n'
                    '@if eth1\n@addr 192.168.1.5/24\n@physical 1\n@done\n')
    assert [a['name'] for a in f['adapters']] == ['eth1']


@pytest.mark.parametrize('udev, driver, want', [
    ({'ID_VENDOR_FROM_DATABASE': 'Realtek Semiconductor Co., Ltd.', 'ID_MODEL_FROM_DATABASE': 'RTL8125 2.5GbE Controller'}, 'r8169',
     'Realtek RTL8125 2.5GbE Controller'),
    ({'ID_VENDOR': 'Realtek', 'ID_MODEL': '802.11ac_NIC'}, 'rtw_8822bu', 'Realtek 8822BU'),
    ({'ID_VENDOR': '0bda', 'ID_MODEL': '8156'}, 'r8152', None),
    ({}, None, None)])
def test_product_names(udev, driver, want):
    assert parse._product(udev, driver) == want


# -------------------------------------------------------------------- nodes

MACHINES = [{'id': 'pi', 'display_name': 'Garage Pi', 'host': '192.168.1.113', 'alt_hosts': ['192.168.1.112'], 'ssh_user': 'me'},
            {'id': 'mini', 'display_name': 'Mini PC', 'host': '192.168.1.130', 'ssh_user': 'me'}]
LOCAL = PI.replace('@host pi', '@host here').replace('192.168.1.113/24', '192.168.1.45/24').replace(
    '192.168.1.112/24', '192.168.1.44/24').replace('100.64.0.13', '100.64.0.1')


def ts_status(*peers):
    return {'Self': {'UserID': 1}, 'Peer': {str(i): {
        'OS': 'linux', 'UserID': 1, 'Online': True, **p,
        'DNSName': f"{p['name']}.tail.ts.net.", 'TailscaleIPs': [p['ip'], 'fd7a::1']} for i, p in enumerate(peers)}}


class World:
    """Machines that answer (or don't) without a network."""

    def __init__(self, tmp_path, machines=MACHINES, status=None):
        self.answers = {'local': LOCAL, '192.168.1.113': PI, '192.168.1.130': MINI}     # host -> probe | (rc, stderr)
        self.asked = []
        self.machines, self.status = [dict(m) for m in machines], status
        self.store = Store(str(tmp_path / 'iperf.json'), str(tmp_path / 'state.json'))
        self.changes = 0
        self.nodes = Nodes(self.store, on_change=self._changed, spawn=lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start(),
                           sleep=lambda s: time.sleep(0.002), run=self._run, machines=lambda: self.machines,
                           status=lambda: self.status, find_host=self._find, user='me', hostname='here')

    def _changed(self):
        self.changes += 1

    def _find(self, machine, retries=1):
        return next((h for h in (machine['host'], *machine.get('alt_hosts', [])) if h in self.answers), None)

    def _run(self, cmd, **kw):
        host = 'local' if cmd == ['bash', '-s'] else next(c for c in cmd if '@' in c).split('@')[1]
        self.asked.append((host, cmd))
        got = self.answers.get(host, (255, f'ssh: connect to host {host} port 22: Connection timed out'))
        if isinstance(got, str):
            return subprocess.CompletedProcess(cmd, 0, got, '')
        return subprocess.CompletedProcess(cmd, got[0], '', got[1])

    def look(self, force=False):
        assert self.nodes.refresh(force)
        until(lambda: not self.nodes.looking and not any(n.busy for n in self.nodes.all()))
        return self.nodes

    def hosts(self):
        return sorted(h for h, _ in self.asked)

    def public(self):
        return {n['id']: n for n in self.nodes.public()}


def until(cond, timeout=10):
    end = time.time() + timeout
    while not cond():
        assert time.time() < end, 'timed out'
        time.sleep(0.002)


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_looks_at_every_machine_once_a_minute(world, monkeypatch):
    world.look()
    assert world.hosts() == ['192.168.1.113', '192.168.1.130', 'local']
    got = world.public()
    assert {k: (n['name'], n['state'], n['source']) for k, n in got.items()} == {
        'local': ('here', 'ready', 'local'), 'rm:pi': ('Garage Pi', 'ready', 'machine'), 'rm:mini': ('Mini PC', 'ready', 'machine')}
    world.look()
    assert len(world.asked) == 3                    # still fresh
    monkeypatch.setattr(nodes_mod, 'FRESH_S', 0)
    world.look()
    assert len(world.asked) == 6


def test_page_gets_no_hardware_addresses(world):
    text = json.dumps(world.look().public())
    assert '02:00:00' not in text and 'HomeWiFi' not in text and 'bssid' not in text


def test_which_adapters_reach_which(world):
    world.look()
    here = {a['name']: a['reaches'] for a in world.public()['local']['adapters']}
    lan = ['rm:pi/wlan1', 'rm:pi/wlan0', 'rm:mini/wlx020000000130']
    assert here == {'wlan1': lan, 'wlan0': lan, 'tailscale0': ['rm:pi/tailscale0', 'rm:mini/tailscale0']}


def test_same_numbers_behind_another_router_is_another_network(world):
    world.answers['192.168.1.113'] = PI.replace('02:00:00:00:00:01', '02:00:00:00:00:02')
    world.look()
    here = world.public()['local']['adapters'][0]['reaches']
    assert here == ['rm:mini/wlx020000000130']


def test_wsl_behind_windows_can_only_be_the_client(tmp_path):
    w = World(tmp_path, [{'id': 'r16', 'host': '192.168.1.200', 'shell_type': 'wsl'}])
    w.answers['192.168.1.200'] = WSL
    w.look()
    wsl, here = w.nodes.get('rm:r16'), w.nodes.get('local')
    assert w.public()['rm:r16']['behind_nat']
    eth, wlan = wsl.facts['adapters'][0], here.facts['adapters'][0]
    assert linked(wsl, eth, here, wlan) and not linked(here, wlan, wsl, eth)
    cmd = next(c for h, c in w.asked if h == '192.168.1.200')
    assert cmd[-1] == 'me@192.168.1.200'            # its login shell reads the script: no command


def test_cmd_shell_is_never_asked(tmp_path):
    w = World(tmp_path, [{'id': 'win', 'host': '192.168.1.113', 'shell_type': 'cmd'}])
    w.look(force=True)
    assert w.hosts() == ['local'] and w.public()['rm:win']['state'] == 'error'


def test_only_your_own_tailscale_machines():
    status = ts_status({'name': 'cabin', 'ip': '100.64.0.20'}, {'name': 'friend', 'ip': '100.64.0.21', 'UserID': 2},
                       {'name': 'tagged', 'ip': '100.64.0.22', 'UserID': 9, 'Tags': ['tag:server']},
                       {'name': 'shared', 'ip': '100.64.0.23', 'ShareeNode': True}, {'name': 'phone', 'ip': '100.64.0.24', 'OS': 'iOS'})
    assert [p['name'] for p in own_peers(status)] == ['cabin', 'tagged']
    assert own_peers(None) == [] and own_peers({}) == []


def test_a_machine_thats_also_on_tailscale_is_one(tmp_path):
    # `pi` by the address it turned out to have, `mini-pc` by its name; `cabin` is new
    w = World(tmp_path, status=ts_status({'name': 'raspberrypi', 'ip': '100.64.0.13'}, {'name': 'mini-pc', 'ip': '100.64.0.99'},
                                         {'name': 'cabin', 'ip': '100.64.0.20'}, {'name': 'gone', 'ip': '100.64.0.28', 'Online': False}))
    w.answers['192.168.1.130'] = (255, 'me@192.168.1.130: Permission denied (publickey).')
    w.answers['100.64.0.20'] = (255, 'me@100.64.0.20: Permission denied (publickey,password).')
    w.look()
    got = w.public()
    assert set(got) == {'local', 'rm:pi', 'rm:mini', 'ts:cabin'}
    assert got['ts:cabin']['state'] == 'login' and '“me”' in got['ts:cabin']['message']
    assert got['ts:cabin']['login'] == {'user': 'me', 'port': 22, 'host': '100.64.0.20'}


def test_the_config_can_name_its_tailscale_machine(tmp_path):
    w = World(tmp_path, [{**MACHINES[1], 'tailscale': 'odd-name'}], ts_status({'name': 'odd-name', 'ip': '100.64.0.99'}))
    w.look()
    assert set(w.public()) == {'local', 'rm:mini'}


def test_away_from_the_lan_it_answers_on_tailscale(tmp_path):
    w = World(tmp_path, [{'id': 'pi', 'host': '192.168.1.113'}], ts_status({'name': 'pi', 'ip': '100.64.0.13'}))
    del w.answers['192.168.1.113']
    w.answers['100.64.0.13'] = PI
    w.look()                                        # the first look comes before Tailscale's answer
    w.look(force=True)
    assert w.public()['rm:pi']['state'] == 'ready' and w.nodes.get('rm:pi').host == '100.64.0.13'


def test_a_refused_login_isnt_tried_again_by_itself(world, monkeypatch):
    monkeypatch.setattr(nodes_mod, 'FRESH_S', 0)
    world.answers['192.168.1.113'] = (255, 'me@192.168.1.113: Permission denied (publickey).')
    world.look()
    world.look()
    world.look()
    assert world.hosts().count('192.168.1.113') == 1
    world.look(force=True)
    assert world.hosts().count('192.168.1.113') == 2


@pytest.mark.parametrize('stderr, state, words', [
    ('ssh: connect to host x port 22: Connection refused', 'login', 'isn’t taking SSH connections on port 22'),
    ('ssh: connect to host x port 22: No route to host', 'offline', None),
    ('@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@\nHost key verification failed.', 'error', 'different SSH host key'),
    ('Warning: Permanently added x\nsome odd failure', 'error', 'some odd failure'),
    ('', 'error', 'something unexpected')])
def test_what_a_refusal_means(world, stderr, state, words):
    world.answers['192.168.1.113'] = (255, stderr)
    world.look()
    n = world.public()['rm:pi']
    assert n['state'] == state
    assert (words in n['message']) if words else n['message'] is None


def test_without_iperf3(world):
    world.answers['192.168.1.113'] = PI.replace('@iperf iperf 3.12 (cJSON 1.7.15)', '@iperf ')
    world.look()
    n = world.public()['rm:pi']
    assert n['state'] == 'no_iperf' and 'sudo apt install iperf3' in n['message'] and n['adapters']


def test_set_login(world):
    world.answers['192.168.1.113'] = (255, 'Permission denied')
    world.look()
    world.answers['192.168.1.113'] = PI
    world.nodes.set_login('rm:pi', ' admin ', '2222')
    until(lambda: world.nodes.get('rm:pi').state == 'ready')
    cmd = world.asked[-1][1]
    assert 'admin@192.168.1.113' in cmd and cmd[cmd.index('-p') + 1] == '2222'
    assert json.loads(pathlib.Path(world.store.config_path).read_text()) == {'logins': {'rm:pi': {'ssh_user': 'admin', 'ssh_port': 2222}}}


@pytest.mark.parametrize('node, user, port', [
    ('rm:pi', '', 22), ('rm:pi', '-oProxyCommand=reboot', 22), ('rm:pi', 'a b', 22), ('rm:pi', 'x@y', 22), ('rm:pi', 'me', 0),
    ('rm:pi', 'me', 70000), ('rm:pi', 'me', 'ssh'), ('local', 'me', 22), ('nope', 'me', 22)])
def test_set_login_refuses(world, node, user, port):
    with pytest.raises(NodeError):
        world.nodes.set_login(node, user, port)
    assert not pathlib.Path(world.store.config_path).exists() and not world.asked


def test_ssh_never_prompts():
    cmd = ssh_command('h', 'u', 2200, key='/k')
    assert 'BatchMode=yes' in cmd and cmd[-2:] == ['u@h', 'bash -s'] and cmd[cmd.index('-i') + 1] == '/k'


def test_a_broken_config_is_never_overwritten(world):
    path = pathlib.Path(world.store.config_path)
    path.write_text('{oops')
    with pytest.raises(ValueError, match='isn’t valid JSON'):
        world.nodes.set_login('rm:pi', 'me', 22)
    assert path.read_text() == '{oops' and world.store.logins() == {}


# ------------------------------------------------------------------- a test

def interval(start, end, mbps, tail=''):
    return f'[  5]   {start:.2f}-{end:.2f}   sec  1.00 MBytes  {mbps} Mbits/sec  {tail}'


def client_says(phases=('up', 'down'), seconds=5, mbps=(236, 280)):
    out = ['@idle', '64 bytes from x: icmp_seq=1 ttl=64 time=3.0 ms', '64 bytes from x: icmp_seq=2 ttl=64 time=5.0 ms']
    for p, rate in zip(phases, mbps):
        out.append(f'@phase {p}')
        out.append('64 bytes from x: icmp_seq=1 ttl=64 time=12.0 ms')
        out += [interval(i / 2, i / 2 + .5, (342 if p == 'up' else 270) + i, '0  300 KBytes' if p == 'up' else '') for i in range(seconds * 2)]
        out += [interval(0, seconds, rate + 2, '7             sender'), interval(0, seconds, rate, 'receiver'), '@rc 0']
    return out + ['@end']


SERVER = ['@port 5201', '-----', 'Server listening on 5201 (test #1)', '-----']


class FakeSession:
    """A session whose words are given: a list per role, or a function of the
    script. `up`'s intervals come from the server, once the client is on them."""
    server, client = SERVER, client_says()
    live = [interval(i / 2, i / 2 + .5, 230 + i) for i in range(10)] + [interval(5, 5.01, 9)]
    all = []
    hold = False        # stays open after its last word

    def __init__(self, cmd, script):
        self.cmd, self.script, self.closed, self.killed = cmd, script, False, False
        self.role = 'server' if ' -s ' in script else 'client'
        self.queue, self.sent, self.gave = list(getattr(type(self), self.role)), [], False
        self.ended = False
        type(self).all.append(self)

    def read(self):
        if self.role == 'client':       # a few lines a look, so the server's arrive during `up`
            out, self.queue = self.queue[:4], self.queue[4:]
            self.sent += out
            self.ended = not self.queue and not self.hold
            return out
        out, self.queue = self.queue, []
        cli = next((s for s in type(self).all if s.role == 'client'), None)
        if cli and '@phase up' in cli.sent and not self.gave:
            self.gave = True
            out = out + self.live
        return out

    def close(self):
        self.closed = True
        self.ended = True

    def kill(self):
        self.killed = True


class Bench:
    def __init__(self, world, **words):
        world.look()
        self.session = type('S', (FakeSession,), {'all': [], **words})
        self.world, self.seen = world, []
        self.runner = Runner(world.nodes, world.store, emit=lambda r: self.seen.append(json.loads(json.dumps(r))),
                             spawn=lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start(),
                             sleep=lambda s: time.sleep(0.001), session=self.session)

    def go(self, **req):
        self.runner.start({'client': 'local', 'server': 'rm:pi', 'seconds': 5, **req})
        until(lambda: self.seen[-1]['finished_at'] and self.seen[-1]['id'] == self.runner.run['id'])    # the last word is out
        return self.runner.run


def test_both_ways(world):
    b = Bench(world)
    run = b.go()
    assert (run['state'], run['error'], run['port']) == ('done', None, 5201)
    up, down = run['phases']
    # live numbers are the receiving end's: the server's going up, the client's coming down
    assert up['samples'] == [230 + i for i in range(10)] and down['samples'] == [270 + i for i in range(10)]
    # and the final ones iperf3's own
    assert (up['mbps'], up['retransmits'], up['congestion'], up['ping_loaded']) == (236, 7, 'cubic', 12)
    assert (down['mbps'], down['state']) == (280, 'done')
    assert run['ping_idle'] == 4 and run['shared_air'] is True and run['tailscale'] is None
    assert [r['state'] for r in b.seen][0] == 'starting' and b.seen[-1]['state'] == 'done'
    assert all(s.closed for s in b.session.all)
    assert [h['id'] for h in world.store.history()] == [run['id']]
    assert '02:00:00' not in json.dumps(run)


def test_what_runs_where(world):
    b = Bench(world)
    b.go(client='rm:mini', server='rm:pi', server_adapter='wlan0', streams=1, congestion='cubic')
    srv, cli = b.session.all
    assert 'me@192.168.1.113' in srv.cmd and 'me@192.168.1.130' in cli.cmd
    assert 'iperf3 -s -p $p -B 192.168.1.112%wlan0 -i 0.5 -f m --forceflush' in srv.script
    want = 'iperf3 -c 192.168.1.112 -p 5201 -t 5 -i 0.5 -f m --forceflush --connect-timeout 5000 -B 192.168.1.130%wlx020000000130 -C cubic'
    assert want + '\n' in cli.script and want + ' -R\n' in cli.script
    assert 'ping -n -I wlx020000000130' in cli.script and 'tailscale' not in cli.script.replace('tailscale0', '')


def test_over_tailscale(world):
    words = client_says()[:-1] + ['@tspath', 'pong from pi (100.64.0.13) via DERP(sea) in 95ms', '@end']
    b = Bench(world, client=words)
    run = b.go(client_adapter='tailscale0')
    assert run['server']['adapter']['name'] == 'tailscale0' and run['tailscale'] == {'type': 'relay', 'relay': 'sea'}
    assert run['shared_air'] is False and 'tailscale ping' in b.session.all[1].script


def test_the_usual_port_is_taken(world):
    b = Bench(world, server=['@port 5201', 'iperf3: error - unable to start listener for connections: Address already in use',
                             'iperf3: exiting', '@port 5202', 'Server listening on 5202 (test #1)'])
    assert b.go()['port'] == 5202
    assert ' -p 5202 ' in b.session.all[1].script


@pytest.mark.parametrize('words, why', [
    ({'client': ['@idle', '@phase up', 'iperf3: error - unable to connect to server: Connection refused', '@rc 1', '@end']},
     'here couldn’t reach Garage Pi on port 5201. A firewall on Garage Pi may be blocking it'),
    ({'client': ['me@x: Permission denied (publickey).']}, 'Couldn’t sign in to here: me@x: Permission denied'),
    ({'client': ['@idle', '@phase up', interval(0, .5, 100)]}, 'The connection to here closed during the test.'),
    ({'client': ['@idle', '@phase up', '@rc 0', '@end']}, 'finished without a result'),
    ({'server': ['@port 5201', 'iperf3: error - unable to start listener for connections: Cannot assign requested address', '@end']},
     'iperf3 couldn’t start on Garage Pi: unable to start listener')])
def test_ways_to_fail(world, words, why):
    b = Bench(world, **words)
    run = b.go(direction='up')
    assert run['state'] == 'failed' and why in run['error'], run['error']
    assert all(s.closed for s in b.session.all) and world.store.history() == []
    assert not b.runner.active and b.seen[-1]['state'] == 'failed'


def test_server_refuses_the_login(world):
    b = Bench(world, server=['me@192.168.1.113: Permission denied (publickey).'])
    b.session.ended = property(lambda s: True, lambda s, v: None)
    run = b.go()
    assert run['error'] == 'Couldn’t sign in to Garage Pi: me@192.168.1.113: Permission denied (publickey).'
    assert len(b.session.all) == 1


def test_one_at_a_time_and_stop(world):
    b = Bench(world, client=client_says()[:9], hold=True)
    run = b.runner.start({'client': 'local', 'server': 'rm:pi'})
    until(lambda: run['state'] == 'running')
    with pytest.raises(RunError) as e:
        b.runner.start({'client': 'rm:mini', 'server': 'rm:pi'})
    assert e.value.status == 409 and b.runner.run is run
    assert b.runner.cancel()
    until(lambda: run['finished_at'])
    assert (run['state'], run['error']) == ('cancelled', None) and all(s.closed for s in b.session.all)
    assert world.store.history() == [] and b.runner.cancel() is False


def test_a_dead_connection_is_killed(world):
    b = Bench(world)
    b.session.close = lambda self: setattr(self, 'closed', True)
    b.session.ended = property(lambda s: False, lambda s, v: None)
    b.go()
    until(lambda: all(s.killed for s in b.session.all))


@pytest.mark.parametrize('req, why', [
    ({'server': 'nope'}, 'Pick two machines'), ({'server': 'local'}, 'two different'), ({'seconds': 7}, 'seconds must be'),
    ({'seconds': 3600}, 'seconds must be'), ({'streams': 100}, 'streams must be'), ({'streams': True}, 'streams must be'),
    ({'direction': 'sideways'}, 'direction must be'), ({'congestion': 'bbr'}, 'can’t use bbr'),
    ({'congestion': 'cubic; reboot'}, 'can’t use'), ({'client_adapter': 'wlan0', 'server_adapter': 'tailscale0'}, 'aren’t on the same network'),
    ({'client_adapter': 'eth9'}, 'aren’t on the same network')])
def test_requests_refused(world, req, why):
    b = Bench(world)
    with pytest.raises(RunError, match=why):
        b.runner.start({'client': 'local', 'server': 'rm:pi', **req})
    assert not b.session.all and b.runner.run is None


def test_congestion_only_needs_to_suit_who_sends(world):
    # bbr on the mini, not on the Pi: fine as long as only the mini sends
    b = Bench(world, client=client_says(('up',)))
    run = b.go(client='rm:mini', direction='up', congestion='bbr')
    assert run['state'] == 'done' and run['phases'][0]['congestion'] == 'bbr'
    with pytest.raises(RunError, match='Garage Pi can’t use bbr'):
        b.runner.start({'client': 'rm:mini', 'server': 'rm:pi', 'congestion': 'bbr'})


def test_no_shared_network_and_windows_nat(tmp_path):
    w = World(tmp_path, [{'id': 'r16', 'display_name': 'R16', 'host': '192.168.1.200', 'shell_type': 'wsl'}])
    w.answers['192.168.1.200'] = WSL
    b = Bench(w)
    with pytest.raises(RunError, match='R16 is behind Windows.*Swap the two'):
        b.runner.start({'client': 'local', 'server': 'rm:r16'})
    b.go(client='rm:r16', server='local', direction='down')
    assert ' -B ' not in b.session.all[1].script    # Windows picks the way out


def test_an_old_look_is_taken_again_before_a_test(world, monkeypatch):
    b = Bench(world)
    # its address has moved since
    world.answers['192.168.1.113'] = PI.replace('192.168.1.113/24', '192.168.1.114/24')
    world.nodes.get('rm:pi').looked_at = 0
    b.go()
    assert '-c 192.168.1.114 ' in b.session.all[1].script
    # or it's gone
    del world.answers['192.168.1.113']
    world.nodes.get('rm:pi').looked_at = 0
    run = b.go()
    assert run['state'] == 'failed' and run['error'] == 'Garage Pi isn’t ready for a test.'


def test_history_is_capped(world):
    for i in range(MAX_HISTORY + 5):
        world.store.add_history({'id': str(i)})
    got = world.store.history()
    assert len(got) == MAX_HISTORY and got[0]['id'] == str(MAX_HISTORY + 4)
    world.store.clear_history()
    assert world.store.history() == []


# ----------------------------------------------------------- real processes

def procs(marker):
    out = subprocess.run(['pgrep', '-f', marker], capture_output=True, text=True).stdout.split()
    return [p for p in out if pathlib.Path(f'/proc/{p}').exists()]


# As ssh is to a machine: all the shell there has of us is this one process.
RELAY = ['bash', '-c', 'exec cat > >(exec bash -s)']


@pytest.mark.parametrize('how', ['close', 'cut', 'end'])
def test_a_job_leaves_nothing_behind(how):
    """Ended nicely, its connection cut, or run to its end: the commands it
    started (in the background too) go with it."""
    a, b = f'3{time.time_ns() % 10 ** 6:06d}.5', f'4{time.time_ns() % 10 ** 6:06d}.5'
    body = f'sleep {a} &\necho started\n' + ('echo "@end"' if how == 'end' else f'sleep {b}')
    s = Session(RELAY, scripts.job(body, 60))
    got = []
    until(lambda: got.extend(s.read()) or 'started' in got)
    assert procs(f'sleep {a}')
    if how == 'cut':
        s._proc.kill()          # we never got to close anything
    else:
        s.close()
    until(lambda: not procs(f'sleep {a}') and not procs(f'sleep {b}'))
    until(lambda: s.ended)


def test_a_job_has_a_time_limit():
    a = f'3{time.time_ns() % 10 ** 6:06d}.25'
    s = Session(['bash', '-s'], scripts.job(f'echo started\nsleep {a}', 1))
    until(lambda: not s.ended and procs(f'sleep {a}'))
    until(lambda: not procs(f'sleep {a}'), 6)      # with its connection still open
    s.close()
    until(lambda: s.ended)


def test_a_command_that_isnt_there():
    s = Session(['/no/such/ssh'], 'x')
    until(lambda: s.ended)
    assert 'No such file' in s.read()[0]


@pytest.mark.skipif(not shutil.which('iperf3') or not shutil.which('ping'), reason='iperf3 or ping not installed')
def test_the_real_thing_over_loopback(tmp_path):
    """Both scripts, the real iperf3, the real parser; only the machines are made up."""
    lo = PI.split('@route')[0] + ('@route default via 127.0.0.1 dev lo\n@if lo\n@addr 127.0.0.1/8\n@mtu 65536\n@physical 1\n@done\n')
    w = World(tmp_path, [{'id': 'pi', 'display_name': 'Pi', 'host': '192.168.1.113'}])
    w.answers = {'local': lo, '192.168.1.113': lo}
    w.look()
    w.nodes.command = lambda node: ['bash', '-s']
    seen = []
    r = Runner(w.nodes, w.store, emit=lambda run: seen.append(sum(len(p['samples']) for p in run['phases'])),
               spawn=lambda f, *a: threading.Thread(target=f, args=a, daemon=True).start())
    run = r.start({'client': 'local', 'server': 'rm:pi', 'seconds': 5, 'streams': 2})
    until(lambda: run['finished_at'], 40)
    assert (run['state'], run['error']) == ('done', None)
    for p in run['phases']:
        assert 8 <= len(p['samples']) <= 11 and p['mbps'] > 100 and p['retransmits'] is not None, p
        assert min(p['samples']) < p['mbps'] < max(p['samples']) * 1.05
    assert run['ping_idle'] is not None and len(set(seen)) > 10      # it came live
    until(lambda: not procs(f'iperf3 -s -p {run["port"]} -B 127.0.0.1'))


# ------------------------------------------------------------------- routes

@pytest.fixture
def api(client, tmp_path, monkeypatch):
    import routes.iperf_api as mod
    from iperf.service import Service

    w = World(tmp_path)
    w.look()
    svc = Service.__new__(Service)
    svc.store, svc.nodes = w.store, w.nodes
    svc.runner = Runner(w.nodes, w.store, spawn=lambda f, *a: None)     # planned, never run
    monkeypatch.setattr(mod, 'service', lambda: svc)
    client.world, client.svc = w, svc
    return client


def test_state_asks_no_machine_anything(api):
    n = len(api.world.asked)
    body = api.get('/api/iperf').get_json()
    assert set(body) == {'nodes', 'looking', 'run', 'history'} and body['run'] is None and body['looking'] is False
    assert len(api.world.asked) == n


def test_page_carries_its_state(api, monkeypatch):
    monkeypatch.setitem(api.application.jinja_env.globals, 'versioned_static', lambda f: f'/static/{f}')
    html = api.get('/iperf').get_data(as_text=True)
    assert 'Speed test' in html and '"/api/iperf"' in html and 'Garage Pi' in html


def test_run_routes(api):
    assert api.post('/api/iperf/cancel', json={}).get_json() == {'cancelled': False}
    r = api.post('/api/iperf/run', json={'client': 'local', 'server': 'local'})
    assert (r.status_code, r.get_json()['error']) == (400, 'Pick two different machines.')
    assert api.post('/api/iperf/run', data='x').status_code == 400
    r = api.post('/api/iperf/run', json={'client': 'local', 'server': 'rm:pi'})
    assert r.status_code == 202 and r.get_json()['state'] == 'starting'
    assert api.post('/api/iperf/run', json={'client': 'local', 'server': 'rm:pi'}).status_code == 409
    assert api.post('/api/iperf/cancel', json={}).get_json() == {'cancelled': True}


def test_login_look_and_history_routes(api):
    assert api.put('/api/iperf/nodes/rm:pi/login', json={'user': '-oX', 'port': 22}).status_code == 400
    assert api.put('/api/iperf/nodes/rm:pi/login', json={'user': ['x']}).status_code == 400
    assert api.put('/api/iperf/nodes/rm:pi/login', json={'user': 'me', 'port': 22}).status_code == 202
    until(lambda: api.world.nodes.get('rm:pi').state == 'ready')
    pathlib.Path(api.world.store.config_path).write_text('{oops')
    assert api.put('/api/iperf/nodes/rm:pi/login', json={'user': 'me'}).status_code == 409
    assert api.post('/api/iperf/look', json={'force': True}).status_code == 202
    api.world.store.add_history({'id': 'x'})
    assert api.delete('/api/iperf/history').get_json() == {'history': []} and api.world.store.history() == []


def test_other_sites_cant_start_a_test(api):
    for call in (api.post('/api/iperf/run', json={'client': 'local', 'server': 'rm:pi'}, headers={'Sec-Fetch-Site': 'cross-site'}),
                 api.put('/api/iperf/nodes/rm:pi/login', json={'user': 'x'}, headers={'Sec-Fetch-Site': 'cross-site'})):
        assert call.status_code == 403
    assert api.svc.runner.run is None
