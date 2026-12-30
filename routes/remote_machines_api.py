"""Remote machine API routes for power control via smart plug + SSH."""
import threading
import time

from flask import Blueprint, jsonify, request

from config_loader import get_all_remote_machines, get_remote_machine_config
import app_state
from app_state import (
    remote_machine_operations,
    remote_machine_ops_lock,
    DEBUG_MODE,
    get_socketio,
)
from machines.service import ACTIONS, NotFound, describe, machines
from utils import (
    resolve_hosts,
    find_machine_host,
    ssh_shutdown,
    control_kasa_plug,
    wait_for_offline,
    wait_for_power_idle,
    off_watts,
)

if not DEBUG_MODE:
    import eventlet

remote_machines_bp = Blueprint('remote_machines', __name__)


# Pause between "fully off" and powering back on during a restart.
RESTART_OFF_WAIT_S = 5


def _emit_progress(machine_id, message, state=None):
    """Emit a progress update for a remote machine operation.

    `state` marks the end of an operation: 'failed' (the UI stops waiting and
    shows the message) or 'done' (the server side finished; the UI keeps
    waiting for the online status it expects, e.g. a booting PC).
    """
    socketio = get_socketio()
    if socketio:
        payload = {'machine_id': machine_id, 'message': message}
        if state:
            payload['state'] = state
        socketio.emit('remote_machine_progress', payload, namespace='/')


# --- Remote machine config/control endpoints ---

@remote_machines_bp.route('/api/remote_machines')
def get_machines():
    """Get all remote machine configurations (safe fields only)."""
    result = []
    for m in get_all_remote_machines():
        result.append({
            'id': m['id'],
            'display_name': m.get('display_name', m['id'].upper()),
            'group': m.get('group'),
            'link_url': m.get('link_url'),
            'type': 'remote_machine',
            # where its services' links go: {host} in a link_url (static/service-links.js)
            'host': m.get('host'),
            'tailscale': m.get('tailscale'),
            'control': m.get('control') is not False,
            'watch': describe(m),
        })
    return jsonify(result)


# --- What a watched machine is doing, and its services (machines/) ---

@remote_machines_bp.route('/api/remote_machines/status')
def get_machines_status():
    """{id: {state, message, stats, services}} of the watched machines (cached;
    pushed as `machine_status` on every sample). They're only connected to while
    somebody looks (GET /api/devices/look), which this isn't: it's in the page's
    HTML, also when its Devices are folded."""
    return jsonify(machines().public())


@remote_machines_bp.route('/api/remote_machine/<machine_id>/service/<service_id>', methods=['POST'])
def control_machine_service(machine_id, service_id):
    """Body: {"action": "start" | "stop" | "restart"}."""
    data = request.get_json(silent=True)
    action = data.get('action') if isinstance(data, dict) else None
    if action not in ACTIONS:
        return jsonify({'success': False, 'error': 'Invalid action'}), 400
    try:
        error = machines().control(machine_id, service_id, action)
    except NotFound as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    return jsonify({'success': error is None, 'error': error})


@remote_machines_bp.route('/api/remote_machine/<machine_id>/service/<service_id>/<any(details, logs):view>')
def get_machine_service_text(machine_id, service_id, view):
    """Its status as its own system tells it, or the end of its log (?lines=N)."""
    try:
        lines = int(request.args.get('lines', 200))
    except ValueError:
        return jsonify({'success': False, 'error': 'lines must be an integer'}), 400
    try:
        output = (machines().logs(machine_id, service_id, lines) if view == 'logs'
                  else machines().details(machine_id, service_id))
    except NotFound as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 502
    return jsonify({'success': True, 'output': output})


