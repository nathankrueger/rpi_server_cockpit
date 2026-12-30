"""Device status broadcasting background thread.

Polls every configured device (BluOS players, etc.) by dispatching on its
`type`, caches the result, and pushes it to all clients over the `device_status`
WebSocket event. One offline/erroring device is reported as offline without
killing the loop. Only while somebody looks at them (utils/onlookers.py).
"""
import time

from config_loader import get_all_devices
from app_state import (
    device_status_cache,
    device_art_urls,
    device_status_lock,
    device_status_heard,
    server_config_lock,
    get_socketio,
)
import app_state
from utils.device_types import get_status_for, split_client_status
from utils.onlookers import devices as onlookers


def device_status_broadcaster():
    """Background thread that polls devices and broadcasts to all clients."""
    print("Device status broadcaster started")

    while True:
        if not onlookers.anyone():
            # What's playing now, and how loud, isn't what the next one to look should be told
            device_status_heard.clear()
            with device_status_lock:
                device_status_cache.clear()
            onlookers.wait()
        try:
            status = {}
            art_urls = {}
            for device in get_all_devices():
                device_id = device['id']
                try:
                    info = get_status_for(device)
                    info['online'] = True
                    # Clients get the art-proxy path, never the device's own URL.
                    status[device_id], art_urls[device_id] = split_client_status(device_id, info)
                except Exception as e:
                    status[device_id] = {'online': False, 'error': str(e)}
                    art_urls[device_id] = None

            with device_status_lock:
                device_status_cache.update(status)
                device_art_urls.update(art_urls)
            device_status_heard.set()
            socketio = get_socketio()
            if socketio:
                socketio.emit('device_status', status, namespace='/')
        except Exception as e:
            print(f"Error in device status broadcaster: {e}")
        # Read interval from config each iteration (allows runtime changes)
        with server_config_lock:
            interval = app_state.server_config['device_status_interval']
        time.sleep(interval)
