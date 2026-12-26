"""One shell on a machine, its output line by line while it runs.

The process belongs to a real OS thread, which blocks on its pipe; the run loop
(a green thread under eventlet) only takes lines off a deque. Reading the pipe
from a green thread would hold up the whole web server.
"""
import subprocess
import threading
from collections import deque

from utils.subprocess_helper import _eventlet_active

MAX_LINES = 20000   # far more than a test prints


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
        _real('threading', threading).Thread(target=self._pump, daemon=True, name='iPerf session').start()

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
