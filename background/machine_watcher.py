"""Keeps an eye on the remote machines that are watched (machines/), while
somebody has the dashboard open. Nobody there: no connection to any of them."""
import threading
import time

from app_state import remote_machine_operations, remote_machine_ops_lock
from machines import service
from machines.watcher import RESTING
from utils.onlookers import remote_machines as onlookers
from utils.remote_machine_utils import last_answered

from .service_broadcaster import remote_machine_online

LOOK_S = 0.5    # how often new samples are looked for; they come every few seconds


def _host(machine):
    """The address to watch a machine at; None while it's off or on its way
    there (a connection held open has no business in a shutdown); RESTING until
    it's known whether it's on."""
    mid = machine['id']
    with remote_machine_ops_lock:
        leaving = remote_machine_operations.get(mid) in ('stopping', 'restarting')
    online = remote_machine_online(mid)
    if online is None and not leaving:
        return RESTING
    return last_answered(mid) if online and not leaving else None


def _watch():
    machines = service.machines()
    while machines.watchers:
        looking = onlookers.anyone()
        try:
            service.emit(machines.tick(_host if looking else lambda machine: RESTING))
        except Exception as e:
            print(f"Error watching remote machines: {e}")
        if looking:
            time.sleep(LOOK_S)
        else:
            onlookers.wait()


def start_machine_watcher():
    threading.Thread(target=_watch, daemon=True, name='Machine Watcher').start()