@remote_machines_bp.route('/api/remote_machine/control/<machine_id>', methods=['POST'])
def control_machine(machine_id):
    """Control a remote machine: start, stop, or restart (the full graceful
    stop sequence, RESTART_OFF_WAIT_S seconds, then the start sequence)."""
    data = request.get_json(silent=True)
    action = data.get('action') if isinstance(data, dict) else None

    if action not in ('start', 'stop', 'restart'):
        return jsonify({'success': False, 'error': 'Invalid action'}), 400

    config = get_remote_machine_config(machine_id)
    if not config:
        return jsonify({'success': False, 'error': 'Unknown machine'}), 404
    if config.get('control') is False:
        return jsonify({'success': False, 'error': 'This one has no power switch here (control is off in its config)'}), 409

    # Prevent concurrent operations on the same machine
    with remote_machine_ops_lock:
        if machine_id in remote_machine_operations:
            return jsonify({
                'success': False,
                'error': f'Operation already in progress: {remote_machine_operations[machine_id]}',
            }), 409
        remote_machine_operations[machine_id] = {'start': 'starting', 'stop': 'stopping'}.get(action, 'restarting')

    def start_sequence():
        """Power the machine on. Returns True once the plug is on (it then boots)."""
        plug_name = config.get('plug_name')
        plug_ip = config.get('plug_ip')

        # Power cycle: off → wait → on
        # If PC was shut down normally the plug is still on,
        # so just calling "on" would be a no-op. Cycling ensures boot.
        _emit_progress(machine_id, 'CYCLING POWER...')
        control_kasa_plug('off', plug_name=plug_name, plug_ip=plug_ip)
        time.sleep(3)

        success, output = control_kasa_plug('on', plug_name=plug_name, plug_ip=plug_ip)
        if success:
            _emit_progress(machine_id, 'PLUG ON — BOOTING...', state='done')
            return True
        print(f"Failed to turn on plug for {machine_id}: {output}")
        _emit_progress(machine_id, 'PLUG ON FAILED', state='failed')
        return False

    def stop_sequence():
        """Graceful shutdown, then cut power once idle. Returns True only if the
        machine ended fully off (plug off); False leaves it as it was."""
        hosts = resolve_hosts(config)
        if not hosts:
            print(f"Cannot stop {machine_id}: no host configured")
            _emit_progress(machine_id, 'NO HOST — CANNOT SHUTDOWN', state='failed')
            return False
        user = config.get('ssh_user')
        if not user:
            print(f"Cannot stop {machine_id}: no ssh_user configured")
            _emit_progress(machine_id, 'NO SSH USER — CANNOT SHUTDOWN', state='failed')
            return False
        port = config.get('ssh_port', 22)
        ssh_key = config.get('ssh_key')
        shutdown_cmd = config.get('shutdown_command', 'shutdown.exe /s /t 0')
        shell_type = config.get('shell_type', 'linux')
        timeout = config.get('shutdown_timeout', 60)
        plug_name = config.get('plug_name')
        plug_ip = config.get('plug_ip')
        try:
            threshold = off_watts(config)
        except ValueError as e:
            # Before anything is shut down: without it there's no telling when
            # the power may be cut.
            print(f"Cannot stop {machine_id}: {e}")
            _emit_progress(machine_id, 'OFF_WATTS IN ITS CONFIG IS NOT A NUMBER OF WATTS', state='failed')
            return False

        # Step 1: Graceful shutdown via SSH, at whichever of its addresses
        # answers (see `alt_hosts`). If ssh fails at one (e.g. a host-key
        # mismatch: the address now belongs to another box), try the next.
        _emit_progress(machine_id, 'SENDING SHUTDOWN...')
        tried, success = [], False
        host = find_machine_host(config)
        if host is None:
            print(f"SSH shutdown skipped for {machine_id}: no answer at {', '.join(hosts)}")
        while host is not None:
            if len(hosts) > 1:
                _emit_progress(machine_id, f'SENDING SHUTDOWN TO {host}...')
            success, error = ssh_shutdown(host, user, shutdown_cmd, port, ssh_key,
                                          shell_type=shell_type)
            if success:
                break
            print(f"SSH shutdown failed for {machine_id} at {host}: {error}")
            tried.append(host)
            host = find_machine_host(config, exclude=tried)
        if not success:
            _emit_progress(machine_id, 'SSH FAILED — WAITING...')

        # Step 2: Wait for SSH port to close (machine shutting down) on every
        # address it has
        _emit_progress(machine_id, 'WAITING FOR SHUTDOWN...')
        wait_for_offline(hosts, port, timeout)

        # Step 3: Wait for power draw to drop (safe to cut power)
        # This prevents cutting power during Windows updates etc.
        _emit_progress(machine_id, 'MONITORING POWER...')
        power_idle = wait_for_power_idle(
            plug_name=plug_name, plug_ip=plug_ip,
            threshold=threshold, timeout=120, poll_interval=5,
            progress_fn=lambda msg: _emit_progress(machine_id, msg),
        )

        if not power_idle:
            # PC is still drawing significant power — do NOT cut it
            print(f"Machine {machine_id} still drawing power after timeout, "
                  f"refusing to cut plug (possible update in progress)")
            _emit_progress(machine_id, 'STILL DRAWING POWER — PLUG LEFT ON', state='failed')
            return False

        # Step 4: Power is idle, safe to turn off plug
        _emit_progress(machine_id, 'TURNING OFF PLUG...')
        success, output = control_kasa_plug('off', plug_name=plug_name, plug_ip=plug_ip)
        if success:
            _emit_progress(machine_id, 'OFFLINE', state=None if action == 'restart' else 'done')
            return True
        print(f"Failed to turn off plug for {machine_id}: {output}")
        _emit_progress(machine_id, 'PLUG OFF FAILED', state='failed')
        return False

    def restart_sequence():
        if not stop_sequence():
            # Never power on a machine that didn't finish shutting down (e.g. an
            # update was still running and the plug was left on).
            return
        _emit_progress(machine_id, f'OFF — POWERING ON IN {RESTART_OFF_WAIT_S}S...')
        time.sleep(RESTART_OFF_WAIT_S)
        start_sequence()

    def start_if_off():
        """Starting cycles the power, so never a machine that's running (a page
        that hadn't heard of it yet, somebody else who was faster)."""
        if find_machine_host(config) is not None:
            _emit_progress(machine_id, 'ALREADY ON', state='failed')
            return
        start_sequence()

    sequence = {'start': start_if_off, 'stop': stop_sequence, 'restart': restart_sequence}[action]

    def target():
        try:
            sequence()
        except Exception as e:
            # A background task's exception is otherwise lost silently.
            print(f"Error during {action} of {machine_id}: {e}")
            _emit_progress(machine_id, f'{action.upper()} FAILED', state='failed')
        finally:
            with remote_machine_ops_lock:
                remote_machine_operations.pop(machine_id, None)

    # Run in background
    if DEBUG_MODE:
        thread = threading.Thread(target=target, daemon=True)
        thread.start()
    else:
        eventlet.spawn(target)

    return jsonify({'success': True, 'message': f'{action} initiated for {machine_id}'})


