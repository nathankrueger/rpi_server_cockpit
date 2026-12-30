"""One test at a time: a server on one machine, a client on the other.

One, because two at once would each measure the other. Everyone looking at the
page sees the same test.

The live numbers are the *receiving* end's: a sender counts what it hands to its
own buffers, which reads high at the start (342 Mbit/s against 236 in the first
half second of a real test). Going up the server receives, coming down the
client does, so both halves' output is read. The final numbers are iperf3's own
summary, the ones you'd get by hand.
"""
import statistics
import threading
import time
import uuid

from utils.remote_shell import Session

from . import parse, scripts
from .nodes import FRESH_S, NodeError, linked

SECONDS = (5, 10, 20, 30)
STREAMS = (1, 2, 4, 8)
DIRECTIONS = {'both': ('up', 'down'), 'up': ('up',), 'down': ('down',)}
TICK_S = 0.1            # how often new lines are looked for
CONNECT_S = 20          # for a session to say its first word
OVERHEAD_S = 25         # per test beyond the seconds of data


class RunError(ValueError):
    """Why a test can't start (`status`: the HTTP answer)."""

    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class TestFailed(Exception):
    """Why a running test ended without a result."""


def explain(text, run):
    """iperf3's words, in terms of these two machines."""
    server, client = run['server']['name'], run['client']['name']
    low = text.lower()
    if 'unable to connect' in low or 'connection refused' in low or 'timed out' in low or 'no route to host' in low:
        return (f'{client} couldn’t reach {server} on port {run["port"]}. A firewall on {server} may be blocking it; '
                f'swapping the two often works, since only the server has to let a connection in.')
    if 'server is busy' in low:
        return f'The iperf3 server on {server} is busy with another test.'
    return text


