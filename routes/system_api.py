"""System statistics API routes."""
from flask import Blueprint, jsonify, request

import app_state
from app_state import system_stats_lock, system_stats_cache, server_config_lock
from utils import save_server_config

system_bp = Blueprint('system', __name__)


@system_bp.route('/api/system')
def get_system():
    """Get system statistics (returns cached data)."""
    with system_stats_lock:
        return jsonify(system_stats_cache.copy())


@system_bp.route('/api/server_config', methods=['GET'])
def get_server_config():
    """Get current server configuration."""
    with server_config_lock:
        return jsonify(app_state.server_config.copy())


# Runtime-tunable intervals: key -> (min, max) seconds.
_SERVER_CONFIG_RANGES = {
    'system_stats_interval': (0.1, 60),
    'service_status_interval': (1, 300),
    'internet_check_interval': (1, 300),
}


@system_bp.route('/api/server_config', methods=['POST'])
def set_server_config():
    """Update server configuration.

    All supplied keys are validated before any is applied, so a request with
    one bad value changes nothing (it used to apply the keys checked before the
    bad one in memory - without persisting them - and still return 400).
    """
    data = request.get_json(silent=True)
    if not data or not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'No data provided'}), 400

    updated = {}
    for key, (low, high) in _SERVER_CONFIG_RANGES.items():
        if key not in data:
            continue
        val = data[key]
        # bool is an int subclass; `true` is not an interval.
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not low <= val <= high:
            return jsonify({'success': False, 'error': f'{key} must be between {low} and {high} seconds'}), 400
        updated[key] = float(val)

    if updated:
        with server_config_lock:
            app_state.server_config.update(updated)
            # Persist to file
            save_server_config(app_state.server_config)

    return jsonify({'success': True, 'updated': updated})