@remote_machines_bp.route('/api/remote_machine/details/<machine_id>')
def get_machine_details(machine_id):
    """Get detailed status for a remote machine."""
    config = get_remote_machine_config(machine_id)
    if not config:
        return jsonify({'success': False, 'error': 'Unknown machine'}), 404

    hosts = resolve_hosts(config)
    port = config.get('ssh_port', 22)
    answering = find_machine_host(config) if hosts else None

    with remote_machine_ops_lock:
        current_op = remote_machine_operations.get(machine_id)

    status = 'OFFLINE'
    if answering:
        status = f'ONLINE at {answering}' if len(hosts) > 1 else 'ONLINE'
    lines = [
        f"Remote Machine: {config.get('display_name', machine_id)}",
        f"Host: {hosts[0] if hosts else 'NOT CONFIGURED'}:{port}",
    ]
    if len(hosts) > 1:
        lines.append(f"Alternate hosts: {', '.join(hosts[1:])}")
    lines += [
        f"Status: {status}",
        f"SSH User: {config.get('ssh_user', 'N/A')}",
    ]
    watched = machines().public().get(machine_id)
    if watched:
        machines().poke(machine_id)     # someone's looking: a refused login is tried again
        lines.append(f"Watched: {watched['message'] or watched['state']}")
        if watched['stats'] and watched['stats']['os']:
            lines.append(f"System: {watched['stats']['os']}")
    if current_op:
        lines.append(f"Operation in progress: {current_op}")
    if config.get('plug_name'):
        lines.append(f"Smart Plug: {config['plug_name']}")
    if config.get('plug_ip'):
        lines.append(f"Smart Plug IP: {config['plug_ip']}")
    if config.get('plug_name') or config.get('plug_ip'):
        try:
            lines.append(f"Counts as off below: {off_watts(config):g} W")
        except ValueError as e:
            lines.append(f"Config problem: {e}")

    return jsonify({'success': True, 'output': '\n'.join(lines), 'service': machine_id})
