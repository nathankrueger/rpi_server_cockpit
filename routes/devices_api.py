"""Device API routes — external networked appliances (BluOS players, etc.).

Devices are a tile category distinct from services/automations/stats: each has
a `type` that maps to a backend dispatcher (utils/device_types.py) and a
frontend renderer. This blueprint exposes the device list, a status snapshot,
a command endpoint, and an artwork proxy.
"""
from flask import Blueprint, jsonify, request, Response

from config_loader import get_all_devices, get_device_config
from app_state import device_status_cache, device_art_urls, device_status_lock, device_status_heard
from machines.service import machines
from utils.device_types import (
    run_command,
    get_status_for,
    get_library,
    parse_command_value,
    split_client_status,
)
from utils import bluos_utils, media_browse, media_index
from utils.onlookers import devices as onlookers

devices_bp = Blueprint('devices', __name__)

# Commands that carry a numeric `value` payload.
_VALUE_ACTIONS = {'volume', 'seek'}

# How long a look waits for the players' first answer (tens of ms on the LAN);
# one that's slower, or off, comes with the `device_status` event.
FIRST_ANSWER_S = 1.0


@devices_bp.route('/api/devices')
def get_devices():
    """Get all device configurations (safe fields only) for rendering.

    Includes the volume slew/cap hints the frontend needs so the slider can be
    rate-limited and capped client-side.
    """
    result = []
    for d in get_all_devices():
        library = get_library(d)
        result.append({
            'id': d['id'],
            'type': d.get('type'),
            'display_name': d.get('display_name', d['id'].upper()),
            'group': d.get('group'),
            'volume_max': int(d.get('volume_max', 60)),
            'volume_max_step': int(d.get('volume_max_step', 2)),
            'volume_tick_ms': int(d.get('volume_tick_ms', 250)),
            # Library browser (Browse / Search on the tile): where it opens, or None.
            'library': {'home': library['home']} if library else None,
        })
    return jsonify(result)


@devices_bp.route('/api/devices/status')
def get_devices_status():
    """Snapshot of the latest device statuses; empty while nobody looks at them
    (it's in the page's HTML, also when its Devices are folded)."""
    with device_status_lock:
        return jsonify(dict(device_status_cache))


@devices_bp.route('/api/devices/look')
def look_at_devices():
    """Somebody looks at the Devices section: for the next 50 s its players and
    remote machines are asked how they are (utils/onlookers.py; the page repeats
    it as the `look_at_devices` event). Answers {players, machines}: the players
    as they are now, the machines as far as they've answered."""
    onlookers.look()
    if get_all_devices():
        device_status_heard.wait(FIRST_ANSWER_S)
    with device_status_lock:
        players = dict(device_status_cache)
    return jsonify({'players': players, 'machines': machines().public()})


