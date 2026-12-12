"""Did the host reboot, and how? (stdlib only: the gunicorn master imports this at exit)

Reboots are detected with the kernel's per-boot UUID, /proc/sys/kernel/random/boot_id,
not by watching uptime fall: it changes exactly once per boot, and unlike the
boot time psutil derives (wall clock minus uptime) it doesn't move when NTP
steps the Pi's clock just after boot.

host_state.json (repo root, gitignored) is the dashboard's notebook about the
current boot:

    boot_id               which boot this record is about
    booted_at             when it booted (wall clock, set once the clock is synced)
    alive_at              heartbeat, every HEARTBEAT_S while the dashboard runs
    clean_stop_at         the dashboard was stopped normally (gunicorn on_exit /
                          atexit): systemd stops it this way on every clean shutdown
    reboot_requested_at   the Restart host button was pressed (utils/server_control.py)
    pending_reboot        a reboot report not yet handed to the notifier
    last_reboot           the most recent reboot report, for the System tab

At startup, begin_boot() compares the stored boot_id with the current one. A
different one means the host rebooted, classified from the old record:
"requested" (the button, shortly before the end), "clean" (a normal shutdown,
e.g. `sudo reboot` over SSH), or "crash" (no clean stop: crash, hang, power loss).
"""
import json
import os
import threading
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STATE_FILE = os.environ.get('COCKPIT_HOST_STATE', os.path.join(REPO, 'host_state.json'))
BOOT_ID_FILE = '/proc/sys/kernel/random/boot_id'
UPTIME_FILE = '/proc/uptime'
TIMESYNC_FLAG = '/run/systemd/timesync/synchronized'
HEARTBEAT_S = 60
# A button press counts for the reboot that followed only if it came shortly
# before the dashboard was last seen (a failed reboot days earlier doesn't).
REQUEST_FRESH_S = 900

_lock = threading.Lock()


def read_boot_id():
    try:
        with open(BOOT_ID_FILE) as f:
            return f.read().strip() or None
    except OSError:
        return None


def read_uptime():
    try:
        with open(UPTIME_FILE) as f:
            return float(f.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def clock_synced():
    return os.path.exists(TIMESYNC_FLAG)


def load(path=None):
    try:
        with open(path or STATE_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save(data, path=None):
    path = path or STATE_FILE
    tmp = path + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(data, f, separators=(',', ':'))
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _update_current(fn, path=None):
    """Apply fn(record) to this boot's record and save. Never raises."""
    try:
        with _lock:
            data = load(path)
            bid = read_boot_id()
            if not data or (bid and data.get('boot_id') != bid):
                return False
            fn(data)
            save(data, path)
            return True
    except Exception as e:
        print(f'host_state: update failed: {e}')
        return False


def heartbeat(now=None, path=None):
    now = time.time() if now is None else now
    return _update_current(lambda d: d.__setitem__('alive_at', now), path)


def mark_clean_stop(path=None):
    """The dashboard is stopping normally (called from gunicorn's on_exit / atexit)."""
    now = time.time()
    return _update_current(lambda d: d.__setitem__('clean_stop_at', now), path)


def mark_reboot_requested(path=None):
    """The dashboard's Restart host button is about to reboot the host."""
    now = time.time()
    return _update_current(lambda d: d.__setitem__('reboot_requested_at', now), path)


def classify(old, now):
    """The report for a reboot, from the previous boot's record."""
    clean_at = old.get('clean_stop_at')
    last_seen = max([t for t in (old.get('alive_at'), clean_at) if isinstance(t, (int, float))], default=None)
    req = old.get('reboot_requested_at')
    requested = isinstance(req, (int, float)) and last_seen is not None and req >= last_seen - REQUEST_FRESH_S
    return {
        'how': 'requested' if requested else 'clean' if clean_at else 'crash',
        'detected_at': now,
        'last_seen': last_seen,
        'clean_stop_at': clean_at,
        'reboot_requested_at': req,
        'prev_booted_at': old.get('booted_at'),
        'booted_at': None,
    }


def begin_boot(path=None, now=None, boot_id=None, uptime=None):
    """Called once at startup. Records the current boot and returns what happened:

    {'kind': 'first_run'} | {'kind': 'same_boot', 'pending': report|None} |
    {'kind': 'reboot', 'report': report}

    A reboot's report is stored as `pending_reboot` until finish_reboot() is
    called, so a dashboard that dies before notifying still notifies next start.
    """
    now = time.time() if now is None else now
    boot_id = boot_id or read_boot_id()
    uptime = read_uptime() if uptime is None else uptime
    with _lock:
        old = load(path)
        if not old.get('boot_id'):
            save({'boot_id': boot_id, 'booted_at': now - uptime if uptime is not None else None, 'alive_at': now}, path)
            return {'kind': 'first_run'}
        if old['boot_id'] == boot_id:
            # The webserver restarted; the host didn't
            old['alive_at'] = now
            old['clean_stop_at'] = None
            save(old, path)
            return {'kind': 'same_boot', 'pending': old.get('pending_reboot')}
        report = classify(old, now)
        save({'boot_id': boot_id, 'booted_at': None, 'alive_at': now,
              'pending_reboot': report, 'last_reboot': old.get('last_reboot')}, path)
        return {'kind': 'reboot', 'report': report}


def finish_reboot(booted_at, path=None):
    """The reboot report has been handed to the notifier (or deliberately not)."""
    def done(d):
        report = d.pop('pending_reboot', None)
        d['booted_at'] = booted_at
        if report:
            report['booted_at'] = booted_at
            d['last_reboot'] = report
    return _update_current(done, path)
