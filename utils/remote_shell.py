"""A shell on a machine: the ssh command for it, and a session whose output is
read line by line while it runs (the speed test, the machine watcher).

The process belongs to a real OS thread, which blocks on its pipe; the run loop
(a green thread under eventlet) only takes lines off a deque. Reading the pipe
from a green thread would hold up the whole web server.
"""
import subprocess
import threading
from collections import deque

from utils.subprocess_helper import _eventlet_active

MAX_LINES = 20000   # far more than anything here prints between two looks


def ssh_command(host, user, port=22, key=None, shell='linux', run='bash -s'):
    """ssh to a shell reading its script from stdin. WSL behind Windows' sshd
    takes no command, but its login shell reads stdin just as well."""
    cmd = ['ssh', '-T', '-o', 'BatchMode=yes', '-o', 'ConnectTimeout=6', '-o', 'StrictHostKeyChecking=accept-new',
           '-o', 'ServerAliveInterval=5', '-o', 'ServerAliveCountMax=3', '-p', str(port)]
    if key:
        cmd += ['-i', key]
    cmd.append(f'{user}@{host}')
    return cmd if shell == 'wsl' else cmd + [run]


def _real(name, module):
    if _eventlet_active():
        from eventlet import patcher
        return patcher.original(name)
    return module


class Session:
    """Runs `cmd`, feeds it `script`, and holds its stdin open: closing it is how
    the other end knows to stop (scripts.job)."""

    def __init__(self, cmd, script):
        self._cmd, self._script = cmd, script
        self._lines = deque(maxlen=MAX_LINES)
        self._proc = None
        self._closing = False
        self.ended = False
        _real('threading', threading).Thread(target=self._pump, daemon=True, name='Remote shell').start()

    def _pump(self):
        try:
            sp = _real('subprocess', subprocess)
            proc = sp.Popen(self._cmd, stdin=sp.PIPE, stdout=sp.PIPE, stderr=sp.STDOUT)
            try:
                proc.stdin.write(self._script.encode())
                proc.stdin.flush()
            except OSError:
                pass            # gone already (ssh refused): its output says why
            self._proc = proc
            if self._closing:
                self.close()
            for raw in iter(proc.stdout.readline, b''):
                self._lines.append(raw.decode('utf-8', 'replace').rstrip())
            proc.stdout.close()
            self.close()
            while proc.poll() is None:      # reaped here; its output has ended
                _real('time', __import__('time')).sleep(0.05)
        except OSError as e:
            self._lines.append(str(e))
        finally:
            self.ended = True

    def read(self):
        """The lines since the last look."""
        out = []
        while self._lines:
            out.append(self._lines.popleft())
        return out

    def send(self, line=''):
        """A line on its stdin, for a script that listens there."""
        if self._proc and not self._closing:
            try:
                self._proc.stdin.write(line.encode() + b'\n')
                self._proc.stdin.flush()
            except (OSError, ValueError):
                pass            # gone: read() and `ended` say so

    def close(self):
        """End the job: closing stdin stops it, on this machine or another."""
        self._closing = True
        if self._proc:
            try:
                self._proc.stdin.close()
            except OSError:
                pass

    def kill(self):
        """If close() wasn't enough (a dead connection). The other end stops by
        itself when it notices."""
        self.close()
        if self._proc and not self.ended:
            try:
                self._proc.kill()
            except OSError:
                pass
