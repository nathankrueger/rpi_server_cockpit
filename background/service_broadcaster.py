"""Service status broadcasting background thread."""
import time
import threading
from concurrent.futures import ThreadPoolExecutor

from config_loader import get_all_services, get_all_remote_machines
from app_state import (
    service_status_cache,
    service_status_lock,
    internet_status_lock,
    internet_status_cache,
    server_config_lock,
    get_socketio,
)
import app_state
from utils import (
    check_service_status,
    get_service_memory_usage,
    get_services_info,
    is_user_unit,
    resolve_hosts,
    find_machine_host,
    read_plug_wattage,
)
from machines.service import machines as watched_machines
from utils.onlookers import devices as onlookers
from utils.service_health import HEALTH_POLL_INTERVAL_S, evaluate as evaluate_health

# Latest application-level health of services with a `health_url`, keyed by
# service id (see utils/service_health.py). Written by the health poller,
# attached to running services' status entries by the broadcaster.
_svc_health = {}
_svc_health_lock = threading.Lock()

# Which remote machines answer, written by the poller thread, read by the
# broadcaster. One that hasn't been asked (nobody was looking) isn't in here.
_rm_status = {}
_rm_status_lock = threading.Lock()

# Latest smart-plug wattage readings, keyed by machine id (None = no reading)
_rm_watts = {}
_rm_watts_lock = threading.Lock()

# Wattage comes from a Kasa CLI call (a subprocess, seconds per read), so it's
# polled far less often than the cheap TCP online check.
_WATTAGE_POLL_INTERVAL = 15


def _poll_wattage(pool, machines):
    """Read plug wattage for every machine that has a plug configured."""
    futures = {}
    for machine in machines:
        plug_name = machine.get('plug_name')
        plug_ip = machine.get('plug_ip')
        if plug_name or plug_ip:
            futures[machine['id']] = pool.submit(
                read_plug_wattage, plug_name=plug_name, plug_ip=plug_ip,
            )

    results = {}
    for machine_id, future in futures.items():
        try:
            results[machine_id] = future.result(timeout=35)
        except Exception:
            results[machine_id] = None

    if results:
        with _rm_watts_lock:
            _rm_watts.update(results)


def _check_machine(machine):
    """Whether it answers at any of its addresses (see `alt_hosts`)."""
    mid = machine['id']
    try:
        # A watched machine that just sent a sample needn't be asked. (Each ask
        # is three lines in a Windows machine's ssh log, and a process there.)
        online = watched_machines().just_heard_from(mid) or bool(
            resolve_hosts(machine) and find_machine_host(machine, retries=1, retry_delay=0.15))
    except Exception as e:
        print(f"Error asking whether {mid} is on: {e}")
        online = False
    with _rm_status_lock:
        known, _rm_status[mid] = _rm_status.get(mid), online
    if known is None or (online and not known):
        _push_machines()    # somebody just opened the page, or is waiting for it to boot


def _remote_machine_poller():
    """Asks the remote machines whether they're on, every 3 s while somebody has
    the dashboard open; not at all otherwise.

    One retry instead of two: a missed blip is caught on the next round.
    """
    pool = ThreadPoolExecutor(max_workers=4)
    last_wattage_poll = float('-inf')
    while True:
        if not onlookers.anyone():
            # What was true then may not be when the next one looks
            with _rm_status_lock:
                _rm_status.clear()
            with _rm_watts_lock:
                _rm_watts.clear()
            onlookers.wait()
            last_wattage_poll = float('-inf')
        try:
            machines = get_all_remote_machines()
            asked = [pool.submit(_check_machine, m) for m in machines]
            # Wattage on its own slower cadence so the online check stays snappy
            watts_due = time.monotonic() - last_wattage_poll >= _WATTAGE_POLL_INTERVAL
            if watts_due:
                last_wattage_poll = time.monotonic()
                _poll_wattage(pool, machines)
                _push_machines()
            for future in asked:
                future.result(timeout=30)
        except Exception as e:
            print(f"Error in remote machine poller: {e}")

        time.sleep(3)


