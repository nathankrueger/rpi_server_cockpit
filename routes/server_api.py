"""Server controls: version info, check for updates, restart / update the
webserver, reboot the host. See utils/server_control.py."""
import collections
import json
import logging
import threading
import time

from flask import Blueprint, jsonify, request

from utils import server_control as sc

server_bp = Blueprint('server', __name__)
logger = logging.getLogger(__name__)

# Client-side diagnostics (static/app.js `jumpReporter`): a page that scrolls
# by itself reports what it measured around the jump. Logged to the journal,
# and the last few kept in memory (never on disk) so they can be read back over
# HTTP from a machine whose journal you can't reach. Capped so a misbehaving
# tab can't flood either.
_CLIENT_LOG_MAX_BYTES = 32768
_CLIENT_LOG_PER_MIN = 20
_CLIENT_LOG_KEEP = 50
_client_log_lock = threading.Lock()
_client_log_times = []
_client_log_recent = collections.deque(maxlen=_CLIENT_LOG_KEEP)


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
        _client_log_recent.append({'at': time.time(), 'from': request.remote_addr, 'report': report})
    logger.warning('scroll-jump from %s: %s', request.remote_addr, json.dumps(report, separators=(',', ':')))
    return jsonify({'success': True, 'logged': True})


@server_bp.route('/api/client/scroll_jumps', methods=['GET'])
def client_scroll_jumps():
    """The last reports this process received, newest last."""
    with _client_log_lock:
        recent = list(_client_log_recent)
    return jsonify({'reports': recent})


# Page-load timing, as each browser measured it (Cockpit.loadReporter): kept
# in memory only, like the jump reports, so a slow load on a phone can be read
# back from here instead of guessed at.
_load_log_lock = threading.Lock()
_load_log_times = []
_load_log_recent = collections.deque(maxlen=_CLIENT_LOG_KEEP)


def _safe_area_summary(report):
    """' insets=guessed,62/0/34/0@118ms': how a home-screen app's safe-area
    insets settled (Cockpit.safeArea): whether last launch's were stood in, and
    the real ones and when they arrived, or 'timeout' if they never did."""
    sa = report.get('safeArea')
    if not isinstance(sa, dict) or not sa.get('standalone'):
        return ''
    settled = sa.get('settled') if isinstance(sa.get('settled'), dict) else {}
    insets = settled.get('insets') if isinstance(settled.get('insets'), list) else []
    how = 'guessed' if sa.get('guess') else 'unguessed'
    if settled.get('why') == 'insets':
        return f" insets={how},{'/'.join(str(v) for v in insets)}@{settled.get('t')}ms"
    return f" insets={how},{settled.get('why') or 'pending'}"


@server_bp.route('/api/client/load_report', methods=['POST'])
def client_load_report():
    """A browser finished loading a page; keep (and log a line of) its timing."""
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
    with _load_log_lock:
        _load_log_times[:] = [t for t in _load_log_times if now - t < 60]
        if len(_load_log_times) >= _CLIENT_LOG_PER_MIN:
            return jsonify({'success': True, 'logged': False})
        _load_log_times.append(now)
        _load_log_recent.append({'at': time.time(), 'from': request.remote_addr, 'report': report})
    nav = report.get('nav') if isinstance(report.get('nav'), dict) else {}
    paints = report.get('paints') if isinstance(report.get('paints'), dict) else {}
    logger.warning('load-report from %s: %s %s firstByte=%s html=%s dcl=%s fcp=%s load=%s%s',
                request.remote_addr, report.get('page'), 'standalone' if report.get('standalone') else 'tab',
                nav.get('responseStart'), nav.get('responseEnd'), nav.get('domContentLoadedEventEnd'),
                paints.get('first-contentful-paint'), nav.get('loadEventEnd'), _safe_area_summary(report))
    return jsonify({'success': True, 'logged': True})


@server_bp.route('/api/client/load_reports', methods=['GET'])
def client_load_reports():
    """The last load reports this process received, newest last."""
    with _load_log_lock:
        recent = list(_load_log_recent)
    return jsonify({'reports': recent})
