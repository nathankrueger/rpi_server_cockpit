"""Cross-device UI state (layouts, chart configs, sensor picks...). See utils/ui_state.py."""
from flask import Blueprint, jsonify, request

from app_state import get_socketio
from utils import ui_state

ui_state_bp = Blueprint('ui_state', __name__)


@ui_state_bp.route('/api/ui_state', methods=['GET'])
def get_ui_state():
    return jsonify(ui_state.get_state())


@ui_state_bp.route('/api/ui_state', methods=['POST'])
def update_ui_state():
    """Body: {"set": {key: string}, "remove": [key], "origin": tab-id}."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'expected a JSON object'}), 400
    try:
        revision, changed = ui_state.apply_changes(data.get('set'), data.get('remove'))
    except ui_state.UIStateError as e:
        return jsonify({'success': False, 'error': str(e)}), 400
    except OSError as e:
        return jsonify({'success': False, 'error': f'could not save: {e}'}), 500
    if changed:
        socketio = get_socketio()
        if socketio:
            socketio.emit('ui_state_changed', {
                'revision': revision,
                'keys': changed,
                'origin': str(data.get('origin') or '')[:64],
            }, namespace='/')
    return jsonify({'success': True, 'revision': revision, 'changed': changed})
