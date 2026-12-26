"""The machines a test can run between, and what's known of each.

Where they come from: this one, the dashboard's remote machines, and your own
machines on Tailscale (this account's or tagged; never someone else's that was
shared with you). A machine that's both is one: matched by name, or by the
Tailscale address it turns out to have.

What's known comes from one look over SSH (scripts.PROBE), kept a minute. A
machine that refuses the login isn't asked again until someone says to: a page
left open mustn't look like someone guessing passwords.
"""
import ipaddress
import json
import re
import threading
import time

from config_loader import get_all_remote_machines
from utils.remote_machine_utils import find_machine_host, resolve_hosts
from utils.subprocess_helper import run as _run

from . import parse, scripts

FRESH_S = 60
PROBE_TIMEOUT_S = 25
_SHELLS = ('linux', 'wsl')
_USER = re.compile(r'^[A-Za-z_][A-Za-z0-9_.-]{0,63}$')
_TS_OS = {'linux', 'macOS', 'windows'}      # phones and tablets take no SSH


class NodeError(ValueError):
    """Something to tell the person asking."""


def ssh_command(host, user, port=22, key=None, shell='linux'):
    """ssh to a shell reading its script from stdin. WSL behind Windows' sshd
    takes no command, but its login shell reads stdin just as well."""
    cmd = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', '-o', 'StrictHostKeyChecking=accept-new',
           '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3', '-p', str(port)]
    if key:
        cmd += ['-i', key]
    cmd.append(f'{user}@{host}')
    return cmd if shell == 'wsl' else cmd + ['bash -s']


def tailscale_status():
    """`tailscale status --json`, or None (not installed, not running)."""
    try:
        r = _run(['tailscale', 'status', '--json'], capture_output=True, text=True, timeout=6)
        return json.loads(r.stdout) if r.returncode == 0 else None
    except Exception:
        return None


def own_peers(status):
    """[{name, ip, os, online}] of your own other machines."""
    me = (status or {}).get('Self') or {}
    out = []
    for p in ((status or {}).get('Peer') or {}).values():
        if p.get('OS') not in _TS_OS or p.get('ShareeNode') or not (p.get('UserID') == me.get('UserID') or p.get('Tags')):
            continue
        ip = next((a for a in p.get('TailscaleIPs') or [] if ':' not in a), None)
        name = (p.get('DNSName') or p.get('HostName') or '').split('.')[0]
        if ip and re.match(r'^[A-Za-z0-9-]{1,63}$', name):
            out.append({'name': name, 'ip': ip, 'os': p['OS'], 'online': bool(p.get('Online'))})
    return sorted(out, key=lambda p: p['name'])


def _slug(s):
    return re.sub(r'[^a-z0-9]+', '', str(s or '').lower())


class Node:
    def __init__(self, node_id, name, source):
        self.id, self.name, self.source = node_id, name, source     # 'local' | 'machine' | 'tailnet'
        self.machine = None         # its remote-machine config
        self.peer = None            # its Tailscale entry
        self.host = None            # the address its SSH last answered at
        self.state = 'checking'     # ready | checking | offline | login | no_iperf | error
        self.message = None
        self.facts = None
        self.looked_at = 0.0
        self.busy = False

    def login(self, saved, default_user):
        saved = saved or {}
        m = self.machine or {}
        user = saved.get('ssh_user') or m.get('ssh_user') or default_user
        port = saved.get('ssh_port') or m.get('ssh_port') or 22
        return {'user': user, 'port': port, 'key': m.get('ssh_key'),
                # another port is another SSH server, inside WSL rather than in front of it
                'shell': 'linux' if saved.get('ssh_port') else m.get('shell_type', 'linux')}

    @property
    def nat(self):
        """The address of the Windows machine a WSL shell sits behind: WSL gets
        out through it, but nothing gets in."""
        f = self.facts
        if not f or not f['wsl'] or not self.host or any(a['addr'] == self.host for a in f['adapters']):
            return None
        return self.host


def linked(client, c, server, s):
    """Can adapter `c` of `client` reach adapter `s` of `server`?"""
    if client.id == server.id:
        return False
    if 'tailscale' in (c['kind'], s['kind']):
        return c['kind'] == s['kind']
    if server.nat:
        return False
    if client.nat:
        try:
            return ipaddress.ip_address(client.nat) in ipaddress.ip_network(s['net'])
        except ValueError:
            return False
    # Two homes can both be 192.168.1.x: the router's own address tells them apart
    return c['net'] == s['net'] and not (c['gw'] and s['gw'] and c['gw'] != s['gw'])


