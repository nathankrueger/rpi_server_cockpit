"""Central subprocess runner (and generic blocking-call offloader).

All modules should use run() from here instead of subprocess.run() directly.
This provides a single place to swap between tpool (eventlet-safe) and direct execution.

call_blocking() does the same for any other call that blocks in C code eventlet
cannot make cooperative (e.g. a multi-second SQLite query), so it runs in a real
OS thread instead of freezing every green thread - HTTP and WebSocket alike.
"""
import subprocess

try:
    import eventlet.patcher as _patcher
    from eventlet.tpool import execute as _tpool
except ImportError:  # eventlet not installed
    _patcher = None
    _tpool = None


def _eventlet_active():
    """True when eventlet has monkey-patched the process.

    Checked per call rather than once at import: whether this module happens to be
    imported before or after eventlet.monkey_patch() must not decide whether
    subprocess calls block the event loop.
    """
    return _patcher is not None and _patcher.is_monkey_patched('os')


def call_blocking(fn, *args, **kwargs):
    """Run fn(*args, **kwargs) in a real OS thread under eventlet, inline otherwise.

    fn must not touch green primitives (green locks, sockets, sleep), since it
    runs outside the hub.
    """
    if _eventlet_active():
        return _tpool(fn, *args, **kwargs)
    return fn(*args, **kwargs)


def run(*args, **kwargs):
    """subprocess.run(), offloaded to tpool when eventlet is active."""
    return call_blocking(subprocess.run, *args, **kwargs)