class Runner:
    def __init__(self, nodes, store, emit=lambda run: None, spawn=None, sleep=time.sleep, session=Session):
        self._nodes, self._store, self._emit = nodes, store, emit
        self._spawn, self._sleep, self._session = spawn, sleep, session
        self._lock = threading.Lock()
        self.run = None                 # the current or last one
        self._cancel = False

    @property
    def active(self):
        return bool(self.run) and self.run['state'] in ('starting', 'running')

    # ------------------------------------------------------------- starting

    def start(self, req):
        """Check a request and start it. Returns the run."""
        run, client, server = self._plan(req)
        with self._lock:
            if self.active:
                raise RunError('A test is already running.', 409)
            self.run, self._cancel = run, False
        self._emit(run)
        self._spawn(self._go, run, client, server, req)
        return run

    def cancel(self):
        if self.active:
            self._cancel = True
            return True
        return False

    def _plan(self, req):
        if not isinstance(req, dict):
            raise RunError('Expected a JSON object.')
        client, server = self._nodes.get(req.get('client')), self._nodes.get(req.get('server'))
        if not client or not server:
            raise RunError('Pick two machines.')
        if client is server:
            raise RunError('Pick two different machines.')
        opts = {}
        for key, allowed, default in (('direction', tuple(DIRECTIONS), 'both'), ('seconds', SECONDS, 10), ('streams', STREAMS, 1)):
            opts[key] = req.get(key, default)
            if isinstance(opts[key], bool) or opts[key] not in allowed:
                raise RunError(f'{key} must be one of {", ".join(map(str, allowed))}.')
        c, s = self._adapters(client, server, req)
        phases = DIRECTIONS[opts['direction']]
        cc = req.get('congestion') or None
        if cc:
            for n in ([client] if 'up' in phases else []) + ([server] if 'down' in phases else []):
                if cc not in n.facts['cc_allowed']:
                    raise RunError(f'{n.name} can’t use {cc}.')
        interval = 0.5 if opts['seconds'] <= 10 else 1
        run = {
            'id': uuid.uuid4().hex[:12], 'state': 'starting', 'message': f'Signing in to {server.name}', 'error': None,
            'started_at': time.time(), 'finished_at': None, 'port': None,
            'client': self._end(client, c), 'server': self._end(server, s),
            'options': {**opts, 'congestion': cc}, 'interval': interval,
            'tailscale': None, 'ping_idle': None,
            # on one access point every packet is sent over the air twice
            'shared_air': bool(c['wifi'] and s['wifi'] and c['wifi']['bssid'] == s['wifi']['bssid']),
            'phases': [{'dir': d, 'state': 'waiting', 'samples': [], 'mbps': None, 'retransmits': None, 'ping_loaded': None,
                        'congestion': cc or (client if d == 'up' else server).facts['cc']} for d in phases],
        }
        return run, client, server

    def _adapters(self, client, server, req):
        for n in (client, server):
            if n.state != 'ready' or not n.facts:
                raise RunError(f'{n.name} isn’t ready for a test.', 409)
        pairs = [(c, s) for c in client.facts['adapters'] for s in server.facts['adapters'] if linked(client, c, server, s)]
        if not pairs:
            if server.nat:
                raise RunError(f'{server.name} is behind Windows, which lets nothing in. Swap the two: it can be the client.')
            raise RunError(f'{client.name} and {server.name} share no network. Put both on one LAN, or both on Tailscale.')
        want = req.get('client_adapter') or None, req.get('server_adapter') or None
        fit = [p for p in pairs if want[0] in (None, p[0]['name']) and want[1] in (None, p[1]['name'])]
        if not fit:
            raise RunError('Those two adapters aren’t on the same network.')
        return fit[0]

    @staticmethod
    def _end(node, adapter):
        """What the result remembers of one end."""
        a = {k: adapter[k] for k in ('name', 'kind', 'bus', 'label', 'product', 'qdisc')}
        return {'id': node.id, 'name': node.name, 'adapter': a, 'cc': node.facts['cc']}

    # -------------------------------------------------------------- running

    def _go(self, run, client, server, req):
        sessions = []
        try:
            stale = [n for n in (client, server) if time.time() - n.looked_at > FRESH_S]
            if stale:
                # addresses move and signals change: look again before measuring
                for n in stale:
                    n.busy = True
                    self._spawn(self._nodes.look, n)
                while any(n.busy for n in stale):
                    self._check_cancel()
                    self._sleep(TICK_S)
                fresh, _, _ = self._plan(req)
                run.update({k: fresh[k] for k in ('client', 'server', 'shared_air')})
            c, s = self._adapters(client, server, {**req, 'client_adapter': run['client']['adapter']['name'],
                                                   'server_adapter': run['server']['adapter']['name']})
            self._measure(run, client, c, server, s, sessions)
            run['state'], run['message'] = 'done', None
        except _Cancelled:
            run['state'], run['message'] = 'cancelled', None
        except (TestFailed, RunError, NodeError) as e:
            run['state'], run['error'], run['message'] = 'failed', str(e), None
        except Exception as e:      # a bug here must not leave "running" on the page for good
            print(f'iperf: test failed: {type(e).__name__}: {e}')
            run['state'], run['error'], run['message'] = 'failed', 'Something went wrong running the test.', None
        finally:
            for x in sessions:
                x.close()
            self._spawn(self._reap, sessions)
            run['finished_at'] = time.time()
            if run['state'] == 'done':
                try:
                    self._store.add_history(run)
                except OSError as e:
                    print(f'iperf: history not saved: {e}')
            self._emit(run)

    def _reap(self, sessions):
        for _ in range(30):
            if all(x.ended for x in sessions):
                return
            self._sleep(TICK_S)
        for x in sessions:
            x.kill()

    def _check_cancel(self):
        if self._cancel:
            raise _Cancelled()

    def _measure(self, run, client, c, server, s, sessions):
        opts, phases = run['options'], [p['dir'] for p in run['phases']]
        limit = OVERHEAD_S + opts['seconds'] * len(phases)
        srv = self._session(self._nodes.command(server),
                            scripts.server(scripts.bind(s, server.facts['bind_dev']), run['interval'], limit + CONNECT_S))
        sessions.append(srv)
        run['port'] = self._wait_listening(srv, run)

        run['message'] = f'Signing in to {client.name}'
        self._emit(run)
        cli = self._session(self._nodes.command(client), scripts.client(
            s['addr'], run['port'], phases, opts['seconds'], run['interval'], limit,
            # behind Windows' NAT there's nothing to choose
            bind_to=None if client.nat else scripts.bind(c, client.facts['bind_dev']),
            streams=opts['streams'], congestion=opts['congestion'], ping_dev=None if client.nat else c['name'],
            linux=client.facts['os'] == 'Linux', tailscale=c['kind'] == 'tailscale'))
        sessions.append(cli)
        self._follow(run, srv, cli, limit)

    def _wait_listening(self, srv, run):
        """The port the server took: 5201, or the next free one."""
        deadline, words, error = time.time() + CONNECT_S, [], None
        while time.time() < deadline:
            self._check_cancel()
            ended = srv.ended
            for line in srv.read():
                port = parse.listening_port(line)
                if port:
                    return port
                error = parse.iperf_error(line) or error
                if line and not line.startswith('@'):
                    words.append(line)
                if line == '@end' or (error and 'address already in use' not in error.lower() and line.startswith('@port')):
                    raise TestFailed(f'iperf3 couldn’t start on {run["server"]["name"]}: {error}')
            if ended:
                raise TestFailed(f'Couldn’t sign in to {run["server"]["name"]}: {words[-1] if words else "the connection closed"}')
            self._sleep(TICK_S)
        raise TestFailed(f'{run["server"]["name"]} didn’t answer in time.')

    def _follow(self, run, srv, cli, limit):
        """Read both ends until the client is through every direction."""
        streams, interval = run['options']['streams'], run['interval']
        phase, idle, loaded, error, words, at_path = None, [], [], None, [], False
        started = time.time()
        while True:
            self._check_cancel()
            changed = False
            ended = cli.ended           # before reading: its last words count
            for line in srv.read():
                got = parse.iperf_line(line, streams)
                if got and phase and phase['dir'] == 'up' and self._sample(phase, got, interval):
                    changed = True
            for line in cli.read():
                got = parse.iperf_line(line, streams)
                if got and phase:
                    if got['role'] == 'receiver':
                        phase['mbps'] = got['mbps']
                    elif got['role'] == 'sender':
                        phase['retransmits'] = got['retr']
                    elif phase['dir'] == 'down' and self._sample(phase, got, interval):
                        changed = True
                    continue
                ms = parse.ping_ms(line)
                if ms is not None:
                    (loaded if phase else idle).append(ms)
                    if phase:
                        phase['ping_loaded'] = round(statistics.median(loaded), 1)
                    else:
                        run['ping_idle'] = round(statistics.median(idle), 1)
                        run['message'] = 'Timing a quiet round trip'
                        changed = True      # during a test the samples carry it
                elif line.startswith('@phase '):
                    phase = next(p for p in run['phases'] if p['dir'] == line[7:])
                    phase['state'], loaded = 'running', []
                    run['state'], run['message'] = 'running', None
                    changed = True
                elif line.startswith('@rc '):
                    if line != '@rc 0':
                        raise TestFailed(explain(error or 'iperf3 stopped early.', run))
                    if phase['mbps'] is None:
                        raise TestFailed('iperf3 finished without a result.')
                    phase['state'] = 'done'
                    changed = True
                elif line == '@tspath':
                    at_path = True
                elif at_path and parse.tailscale_path(line):
                    run['tailscale'] = parse.tailscale_path(line)
                elif line == '@end':
                    return
                else:
                    error = parse.iperf_error(line) or error
                    if line and not line.startswith('@'):
                        words.append(line)
            if changed:
                self._emit(run)
            if ended:
                name = run['client']['name']
                if phase is None and not idle:
                    raise TestFailed(f'Couldn’t sign in to {name}: {words[-1] if words else "the connection closed"}')
                raise TestFailed(explain(error, run) if error else f'The connection to {name} closed during the test.')
            if time.time() - started > limit + 5:
                raise TestFailed('The test took far longer than it should have.')
            self._sleep(TICK_S)

    @staticmethod
    def _sample(phase, got, interval):
        # a sliver at the end (3.00-3.01) says nothing, and a summary isn't live
        if got['role'] or got['end'] - got['start'] < interval * 0.4 or phase['state'] != 'running':
            return False
        phase['samples'].append(got['mbps'])
        return True


class _Cancelled(Exception):
    pass