class Nodes:
    def __init__(self, store, on_change=lambda: None, spawn=None, sleep=time.sleep, run=_run,
                 machines=get_all_remote_machines, status=tailscale_status, find_host=find_machine_host,
                 user=None, hostname=None):
        import getpass
        import socket
        self._store, self._on_change, self._spawn, self._sleep, self._run = store, on_change, spawn, sleep, run
        self._machines, self._status, self._find_host = machines, status, find_host
        self._user = user or getpass.getuser()
        self._lock = threading.Lock()
        self._nodes = {}
        self._peers = []
        self._asked_peers = False
        self._refreshing = False
        self._local = Node('local', hostname or socket.gethostname(), 'local')
        self._sync()

    # ---------------------------------------------------------- the list

    def _sync(self):
        """Bring the list in line with the config and the last Tailscale status."""
        try:
            machines = [m for m in self._machines() if m.get('id')]
        except Exception as e:
            print(f'iperf: remote machines unreadable: {e}')
            machines = []
        logins = self._store.logins()
        with self._lock:
            old, new = self._nodes, {'local': self._local}
            for m in machines:
                nid = f"rm:{m['id']}"
                n = old.get(nid) or Node(nid, '', 'machine')
                n.name, n.machine, n.peer = m.get('display_name') or m['id'], m, None
                if m.get('shell_type', 'linux') not in _SHELLS:
                    n.state, n.message = 'error', 'Its shell is Windows’ own (cmd). A test needs Linux, macOS or WSL.'
                new[nid] = n
            mine = [n for n in new.values() if n.source != 'local']
            for p in self._peers:
                match = next((n for n in mine if self._same(n, p)), None)
                if match:
                    match.peer = p
                    continue
                nid = f"ts:{p['name']}"
                n = old.get(nid)
                # an offline one is only worth a line if it's been used
                if not p['online'] and nid not in logins and not (n and n.facts):
                    continue
                n = n or Node(nid, p['name'], 'tailnet')
                n.peer = p
                new[nid] = n
            self._nodes = new

    @staticmethod
    def _same(node, peer):
        m = node.machine
        if m.get('tailscale'):
            return m['tailscale'] in (peer['name'], peer['ip'])
        if node.facts:
            own = [a['addr'] for a in node.facts['adapters'] if a['kind'] == 'tailscale']
            if own:
                return peer['ip'] in own
        return peer['ip'] in resolve_hosts(m) or _slug(peer['name']) in (_slug(m.get('id')), _slug(m.get('display_name')))

    def get(self, node_id):
        with self._lock:
            return self._nodes.get(node_id)

    def all(self):
        with self._lock:
            return list(self._nodes.values())

    def command(self, node):
        """How to get a shell on it (a list), at the address it last answered at."""
        if node.source == 'local':
            return ['bash', '-s']
        lg = node.login(self._store.logins().get(node.id), self._user)
        return ssh_command(node.host, lg['user'], lg['port'], lg['key'], lg['shell'])

    # ------------------------------------------------------------ looking

    def refresh(self, force=False):
        """Look at every machine that hasn't been looked at lately, in the
        background. `force`: at all of them, also those that refused a login."""
        with self._lock:
            if self._refreshing:
                return False
            self._refreshing = True
        self._spawn(self._refresh, force)
        return True

    def _refresh(self, force):
        try:
            self._sync()
            # The configured machines first: one may turn out to be a Tailscale
            # machine too, which then needs no look (or line) of its own.
            self._look_at([n for n in self.all() if n.source != 'tailnet'], force)
            status = self._status()
            self._peers = own_peers(status)
            self._asked_peers = True
            self._sync()
            self._on_change()
            self._look_at([n for n in self.all() if n.source == 'tailnet'], force)
        finally:
            with self._lock:
                self._refreshing = False
            self._on_change()

    def _due(self, n, force):
        if n.busy or (n.machine and n.machine.get('shell_type', 'linux') not in _SHELLS):
            return False
        return force or (n.state != 'login' and time.time() - n.looked_at > FRESH_S)

    def _look_at(self, nodes, force):
        nodes = [n for n in nodes if self._due(n, force)]
        for n in nodes:
            n.busy = True
            self._spawn(self.look, n)
        if nodes:
            self._on_change()
        while any(n.busy for n in nodes):
            self._sleep(0.05)

    def look(self, node):
        """One look at a machine: where it answers, what its network is."""
        node.busy = True
        try:
            node.state, node.message, facts = self._look(node)
            node.facts = facts or (node.facts if node.state == 'offline' else None)
        except Exception as e:
            node.state, node.message = 'error', str(e) or type(e).__name__
        finally:
            node.looked_at = time.time()
            node.busy = False
            self._on_change()
        return node.state == 'ready'

    def _look(self, node):
        lg = node.login(self._store.logins().get(node.id), self._user)
        if node.source == 'machine':
            host = self._find_host({**node.machine, 'ssh_port': lg['port']}, retries=1)
            if not host and node.peer and node.peer['online']:
                host = node.peer['ip']                  # not on this LAN right now, but on Tailscale
            if not host:
                return 'offline', None, None
            node.host = host
        elif node.source == 'tailnet':
            if not node.peer['online']:
                return 'offline', None, None
            node.host = node.peer['ip']
        r = self._run(self.command(node), input=scripts.PROBE, capture_output=True, text=True, timeout=PROBE_TIMEOUT_S)
        facts = parse.probe(r.stdout)
        if facts is None:
            return (*self._refusal(r.stderr, lg), None)
        if not facts['iperf']:
            how = 'brew install iperf3' if facts['os'] == 'macOS' else 'sudo apt install iperf3'
            return 'no_iperf', f'iperf3 isn’t installed there: {how}', facts
        return 'ready', None, facts

    @staticmethod
    def _refusal(stderr, lg):
        lines = [x.strip() for x in stderr.splitlines() if x.strip() and not x.startswith('Warning: Permanently added')]
        text = '\n'.join(lines)
        if 'REMOTE HOST IDENTIFICATION HAS CHANGED' in text or 'Host key verification failed' in text:
            return 'error', 'It answered with a different SSH host key than before, so it may not be the same machine.'
        if 'Permission denied' in text:
            return 'login', f"It refused the SSH login “{lg['user']}”."
        if re.search(r'Connection refused', text):
            return 'login', f"It isn’t taking SSH connections on port {lg['port']}."
        if re.search(r'timed out|No route to host|unreachable', text):
            return 'offline', None
        return 'error', lines[-1][:200] if lines else 'Its shell answered with something unexpected.'

    def set_login(self, node_id, user, port):
        """Save how to sign in to a machine and look at it again."""
        node = self.get(node_id)
        if not node or node.source == 'local':
            raise NodeError('No such machine.')
        user = (user or '').strip()
        if not _USER.match(user):
            raise NodeError('A user name is letters, digits, dots, dashes and underscores.')
        try:
            port = 22 if port in (None, '') else int(port)
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            raise NodeError('A port is a number from 1 to 65535.')
        own = (node.machine or {}).get('ssh_port', 22)
        login = {'ssh_user': user}
        if port != own or node.source == 'tailnet':
            login['ssh_port'] = port
        self._store.set_login(node_id, login)
        node.state, node.message = 'checking', None
        node.busy = True
        self._spawn(self.look, node)
        self._on_change()

    # ----------------------------------------------------------- for the page

    def public(self):
        """The machines as the page needs them. Each adapter lists the adapters
        (`node/name`) it can reach as the client; no hardware addresses."""
        nodes, logins = self.all(), self._store.logins()
        out = []
        for n in nodes:
            f = n.facts
            item = {'id': n.id, 'name': n.name, 'source': n.source, 'message': n.message, 'busy': n.busy,
                    # what's known stays on the page while it's looked at again
                    'state': 'checking' if n.busy and n.state != 'ready' else n.state,
                    'behind_nat': bool(n.nat), 'adapters': []}
            if n.source != 'local':
                lg = n.login(logins.get(n.id), self._user)
                item['login'] = {'user': lg['user'], 'port': lg['port'],
                                 'host': n.host or (n.peer or {}).get('ip') or next(iter(resolve_hosts(n.machine or {})), None)}
            if f:
                item.update({k: f[k] for k in ('os', 'model', 'iperf', 'cc', 'cc_allowed', 'qdisc', 'wsl')})
                for a in f['adapters']:
                    pub = {k: v for k, v in a.items() if k not in ('gw', 'gw_ip', 'metric', 'wifi')}
                    pub['wifi'] = {k: v for k, v in a['wifi'].items() if k != 'bssid'} if a['wifi'] else None
                    pub['reaches'] = [f"{o.id}/{b['name']}" for o in nodes if o.facts and o.state == 'ready'
                                      for b in o.facts['adapters'] if linked(n, a, o, b)]
                    item['adapters'].append(pub)
            out.append(item)
        return out

    @property
    def looking(self):
        return self._refreshing or not self._asked_peers
