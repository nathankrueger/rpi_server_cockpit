"""Service status checking and control utilities."""
import psutil

from utils.subprocess_helper import run as _run


def check_service_status(service_name):
    """Check if a systemd service is active."""
    try:
        result = _run(
            ['systemctl', 'is-active', service_name],
            capture_output=True,
            text=True,
            timeout=5
        )
        return result.stdout.strip() == 'active'
    except Exception as e:
        print(f"Error checking {service_name}: {e}")
        return False


# Properties read for every monitored unit in one `systemctl show` call.
_SHOW_PROPS = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID', 'NRestarts',
               'ActiveEnterTimestampMonotonic')


def _parse_show_blocks(stdout):
    """`systemctl show a b c` prints one KEY=VALUE block per unit, blank-line
    separated, in the order the units were given."""
    blocks = []
    current = {}
    for line in stdout.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
            continue
        key, sep, value = line.partition('=')
        if sep:
            current[key] = value
    if current:
        blocks.append(current)
    return blocks


def _memory_for_pid(main_pid):
    """RSS of a process plus all its children, in bytes (None if unreadable)."""
    if not main_pid:
        return None
    try:
        main_process = psutil.Process(main_pid)
        total = main_process.memory_info().rss
        for child in main_process.children(recursive=True):
            try:
                total += child.memory_info().rss
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                continue
        return total
    except (psutil.NoSuchProcess, psutil.AccessDenied):
        return None


def get_services_info(unit_names):
    """Status of many systemd units with ONE subprocess call.

    Returns {unit_name: {running, memory_bytes, state, substate, restarts,
    since}} where `since` is the epoch time the unit last became active (None
    when it isn't running) and `restarts` is systemd's NRestarts (automatic
    restarts since the unit was last started by hand). Replaces the two
    subprocess calls per service (`is-active` + `show MainPID`) the status
    broadcaster used to make every interval. Raises on a failed call so the
    caller can fall back to the per-unit path.
    """
    units = list(dict.fromkeys(unit_names))
    if not units:
        return {}
    result = _run(
        ['systemctl', 'show', '--property=' + ','.join(_SHOW_PROPS), '--', *units],
        capture_output=True, text=True, timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or f'systemctl show exited {result.returncode}')
    blocks = _parse_show_blocks(result.stdout)
    if len(blocks) != len(units):
        raise RuntimeError(f'systemctl show returned {len(blocks)} blocks for {len(units)} units')

    boot_time = psutil.boot_time()
    info = {}
    for unit, props in zip(units, blocks):
        running = props.get('ActiveState') == 'active'
        try:
            main_pid = int(props.get('MainPID') or 0)
        except ValueError:
            main_pid = 0
        try:
            restarts = int(props.get('NRestarts') or 0)
        except ValueError:
            restarts = 0
        since = None
        try:
            mono_us = int(props.get('ActiveEnterTimestampMonotonic') or 0)
            if running and mono_us > 0:
                since = round(boot_time + mono_us / 1e6, 1)
        except ValueError:
            pass
        info[unit] = {
            'running': running,
            'memory_bytes': _memory_for_pid(main_pid) if running else None,
            'state': props.get('ActiveState') or None,
            'substate': props.get('SubState') or None,
            'restarts': restarts,
            'since': since,
        }
    return info


def get_service_logs(unit_name, lines=200, priority=None):
    """Tail a unit's journal (newest last). The unit must come from config,
    never from the client; `lines` is clamped and `priority` whitelisted."""
    lines = max(10, min(int(lines), 2000))
    cmd = ['journalctl', '-u', unit_name, '-n', str(lines), '--no-pager', '-o', 'short-iso', '--no-hostname']
    if priority in ('emerg', 'alert', 'crit', 'err', 'warning', 'notice', 'info', 'debug'):
        cmd += ['-p', priority]
    result = _run(cmd, capture_output=True, text=True, timeout=10)
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError(result.stderr.strip() or f'journalctl exited {result.returncode}')
    return result.stdout


def get_service_memory_usage(service_name):
    """Get memory usage (RSS) in bytes for a systemd service, including child processes.

    Args:
        service_name: The systemd service unit name

    Returns:
        int: Memory usage in bytes, or None if service is not running or can't be determined
    """
    try:
        result = _run(
            ['systemctl', 'show', '-p', 'MainPID', service_name],
            capture_output=True,
            text=True,
            timeout=5
        )
        if result.returncode != 0:
            return None

        main_pid_str = result.stdout.strip().split('=')[1]
        if not main_pid_str or main_pid_str == '0':
            return None

        main_pid = int(main_pid_str)
        if main_pid == 0:
            return None

        try:
            main_process = psutil.Process(main_pid)
            total_memory = main_process.memory_info().rss

            for child in main_process.children(recursive=True):
                try:
                    total_memory += child.memory_info().rss
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue

            return total_memory
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            return None

    except Exception as e:
        print(f"Error getting memory usage for {service_name}: {e}")
        return None


def control_service(service_name, action, on_start_callback=None, on_stop_callback=None):
    """Start, stop or restart a systemd service.

    A successful restart leaves the service running, so it fires
    on_start_callback just like a start.
    """
    if action not in ('start', 'stop', 'restart'):
        return False, f'Invalid action: {action}'
    try:
        result = _run(
            ['sudo', 'systemctl', action, service_name],
            capture_output=True,
            text=True,
            timeout=30
        )
        success = result.returncode == 0

        if success:
            if action in ('start', 'restart') and on_start_callback:
                on_start_callback(service_name)
            elif action == 'stop' and on_stop_callback:
                on_stop_callback(service_name)

        return success, result.stderr if not success else ''
    except Exception as e:
        return False, str(e)
