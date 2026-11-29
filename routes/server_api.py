"""Server controls: version info, check for updates, restart / update the
webserver, reboot the host. See utils/server_control.py."""
from flask import Blueprint, jsonify, request

from utils import server_control as sc

server_bp = Blueprint('server', __name__)


def _error(e, status=500):
    return jsonify({'success': False, 'error': str(e)}), status


@server_bp.route('/api/server/info', methods=['GET'])
def server_info():
    return jsonify(sc.get_info())


@server_bp.route('/api/server/check_updates', methods=['POST'])
def check_updates():
    try:
        return jsonify({'success': True, **sc.check_for_updates()})
    except sc.ServerControlError as e:
        return _error(e, 409)
    except Exception as e:  # network/git hiccups
        return _error(e)


@server_bp.route('/api/server/restart', methods=['POST'])
def restart_webserver():
    """Restart the dashboard service; with {"update": true}, `git pull` first
    (and only restart if the pull succeeded)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return _error('expected a JSON object', 400)
    update = None
    if data.get('update'):
        try:
            update = sc.pull_update()
        except sc.ServerControlError as e:
            return _error(e, 409)
        except Exception as e:
            return _error(e)
    try:
        sc.schedule_restart()
    except OSError as e:
        return _error(e)
    return jsonify({'success': True, 'restarting': True, 'update': update,
                    'delay': sc.ACTION_DELAY_S})


@server_bp.route('/api/server/reboot', methods=['POST'])
def reboot_host():
    """Reboot the Pi. The body must carry {"confirm": "reboot"} so nothing can
    reboot the host by accident (a stray or replayed POST, a fat-fingered curl)."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or data.get('confirm') != 'reboot':
        return _error('reboot requires {"confirm": "reboot"}', 400)
    try:
        sc.schedule_reboot()
    except OSError as e:
        return _error(e)
    return jsonify({'success': True, 'rebooting': True, 'delay': sc.ACTION_DELAY_S})
