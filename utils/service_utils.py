"""Service status checking and control utilities.

A unit belongs to the system or, with `user=True`, to the dashboard user's own
systemd (`systemctl --user`; `"kind": "systemd-user"` in service_config).
"""
import json
import os
import re

import psutil

from utils.subprocess_helper import run as _run


def is_user_unit(service):
    """Whether a configured service is one of the user's own units."""
    return service.get('kind') == 'systemd-user'


def _systemctl(args, user=False, sudo=False, timeout=5):
    if not user:
        return _run([*(['sudo'] if sudo else []), 'systemctl', *args], capture_output=True, text=True, timeout=timeout)
    # A user's systemd is reached through this directory, which only a login
    # session is told about; the dashboard's own service isn't one.
    env = {**os.environ, 'XDG_RUNTIME_DIR': os.environ.get('XDG_RUNTIME_DIR') or f'/run/user/{os.getuid()}'}
    return _run(['systemctl', '--user', *args], capture_output=True, text=True, timeout=timeout, env=env)


def check_service_status(service_name, user=False):
    """Check if a systemd service is active."""
    try:
        result = _systemctl(['is-active', service_name], user)
        return result.stdout.strip() == 'active'
    except Exception as e:
        print(f"Error checking {service_name}: {e}")
        return False


# Properties read for every monitored unit in one `systemctl show` call.
_SHOW_PROPS = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID', 'NRestarts',
               'ActiveEnterTimestampMonotonic', 'Result')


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


def get_services_info(unit_names, user=False):
    """Status of many systemd units with ONE subprocess call (all the system's, or all the user's).

    Returns {unit_name: {running, memory_bytes, state, substate, restarts,
    since, result}} where `since` is the epoch time the unit last became active
    (None when it isn't running), `restarts` is systemd's NRestarts (how many
    times systemd restarted it on its own; a manual restart doesn't count) and
    `result` how its last run ended ('success', 'exit-code', ...). Replaces the two
    subprocess calls per service (`is-active` + `show MainPID`) the status
    broadcaster used to make every interval. Raises on a failed call so the
    caller can fall back to the per-unit path.
    """
    units = list(dict.fromkeys(unit_names))
    if not units:
        return {}
    result = _systemctl(['show', '--property=' + ','.join(_SHOW_PROPS), '--', *units], user, timeout=10)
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
            'result': props.get('Result') or None,
        }
    return info


# systemd's own journal messages about a unit (PID 1, field UNIT=; for a user's
# unit that user's systemd, field USER_UNIT=), by
# MESSAGE_ID (catalog: `journalctl --list-catalog`). Stable since systemd 2xx.
UNIT_MESSAGES = {
    'de5b426a63be47a7b6ac3eaac82e2f6f': 'stopping',           # "Stopping X..." (a stop job: someone asked)
    '9d1aaa27d60140bd96365438aad20286': 'stopped',            # "Stopped X." (JOB_TYPE stop or restart)
    '7d4958e842da4a758f6c1cdc7b36dcc5': 'starting',
    '39f53479d3a045ac8e11786248231fbf': 'started',
    'be02cf6855d2428ba40df7e9d022f03d': 'start_failed',       # "Failed to start X."
    '98e322203f7a4ed290d09fe03c09fe15': 'exited',             # a process of the unit exited (EXIT_CODE/STATUS)
    'd9b373ed55a64feb8242e02dbe79a49c': 'failed',             # "Failed with result 'R'." (UNIT_RESULT)
    '5eb03494b6584870a536b337290809b3': 'restart_scheduled',  # systemd restarting it on its own (N_RESTARTS)
    '7ad2d189f7e94e70a38c781354912448': 'deactivated',        # "Deactivated successfully."
}
_JOURNAL_FIELDS = 'MESSAGE_ID,UNIT,USER_UNIT,JOB_TYPE,UNIT_RESULT,EXIT_CODE,EXIT_STATUS,COMMAND,N_RESTARTS'


