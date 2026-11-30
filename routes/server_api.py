"""Server controls: version info, check for updates, restart / update the
webserver, reboot the host. See utils/server_control.py."""
import json
import logging
import threading
import time

from flask import Blueprint, jsonify, request

from utils import server_control as sc

server_bp = Blueprint('server', __name__)
logger = logging.getLogger(__name__)

# Client-side diagnostics (static/app.js `jumpReporter`): a page that scrolls
# with no user input reports what resized just before. Logged, never stored;
# capped so a misbehaving tab can't flood the journal.
_CLIENT_LOG_MAX_BYTES = 32768
_CLIENT_LOG_PER_MIN = 20
_client_log_lock = threading.Lock()
_client_log_times = []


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


@server_bp.route('/api/client/scroll_jump', methods=['POST'])
def client_scroll_jump():
    """A browser saw its page scroll by itself; log what it measured."""
    raw = request.get_data(cache=False, as_text=True) or ''
    if len(raw) > _CLIENT_LOG_MAX_BYTES:
        return _error('report too large', 413)
    try:
        report = json.loads(raw)
    except ValueError:
        return _error('expected JSON', 400)
    if not isinstance(report, dict):
        return _error('expected a JSON object', 400)
    now = time.monotonic()
    with _client_log_lock:
        _client_log_times[:] = [t for t in _client_log_times if now - t < 60]
        if len(_client_log_times) >= _CLIENT_LOG_PER_MIN:
            return jsonify({'success': True, 'logged': False})
        _client_log_times.append(now)
    logger.warning('scroll-jump from %s: %s', request.remote_addr, json.dumps(report, separators=(',', ':')))
    return jsonify({'success': True, 'logged': True})