@devices_bp.route('/api/device/<device_id>/command', methods=['POST'])
def device_command(device_id):
    """Dispatch a command to a device.

    Body: {action: play|pause|toggle|next|prev|volume|seek, value?: number}.
    Volume is hard-clamped to the device's volume_max inside the dispatcher.
    Returns the fresh status for fast UI feedback.
    """
    device = get_device_config(device_id)
    if not device:
        return jsonify({'success': False, 'error': 'Unknown device'}), 404

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    action = data.get('action')
    value = data.get('value') if action in _VALUE_ACTIONS else None

    if action in _VALUE_ACTIONS:
        if value is None:
            return jsonify({'success': False, 'error': f"'{action}' requires a value"}), 400
        value = parse_command_value(value)
        if value is None:
            return jsonify({'success': False, 'error': f"'{action}' value must be a finite number"}), 400

    try:
        ok = run_command(device, action, value)
        if not ok:
            return jsonify({'success': False, 'error': f"Unsupported action: {action}"}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 502

    return jsonify({'success': True, 'status': _fresh_status(device_id, device)})


def _fresh_status(device_id, device):
    """Poll the device right after a command, for immediate UI feedback (and
    the shared cache). None on a transient failure; the poller catches up."""
    try:
        raw_status = get_status_for(device)
        raw_status['online'] = True
        status, art_url = split_client_status(device_id, raw_status)
        with device_status_lock:
            if onlookers.anyone():      # else nobody keeps it up to date
                device_status_cache[device_id] = status
            device_art_urls[device_id] = art_url
        return status
    except Exception:
        return None


def _library_device(device_id):
    """(device, library handlers, None) or (None, None, error response)."""
    device = get_device_config(device_id)
    if not device:
        return None, None, (jsonify({'success': False, 'error': 'Unknown device'}), 404)
    library = get_library(device)
    if not library:
        return None, None, (jsonify({'success': False, 'error': 'This device has no library to browse'}), 400)
    return device, library, None


@devices_bp.route('/api/device/<device_id>/browse')
def device_browse(device_id):
    """One page of the device's library (utils/media_browse.py for the shape).

    ?key= a browse key from an earlier page (none = the top menu: sources);
    ?q= search, with key = a source's search_key.
    """
    device, library, error = _library_device(device_id)
    if error:
        return error
    key = request.args.get('key') or None
    query = (request.args.get('q') or '').strip()
    if key and len(key) > media_browse.MAX_KEY_LEN:
        return jsonify({'success': False, 'error': 'Browse key too long'}), 400
    if len(query) > media_browse.MAX_QUERY_LEN:
        return jsonify({'success': False, 'error': 'Search is too long'}), 400
    if query and not key:
        return jsonify({'success': False, 'error': 'Search needs a source (key)'}), 400
    try:
        if query:
            page = media_browse.search(device_id, device, library, key, query)
        else:
            page = media_browse.client_page(device_id, library['browse'](device, key, None), library['is_action'])
    except Exception as e:
        return jsonify({'success': False, 'error': f"The player didn't answer: {e}"}), 502
    return jsonify(page)


@devices_bp.route('/api/device/<device_id>/suggest')
def device_suggest(device_id):
    """Quick-search suggestions for the tile's search field, from the
    dashboard's index of the library (utils/media_index.py).

    ?q= what's typed (none: just make sure the index is built or being built,
    which the field asks on focus); ?n= results per kind (1-20, default a few
    of each). Answers {q, source: index|player|null, building, count,
    search_key, sections: [{title, kind, items}]}; a song's item carries its
    `album` (an item) when the index knows it.
    """
    device, library, error = _library_device(device_id)
    if error:
        return error
    query = (request.args.get('q') or '').strip()
    if len(query) > media_browse.MAX_QUERY_LEN:
        return jsonify({'success': False, 'error': 'Search is too long'}), 400
    per_kind = None
    if request.args.get('n'):
        try:
            n = max(1, min(media_index.MAX_PER_KIND, int(request.args['n'])))
        except ValueError:
            return jsonify({'success': False, 'error': 'n must be a number'}), 400
        per_kind = {k: n for k in media_index.KINDS}
    try:
        return jsonify(media_index.suggest(device_id, device, library, query, per_kind))
    except Exception as e:
        return jsonify({'success': False, 'error': f"The player didn't answer: {e}"}), 502


@devices_bp.route('/api/device/<device_id>/play', methods=['POST'])
def device_play(device_id):
    """Follow a play link from a library page. Body: {token} (an item's
    `play` / `action`). Returns the fresh status, like /command."""
    device, library, error = _library_device(device_id)
    if error:
        return error
    data = request.get_json(silent=True)
    token = data.get('token') if isinstance(data, dict) else None
    path = media_browse.verify(device_id, 'act', token)
    if path is None:
        return jsonify({'success': False, 'error': 'That link is out of date: reopen the page and try again'}), 403
    if not library['is_action'](path):
        return jsonify({'success': False, 'error': 'Not a playback action'}), 400
    try:
        library['run'](device, path)
    except Exception as e:
        return jsonify({'success': False, 'error': f"The player didn't play it: {e}"}), 502
    return jsonify({'success': True, 'status': _fresh_status(device_id, device)})


@devices_bp.route('/api/device/<device_id>/browse_art')
def device_browse_art(device_id):
    """Artwork for a library item: ?t= its signed image link (so this only
    fetches what a page listed), ?w= the width wanted in device pixels (the
    player scales its own covers). image/* only, like /art."""
    device, library, error = _library_device(device_id)
    if error:
        return error
    image = media_browse.verify(device_id, 'img', request.args.get('t'))
    if image is None:
        return jsonify({'error': 'Unknown image'}), 404
    try:
        width = max(32, min(1024, int(request.args.get('w', '0')))) if request.args.get('w') else None
    except ValueError:
        width = None
    url = library['image_url'](device, image, width)
    if not url:
        return jsonify({'error': 'Unknown image'}), 404
    try:
        data, content_type = bluos_utils.fetch_artwork(url)
    except Exception as e:
        return jsonify({'error': str(e)}), 502
    if not content_type.split(';', 1)[0].strip().lower().startswith('image/'):
        return jsonify({'error': 'Artwork is not an image'}), 502
    # The URL names the image (a signed link + size), so it can be cached;
    # a server restart signs anew, i.e. new URLs.
    return Response(data, content_type=content_type, headers={
        'Cache-Control': 'private, max-age=86400',
        'X-Content-Type-Options': 'nosniff',
    })


@devices_bp.route('/api/device/<device_id>/art')
def device_art(device_id):
    """Proxy the current album artwork bytes for a device.

    Reads the current image URL from the server-side art-URL map (the client
    only ever sees this route's path) and streams the bytes, keeping the device
    address off the client and sidestepping relative-URL / redirect /
    mixed-content issues. Any query string (the `k` cache key in the status
    payload's `image`, or the frontend's own `ts`) is ignored.

    Only image/* responses are passed through, with nosniff: the upstream URL
    comes from the player (often a third-party artwork host), and relaying an
    arbitrary Content-Type would let it serve HTML/JS from the dashboard origin.
    """
    if not get_device_config(device_id):
        return jsonify({'error': 'Unknown device'}), 404

    with device_status_lock:
        image_url = device_art_urls.get(device_id)
    if not image_url:
        return jsonify({'error': 'No artwork available'}), 404

    try:
        data, content_type = bluos_utils.fetch_artwork(image_url)
    except Exception as e:
        return jsonify({'error': str(e)}), 502

    if not content_type.split(';', 1)[0].strip().lower().startswith('image/'):
        return jsonify({'error': 'Artwork is not an image'}), 502

    return Response(data, content_type=content_type, headers={
        'Cache-Control': 'no-cache',
        'X-Content-Type-Options': 'nosniff',
    })
