"""Service-related API routes."""
from flask import Blueprint, jsonify, request

from config_loader import get_all_services, get_service_config
from notify import note_service_request
from app_state import service_status_lock, service_status_cache
from utils import control_service, get_service_logs
from utils.subprocess_helper import run as subprocess_run

services_bp = Blueprint('services', __name__)

# Actions /api/control/<service> accepts. Each maps to `sudo systemctl <action>`,
# all three of which the documented sudoers entry allows.
CONTROL_ACTIONS = ('start', 'stop', 'restart')


# Optional callbacks for service control actions
def on_service_start(service_name):
    """Called when a service is started. Add your LED control here."""
    print(f"Service started: {service_name}")
    # Example: control_led(service_name, 'green')
    pass


def on_service_stop(service_name):
    """Called when a service is stopped. Add your LED control here."""
    print(f"Service stopped: {service_name}")
    # Example: control_led(service_name, 'red')
    pass


@services_bp.route('/api/services')
def get_services():
    """Get all service configurations."""
    return jsonify(get_all_services())


@services_bp.route('/api/status')
def get_status():
    """Get status of all services and connectivity (returns cached data)."""
    with service_status_lock:
        return jsonify(service_status_cache.copy())


@services_bp.route('/api/service/details/<service>')
def get_service_details(service):
    """Get detailed status for a systemd service."""
    # Get service configuration
    service_config = get_service_config(service)
    if not service_config:
        return jsonify({'success': False, 'error': 'Invalid service'}), 400

    try:
        # Use service_name from config
        service_name = service_config['service_name']
        result = subprocess_run(
            ['systemctl', 'status', service_name],
            capture_output=True,
            text=True,
            timeout=5
        )
        # Return the full output regardless of return code
        return jsonify({
            'success': True,
            'output': result.stdout,
            'service': service
        })
    except Exception as e:
        return jsonify({
            'success': False,
            'error': str(e),
            'service': service
        })


@services_bp.route('/api/service/<service>/logs')
def get_logs(service):
    """Tail a service's journal: ?lines=N (10-2000, default 200) and optional
    ?priority=err|warning|... The unit comes from config, never the client."""
    service_config = get_service_config(service)
    if not service_config:
        return jsonify({'success': False, 'error': 'Invalid service'}), 404
    try:
        lines = int(request.args.get('lines', 200))
    except ValueError:
        return jsonify({'success': False, 'error': 'lines must be an integer'}), 400
    priority = request.args.get('priority') or None
    try:
        output = get_service_logs(service_config['service_name'], lines=lines, priority=priority)
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'service': service}), 500
    return jsonify({'success': True, 'output': output, 'service': service,
                    'unit': service_config['service_name']})


@services_bp.route('/api/control/<service>', methods=['POST'])
def control(service):
    """Control a service. Body: {"action": "start" | "stop" | "restart"}."""
    data = request.get_json(silent=True)
    action = data.get('action') if isinstance(data, dict) else None

    if action not in CONTROL_ACTIONS:
        return jsonify({'success': False, 'error': 'Invalid action'}), 400

    # Get service configuration
    service_config = get_service_config(service)
    if not service_config:
        return jsonify({'success': False, 'error': 'Invalid service'}), 400

    # Asked for: a watched service stopping now isn't news (notify/services.py)
    note_service_request(service, action)
    success, error = control_service(
        service_config['service_name'],
        action,
        on_start_callback=on_service_start,
        on_stop_callback=on_service_stop
    )

    return jsonify({'success': success, 'error': error})
