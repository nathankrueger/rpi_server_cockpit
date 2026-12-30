"""One machine, watched: its connection, and what's known of it.

A connection is held open while the machine is on and somebody is looking.
tick() never blocks (the session's own thread reads the pipe), so one thread
looks after every machine.
"""
import math
import re
import time

from utils.remote_shell import Session, ssh_command

from . import parse, scripts
from .config import is_windows, services_of, shell_of

RESTING = object()      # tick()'s host when there's nobody to watch it for
FRESH_S = 7             # heard from this lately: it's on, no need to ask
STALE_S = 20            # this long without a sample: what we have is old, the connection dead
FIRST_S = 45            # ...for the first one, on a machine that's still booting
SETTLE_S = 180          # a program that loads for a while (a model server) before it answers
RETRY_S = (3, 10, 30, 60)
# A refused login is asked again rarely: it mustn't look like someone guessing.
RETRY_LOGIN_S = (60, 600, 3600)
_LOGIN = re.compile(r'Permission denied|Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|Too many authentication')
# Answers, then hangs up. From Windows that's what a locked account looks like: its
# sshd can't log a locked user on, key or not (R16, 2026-12-30: Chrome's own wrong
# passwords locked it for 10 minutes, three times in a day).
_HUNG_UP = re.compile(r'Connection (reset|closed) by \S+ port \d+')