def _machine_entries():
    """The remote machines' entries of `service_status`: those asked so far."""
    with _rm_status_lock:
        online = dict(_rm_status)
    with _rm_watts_lock:
        watts = dict(_rm_watts)
    return {f"rm_{m['id']}": {
        'running': online[m['id']],
        'memory_bytes': None,
        'type': 'remote_machine',
        'watts': watts.get(m['id']),
    } for m in get_all_remote_machines() if m['id'] in online}


def _keep_status(status):
    """Into the cache, less the machines nobody has asked lately. The whole of it."""
    with service_status_lock:
        for key in [k for k in service_status_cache if k.startswith('rm_') and k not in status]:
            del service_status_cache[key]
        service_status_cache.update(status)
        return dict(service_status_cache)


def _push_machines():
    """The machines' states now, not with the next round of service statuses."""
    status = _keep_status(_machine_entries())
    socketio = get_socketio()
    if socketio and 'internet' in status:       # before the first round there's only half of it
        socketio.emit('service_status', status, namespace='/')


def remote_machine_online(machine_id):
    """Whether it answered the poller's last look; None if it hasn't been asked."""
    with _rm_status_lock:
        return _rm_status.get(machine_id)


def start_remote_machine_poller():
    """Start the remote machine poller daemon thread."""
    t = threading.Thread(target=_remote_machine_poller, daemon=True)
    t.start()


def _service_health_poller():
    """Poll the health_url of every running service that has one. Its own
    thread so a slow or hung health endpoint (3 s timeout each) never delays
    the systemd status broadcast."""
    first_failure = {}
    while True:
        try:
            services = [s for s in get_all_services() if s.get('health_url')]
            if services:
                with service_status_lock:
                    units = {s['id']: dict(service_status_cache[s['id']])
                             for s in services if isinstance(service_status_cache.get(s['id']), dict)}
                results = evaluate_health(services, units, time.time(), first_failure)
                with _svc_health_lock:
                    _svc_health.clear()
                    _svc_health.update(results)
        except Exception as e:
            print(f"Error in service health poller: {e}")
        time.sleep(HEALTH_POLL_INTERVAL_S)


def start_service_health_poller():
    """Start the service health poller daemon thread."""
    t = threading.Thread(target=_service_health_poller, daemon=True, name='Service Health Poller')
    t.start()


def _unit_statuses(services, user):
    """{service id: status} of the system's units, or of the user's own."""
    services = [s for s in services if is_user_unit(s) == user]
    try:
        # One `systemctl show` for all of them (plus uptime / restart count)
        info = get_services_info([s['service_name'] for s in services], user=user)
        return {s['id']: dict(info[s['service_name']]) for s in services}
    except Exception as e:
        print(f"Batched service status failed ({e}); falling back to per-unit checks")
        status = {}
        for service in services:
            is_running = check_service_status(service['service_name'], user=user)
            memory_bytes = get_service_memory_usage(service['service_name'], user=user) if is_running else None
            status[service['id']] = {
                'running': is_running,
                'memory_bytes': memory_bytes
            }
        return status


def service_status_broadcaster():
    """Background thread that checks service status and broadcasts to all clients."""
    print("Service status broadcaster started")

    while True:
        try:
            services = get_all_services()
            status = {**_unit_statuses(services, user=False), **_unit_statuses(services, user=True)}

            # Application health (non-blocking: the poller thread fetched it).
            # Only on running units: a stopped one already reads as stopped.
            with _svc_health_lock:
                health_snapshot = dict(_svc_health)
            for sid, health in health_snapshot.items():
                if status.get(sid, {}).get('running'):
                    status[sid]['health'] = health

            status.update(_machine_entries())

            # Add internet status from its own cache
            with internet_status_lock:
                status['internet'] = internet_status_cache['connected']

            _keep_status(status)
            socketio = get_socketio()
            if socketio:
                socketio.emit('service_status', status, namespace='/')
        except Exception as e:
            print(f"Error in service status broadcaster: {e}")
        # Read interval from config each iteration (allows runtime changes)
        with server_config_lock:
            interval = app_state.server_config['service_status_interval']
        time.sleep(interval)