def parse_unit_events(stdout, unit=None):
    """`journalctl -o json` lines → [{at, kind, job, result, exit_code,
    exit_status, n_restarts}] for the messages in UNIT_MESSAGES, oldest first."""
    events = []
    for line in stdout.splitlines():
        try:
            d = json.loads(line)
        except ValueError:
            continue
        kind = UNIT_MESSAGES.get(d.get('MESSAGE_ID'))
        if not kind or (unit and unit not in (d.get('UNIT'), d.get('USER_UNIT'))):
            continue
        try:
            at = int(d.get('__REALTIME_TIMESTAMP')) / 1e6
        except (TypeError, ValueError):
            continue
        n = d.get('N_RESTARTS')
        events.append({
            'at': at, 'kind': kind, 'job': d.get('JOB_TYPE'), 'result': d.get('UNIT_RESULT'),
            'exit_code': d.get('EXIT_CODE'), 'exit_status': d.get('EXIT_STATUS'),
            'n_restarts': int(n) if isinstance(n, str) and n.isdigit() else None,
        })
    events.sort(key=lambda e: e['at'])
    return events


def _full_name(unit_name):
    """'gateway' → 'gateway.service', as systemctl reads it. The journal's own
    fields match only the full name, and a config has either."""
    if re.search(r'\.(service|socket|timer|path|mount|automount|target|slice|scope|swap|device)$', unit_name):
        return unit_name
    return f'{unit_name}.service'


def get_unit_events(unit_name, since=None, this_boot=False, user=False):
    """What systemd itself logged about a unit since `since` (epoch seconds),
    or in the current boot. None when the journal can't be read (the user
    isn't in the adm / systemd-journal group): callers must treat that as
    "unknown", not "nothing happened"."""
    cmd = ['journalctl', '-o', 'json', '--no-pager', f'--output-fields={_JOURNAL_FIELDS}']
    if this_boot:
        cmd.append('-b')
    if since is not None:
        cmd.append(f'--since=@{int(since)}')
    unit_name = _full_name(unit_name)
    if user:
        cmd += [f'_SYSTEMD_UNIT=user@{os.getuid()}.service', '_COMM=systemd', f'USER_UNIT={unit_name}']
    else:
        cmd += ['_PID=1', f'UNIT={unit_name}']
    try:
        result = _run(cmd, capture_output=True, text=True, timeout=10)
    except Exception as e:
        print(f'Reading the journal for {unit_name} failed: {e}')
        return None
    err = result.stderr or ''
    if result.returncode != 0 or 'not seeing messages' in err or 'insufficient permissions' in err:
        return None
    return parse_unit_events(result.stdout, unit_name)


def get_service_logs(unit_name, lines=200, priority=None, user=False):
    """Tail a unit's journal (newest last). The unit must come from config,
    never from the client; `lines` is clamped and `priority` whitelisted."""
    lines = max(10, min(int(lines), 2000))
    cmd = ['journalctl', '--user-unit' if user else '-u', unit_name, '-n', str(lines), '--no-pager', '-o', 'short-iso', '--no-hostname']
    if priority in ('emerg', 'alert', 'crit', 'err', 'warning', 'notice', 'info', 'debug'):
        cmd += ['-p', priority]
    result = _run(cmd, capture_output=True, text=True, timeout=10)
    if result.returncode != 0 and not result.stdout:
        raise RuntimeError(result.stderr.strip() or f'journalctl exited {result.returncode}')
    return result.stdout


def get_service_details(service_name, user=False):
    """What `systemctl status` prints about a unit (whatever its exit code: it's 3 for a stopped one)."""
    return _systemctl(['status', '--no-pager', service_name], user).stdout


def get_service_memory_usage(service_name, user=False):
    """Get memory usage (RSS) in bytes for a systemd service, including child processes.

    Args:
        service_name: The systemd service unit name

    Returns:
        int: Memory usage in bytes, or None if service is not running or can't be determined
    """
    try:
        result = _systemctl(['show', '-p', 'MainPID', service_name], user)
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


def control_service(service_name, action, on_start_callback=None, on_stop_callback=None, user=False):
    """Start, stop or restart a systemd service (the user's own need no sudo).

    A successful restart leaves the service running, so it fires
    on_start_callback just like a start.
    """
    if action not in ('start', 'stop', 'restart'):
        return False, f'Invalid action: {action}'
    try:
        result = _systemctl([action, service_name], user, sudo=True, timeout=30)
        success = result.returncode == 0

        if success:
            if action in ('start', 'restart') and on_start_callback:
                on_start_callback(service_name)
            elif action == 'stop' and on_stop_callback:
                on_stop_callback(service_name)

        return success, result.stderr if not success else ''
    except Exception as e:
        return False, str(e)
