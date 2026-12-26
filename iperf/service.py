"""The one instance the web server uses, wired to its sockets and threads."""
import threading

import app_state
from app_state import DEBUG_MODE

from .nodes import Nodes
from .runner import Runner
from .store import Store

_service = None
_lock = threading.Lock()


def spawn(fn, *args):
    if DEBUG_MODE:
        threading.Thread(target=fn, args=args, daemon=True).start()
    else:
        import eventlet
        eventlet.spawn(fn, *args)


def _emit(event, body):
    socketio = app_state.get_socketio()
    if socketio:
        socketio.emit(event, body, namespace='/')


class Service:
    def __init__(self, store=None, **node_args):
        self.store = store or Store()
        self.nodes = Nodes(self.store, on_change=lambda: _emit('iperf_nodes', self.nodes_state()), spawn=spawn, **node_args)
        self.runner = Runner(self.nodes, self.store, emit=lambda run: _emit('iperf_run', run), spawn=spawn)

    def nodes_state(self):
        return {'nodes': self.nodes.public(), 'looking': self.nodes.looking}

    def state(self):
        return {**self.nodes_state(), 'run': self.runner.run, 'history': self.store.history()}


def service():
    global _service
    with _lock:
        if _service is None:
            _service = Service()
        return _service