class Watcher:
    def __init__(self, machine, session=Session, now=time.time):
        self.machine, self.id = machine, machine['id']
        self.services = services_of(machine)
        self._open, self._now = session, now
        self._session = self._parser = None
        self._retry_at = self._opened_at = self._sampled_at = 0.0
        self._failures = 0
        self._last_words = ''
        self._load = None
        self._since, self._silent = {}, {}
        self.state, self.message = 'connecting', None       # off | connecting | live | login | error
        self.stats, self.status = None, {}
        self._shape = None

    # ------------------------------------------------------- the connection

    def command(self, host):
        m, shell = self.machine, shell_of(self.machine)
        return ssh_command(host, m['ssh_user'], m.get('ssh_port', 22), m.get('ssh_key'),
                           shell, scripts.windows_command() if shell == 'cmd' else 'bash -s')

    def script(self, body):
        """`body` (for this machine's kind of shell) as what goes over stdin."""
        return scripts.windows_script(body, shell_of(self.machine) == 'wsl') if is_windows(self.machine) else body

    def tick(self, host):
        """Look after the connection; `host` is the address the machine answers
        at, None (it's off, or being shut down) or RESTING. True if anything changed."""
        now = self._now()
        if host is RESTING:
            return self._rest()
        if not host:
            changed = self.state != 'off' or self.stats is not None
            self.close()
            self._forget()
            self.state, self.message, self._failures, self._retry_at = 'off', None, 0, 0.0
            return changed
        if self._session is None:
            if now < self._retry_at:
                return self._expire(now)
            loop = scripts.windows_loop if is_windows(self.machine) else scripts.linux_loop
            self._parser = (parse.Windows if is_windows(self.machine) else parse.Linux)(self.services)
            self._session = self._open(self.command(host), self.script(loop(self.services)))
            self._opened_at, self._last_words, self._load = now, '', None
            was, self.state = self.state, self.state if self.state in ('login', 'error') else 'connecting'
            return was != self.state

        changed = False
        ended = self._session.ended     # before reading: its last lines are in by then
        for line in self._session.read():
            sample = self._parser.feed(line)
            if sample:
                self._apply(sample, now)
                changed = True
            elif line and not line.startswith(('@', 'wsl:')):
                self._last_words = line
        if ended:
            return self._failed(now)
        spoke = self._sampled_at >= self._opened_at
        if now - (self._sampled_at if spoke else self._opened_at) > (STALE_S if spoke else FIRST_S):
            self._last_words = 'It stopped answering'
            self._session.kill()
            return self._failed(now)
        return self._expire(now) or changed

    def _rest(self):
        """No connection, and nothing claimed: by the next look it may all have
        changed. A refused login stays refused, or every visit would be a try."""
        self.close()
        changed = self.stats is not None or self.state not in ('connecting', 'login')
        self._forget()
        if self.state != 'login':
            self.state, self.message, self._failures, self._retry_at = 'connecting', None, 0, 0.0
        return changed

    def just_heard_from(self):
        return self.state == 'live' and self._now() - self._sampled_at < FRESH_S

    def _failed(self, now):
        self.close()
        login = bool(_LOGIN.search(self._last_words))
        waits = RETRY_LOGIN_S if login else RETRY_S
        # a connection that did work once is just made again
        self._failures = 1 if self._sampled_at >= self._opened_at else self._failures + 1
        self._retry_at = now + waits[min(self._failures, len(waits)) - 1]
        before = (self.state, self.message)
        if login:
            self.state, self.message = 'login', 'It refused the login: check ssh_user and ssh_key'
            self._forget()
        elif self._failures > 1:
            self.state, self.message = 'error', self._last_words[:200] or 'The connection ended'
            if is_windows(self.machine) and _HUNG_UP.search(self._last_words):
                self.message = (f"Windows hangs up at the login: it may have locked {self.machine.get('ssh_user') or 'the account'} "
                                'for a few minutes, after wrong passwords. Trying again every minute.')
        else:
            self.state = 'connecting'
        return self._expire(now) or before != (self.state, self.message)

    def _expire(self, now):
        """Old numbers are worse than none; a connection being remade is worth waiting out."""
        if self.stats is not None and now - self._sampled_at > STALE_S:
            self._forget()
            return True
        return False

    def _forget(self):
        self.stats, self.status = None, {}
        self._since, self._silent = {}, {}

    def poke(self):
        """A sample now rather than at the next tick; a login tried again."""
        session = self._session         # the watcher's thread may drop it meanwhile
        if session:
            session.send()
        else:
            self._retry_at = 0.0

    def close(self):
        if self._session:
            self._session.close()
            self._session = None

    # ------------------------------------------------------------ samples

    def _apply(self, sample, now):
        stats = sample['stats']
        stats['at'] = round(now, 1)
        waiting = stats.pop('waiting', None)
        stats['load_estimated'] = waiting is not None
        if waiting is not None:
            stats['load'] = self._average(waiting, now)
        up = stats.pop('up', None)
        stats['booted'] = self._steady('', up, now)
        stats['mem_percent'] = 100 * stats['mem_used'] / stats['mem_total'] if stats['mem_used'] is not None and stats['mem_total'] else None
        if stats['cpu'] is None and self.stats:
            stats['cpu'] = self.stats['cpu']
        if stats['net'] and stats['net']['down_mbps'] is None and self.stats:
            stats['net'] = self.stats['net']
        for sid, s in sample['services'].items():
            s['since'] = self._steady(sid, s.pop('age', None), now)
            self._judge(sid, s, now)
        self.stats, self.status = stats, sample['services']
        self._shape = _blank(stats)
        self._sampled_at, self._failures = now, 0
        self.state, self.message = 'live', None

    def _steady(self, key, age, now):
        """When something started, from its age: the same time each sample,
        though each is measured a little differently."""
        if age is None:
            self._since.pop(key, None)
            return None
        since = now - age
        if abs(self._since.get(key, 0) - since) > 5:
            self._since[key] = round(since, 1)
        return self._since[key]

    def _judge(self, sid, s, now):
        """Its program runs, but its port says nothing: starting, for a while."""
        if not s.pop('silent', False):
            self._silent.pop(sid, None)
            return
        quiet = self._silent.setdefault(sid, now)
        if now - (s['since'] or quiet) < SETTLE_S:
            s['starting'] = True
        else:
            port = next(x['port'] for x in self.services if x['id'] == sid)
            s['health'] = {'ok': False, 'summary': f'Not answering on port {port}', 'since': quiet}

    def _average(self, waiting, now):
        """Windows keeps no load average: damped the way Linux does it."""
        dt = now - self._sampled_at
        if self._load is None or dt > 60:
            self._load = [waiting] * 3
        else:
            self._load = [v + (waiting - v) * (1 - math.exp(-dt / m)) for v, m in zip(self._load, (60, 300, 900))]
        return [round(v, 2) for v in self._load]

    def public(self):
        # until its first numbers are in, which ones there will be: the page
        # needn't grow under the reader when they come
        stats = self.stats or (self._shape if self.state == 'connecting' else None)
        return {'state': self.state, 'message': self.message, 'stats': stats, 'services': self.status}


def _blank(stats):
    keep = ('os', 'cores', 'mem_total', 'load_estimated', 'name')
    blank = {k: v if k in keep else None for k, v in stats.items()}
    blank['gpus'] = [{k: v if k in keep else None for k, v in g.items()} for g in stats['gpus']]
    blank['net'] = stats['net'] and dict(stats['net'], down_mbps=None, up_mbps=None)
    return blank
