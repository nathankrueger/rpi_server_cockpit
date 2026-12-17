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
from utils import (
    resolve_hosts,
    find_machine_host,
    ssh_shutdown,
    control_kasa_plug,
    wait_for_offline,
    wait_for_power_idle,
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
    machines = get_all_remote_machines()
    result = []
    for m in machines:
        result.append({
            'id': m['id'],
            'display_name': m.get('display_name', m['id'].upper()),
            'group': m.get('group'),
            'link_url': m.get('link_url'),
            'type': 'remote_machine',
        })
    return jsonify(result)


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
            threshold=5.0, timeout=120, poll_interval=5,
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

    sequence = {'start': start_sequence, 'stop': stop_sequence, 'restart': restart_sequence}[action]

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
    if current_op:
        lines.append(f"Operation in progress: {current_op}")
    if config.get('plug_name'):
        lines.append(f"Smart Plug: {config['plug_name']}")
    if config.get('plug_ip'):
        lines.append(f"Smart Plug IP: {config['plug_ip']}")

    return jsonify({'success': True, 'output': '\n'.join(lines), 'service': machine_id})
