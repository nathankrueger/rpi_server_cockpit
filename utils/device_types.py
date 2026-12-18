"""Device-type dispatch registry.

Maps a device's `type` to (a) a status poller and (b) a set of command
handlers. The broadcaster uses `get_status`; the command route uses `commands`.
Adding a new device kind (e.g. an IP camera) means registering one new entry
here plus a frontend renderer — no other wiring.

Each command handler takes `(device_config, value)` where `value` is the
optional numeric payload from the request (used by volume/seek).
"""
import hashlib
import math
import urllib.parse

from utils import bluos_utils


def _port(device):
    return device.get('port', bluos_utils.DEFAULT_PORT)


def _clamp_volume(device, value):
    """Clamp a requested volume into [0, volume_max] — hard safety cap so no
    client can drive the player past the configured limit."""
    vmax = int(device.get('volume_max', 60))
    return max(0, min(vmax, int(value)))


def parse_command_value(value):
    """Validate a client-supplied numeric command payload (volume/seek).

    Returns a finite float, or None if the value isn't a usable number. bool is
    rejected explicitly (it is an int subclass, so `True` would mean volume 1);
    numeric strings are accepted since int() always accepted them.
    """
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def art_proxy_path(device_id, raw_image_url):
    """Address-free stand-in for a device's artwork URL, for the browser.

    The raw URL usually embeds the player's LAN address; the browser only needs
    to know *whether* there is art and when it changes, so it gets the proxy
    path plus a short hash of the raw URL as a cache key.
    """
    key = hashlib.sha256(raw_image_url.encode('utf-8')).hexdigest()[:16]
    return f"/api/device/{urllib.parse.quote(device_id, safe='')}/art?k={key}"


def split_client_status(device_id, status):
    """Split a polled status into (client_copy, raw_image_url).

    client_copy is what may be cached for /api/devices/status and broadcast as
    `device_status`: identical except that `image` is the art-proxy path
    instead of the device's own URL. raw_image_url (or None) stays server-side
    for the proxy to fetch.
    """
    client = dict(status)
    raw = client.get('image')
    client['image'] = art_proxy_path(device_id, raw) if raw else None
    return client, raw


DEVICE_TYPES = {
    'bluos': {
        'get_status': lambda dev: bluos_utils.get_status(dev['host'], _port(dev)),
        'commands': {
            'play': lambda dev, value: bluos_utils.play(dev['host'], _port(dev)),
            'pause': lambda dev, value: bluos_utils.pause(dev['host'], _port(dev)),
            'toggle': lambda dev, value: bluos_utils.toggle(dev['host'], _port(dev)),
            'next': lambda dev, value: bluos_utils.skip(dev['host'], _port(dev)),
            'prev': lambda dev, value: bluos_utils.back(dev['host'], _port(dev)),
            'seek': lambda dev, value: bluos_utils.seek(dev['host'], _port(dev), max(0, int(value))),
            'volume': lambda dev, value: bluos_utils.set_volume(
                dev['host'], _port(dev), _clamp_volume(dev, value)
            ),
        },
        # Library browser (utils/media_browse.py): pages in bluos_utils.parse_browse's
        # shape, play links limited to is_action, `home` = the source it opens on.
        'library': {
            'home': 'LocalMusic:',
            'browse': lambda dev, key, query: bluos_utils.browse(dev['host'], _port(dev), key, query),
            'run': lambda dev, path: bluos_utils.run_action(dev['host'], _port(dev), path),
            'is_action': bluos_utils.is_action_path,
            'image_url': lambda dev, image, width: bluos_utils.artwork_url(image, dev['host'], _port(dev), width),
        },
    },
}


def get_library(device):
    """The device type's library handlers, or None if it has no library."""
    return (DEVICE_TYPES.get(device.get('type')) or {}).get('library')


def get_status_for(device):
    """Poll a device's status via its type handler. Raises on unknown type."""
    handler = DEVICE_TYPES.get(device.get('type'))
    if not handler:
        raise ValueError(f"Unknown device type: {device.get('type')}")
    return handler['get_status'](device)


def run_command(device, action, value=None):
    """Dispatch a command to a device by type. Returns False for unknown
    type/action, True on success."""
    handler = DEVICE_TYPES.get(device.get('type'))
    if not handler:
        return False
    command = handler['commands'].get(action)
    if not command:
        return False
    command(device, value)
    return True
