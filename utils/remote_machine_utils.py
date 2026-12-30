"""Remote machine status checking and power control utilities."""
import os
import re
import socket
import time

from utils.subprocess_helper import run as _run


def resolve_hosts(machine_config):
    """Every address a machine may answer at, in preference order: `host`,
    then `alt_hosts` (deduped, blanks dropped). [] if none is configured.

    A machine can have more than one address when it can be on the network
    through different interfaces, e.g. a Pi with a USB WiFi dongle that is
    sometimes plugged in (one address) and its onboard WiFi (another). It is
    online when any of them answers.
    """
    hosts = []
    alts = machine_config.get('alt_hosts') or []
    if isinstance(alts, str):
        alts = [alts]
    for h in [machine_config.get('host'), *alts]:
        if isinstance(h, str) and h.strip() and h.strip() not in hosts:
            hosts.append(h.strip())
    return hosts


# machine id -> the address it last answered at. Tried first on the next look,
# so a machine on its alternate address costs one connect per poll, not a
# timeout on the preferred address every 3 seconds.
_last_answered = {}


def last_answered(machine_id):
    """The address a machine last answered at (it may be off by now), or None."""
    return _last_answered.get(machine_id)


def find_machine_host(machine_config, exclude=(), **probe_kw):
    """The address a machine answers at right now (its SSH port accepts a TCP
    connection), or None if none does.

    Tries the address it last answered at first, then the rest in config order.
    `exclude` skips addresses (e.g. one whose SSH just failed). `probe_kw` goes
    to check_machine_online() (timeout, retries, retry_delay).
    """
    hosts = [h for h in resolve_hosts(machine_config) if h not in exclude]
    mid = machine_config.get('id')
    last = _last_answered.get(mid)
    if last in hosts:
        hosts.remove(last)
        hosts.insert(0, last)
    port = machine_config.get('ssh_port', 22)
    for host in hosts:
        if check_machine_online(host, port, **probe_kw):
            _last_answered[mid] = host
            return host
    return None


def check_machine_online(host, port=22, timeout=0.8, retries=2, retry_delay=0.2):
    """Check if a remote machine is online via TCP connect to its SSH port.

    Retries on failure to avoid flaky offline blips.
    Default worst-case time: ~2.8s (3 * 0.8s timeout + 2 * 0.2s delay).
    Callers doing frequent polling should pass lower retries (e.g. retries=1).
    """
    for attempt in range(1 + retries):
        try:
            # Context manager so the socket is closed even when connect_ex()
            # raises (e.g. an unresolvable hostname) - the old explicit close()
            # was skipped then, leaking a socket per poll every 3s.
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.settimeout(timeout)
                if sock.connect_ex((host, port)) == 0:
                    return True
        except Exception:
            pass
        if attempt < retries:
            time.sleep(retry_delay)
    return False


# ssh's own messages for a session that never started (rc 255 either way).
_SSH_NEVER_CONNECTED = re.compile(
    r'ssh: connect to host|Could not resolve hostname|Permission denied'
    r'|Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED'
    r'|banner exchange|kex_exchange_identification',
    re.IGNORECASE,
)


def ssh_shutdown(host, user, shutdown_command, port=22, ssh_key=None,
                 timeout=10, shell_type='linux'):
    """Send a shutdown command to a remote machine via SSH.

    Args:
        shell_type: 'linux' (default), 'wsl', or 'cmd'. WSL requires piping
            the command via stdin because wsl.exe doesn't accept the -c flag
            that SSH uses to pass commands.

    Returns (success: bool, error_message: str).
    """
    if shell_type == 'wsl' and timeout < 30:
        timeout = 30

    cmd = [
        'ssh',
        '-o', 'StrictHostKeyChecking=accept-new',
        '-o', 'ConnectTimeout=5',
        '-o', 'BatchMode=yes',
        '-p', str(port),
    ]
    if ssh_key:
        cmd.extend(['-i', ssh_key])

    run_kwargs = dict(capture_output=True, text=True, timeout=timeout)

    if shell_type == 'wsl':
        # wsl.exe doesn't accept -c, so pipe the command via stdin instead
        cmd.extend(['-T', f'{user}@{host}'])
        run_kwargs['input'] = shutdown_command + '\nexit\n'
    else:
        cmd.extend([f'{user}@{host}', shutdown_command])

    try:
        result = _run(cmd, **run_kwargs)
        stderr = result.stderr.strip()
        if result.returncode == 0:
            return True, ''
        # rc 255 is also what ssh returns when the connection drops as the
        # machine shuts down, which is success. But it's ssh's code for every
        # error of its own too, so a connection that never got as far as
        # running the command (unreachable, refused, wrong host key, auth) is a
        # failure: it used to read as success, hiding an unreachable address.
        if result.returncode == 255 and not _SSH_NEVER_CONNECTED.search(stderr):
            return True, ''
        return False, stderr or f'ssh exited with status {result.returncode}'
    except Exception as e:
        return False, str(e)


def control_kasa_plug(action, plug_name=None, plug_ip=None):
    """Control a Kasa smart plug via the existing kasa.sh script.

    Args:
        action: 'on', 'off', or 'read'
        plug_name: Device name for discovery-based lookup
        plug_ip: Direct IP address of the plug (preferred — faster)

    Returns (success: bool, output: str).
    """
    script_path = os.path.join(
        os.path.dirname(os.path.dirname(__file__)),
        'automation_scripts', 'kasa.sh',
    )

    action_flags = {'on': '--on', 'off': '--off', 'read': '--read_state', 'wattage': '--wattage'}
    if action not in action_flags:
        return False, f'Invalid action: {action}'

    cmd = ['/bin/bash', script_path]

    if plug_ip:
        cmd.extend(['-i', plug_ip])
    elif plug_name:
        cmd.extend(['-n', plug_name])
    else:
        return False, 'No plug_name or plug_ip specified'

    cmd.append(action_flags[action])

    try:
        result = _run(cmd, capture_output=True, text=True, timeout=30)
        return result.returncode == 0, result.stdout + result.stderr
    except Exception as e:
        return False, str(e)


def read_plug_wattage(plug_name=None, plug_ip=None):
    """Read current power consumption from a Kasa smart plug.

    Returns wattage as a float, or None on failure.
    """
    success, output = control_kasa_plug('wattage', plug_name=plug_name, plug_ip=plug_ip)
    if not success:
        return None
    # The reading is the last line: with plug_name, kasa.sh first prints its
    # "Discovering device..." / "Found device at IP" progress lines, which made
    # float() of the whole output fail, so name-configured plugs never reported.
    lines = [line.strip() for line in output.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        return float(lines[-1])
    except (ValueError, TypeError):
        return None


def wait_for_offline(hosts, port=22, timeout=60, poll_interval=2):
    """Poll until the remote machine goes offline: none of its addresses
    (a list, or a single host string) answers.

    Returns True if the machine went offline within the timeout.
    """
    if isinstance(hosts, str):
        hosts = [hosts]
    start = time.time()
    while time.time() - start < timeout:
        if not any(check_machine_online(h, port) for h in hosts):
            return True
        time.sleep(poll_interval)
    return False


# Below this many watts at its plug a machine counts as fully off, unless its
# config says otherwise (`off_watts`). Right for a PC, which idles at tens of
# watts; far too high for a Raspberry Pi 5, which can idle at 3 W: it would
# pass while still shutting down, and lose its power mid-write.
DEFAULT_OFF_WATTS = 5.0


def off_watts(config):
    """The machine's `off_watts`: how little it draws once it's fully off."""
    value = config.get('off_watts')
    if value is None:
        return DEFAULT_OFF_WATTS
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 < value < 1000:
        # Never fall back to the default here: it may be higher than what was
        # meant, and too high cuts the power of a running machine.
        raise ValueError(f'off_watts must be a number of watts above 0, not {value!r}')
    return float(value)


def wait_for_power_idle(plug_name=None, plug_ip=None, threshold=DEFAULT_OFF_WATTS,
                        timeout=120, poll_interval=5, progress_fn=None):
    """Poll plug wattage until it drops below threshold (PC fully off).

    Args:
        threshold: Watts below which the PC is considered fully powered down.
        timeout: Maximum seconds to wait.
        poll_interval: Seconds between wattage reads.
        progress_fn: Optional callback(message) for status updates.

    Returns True if power dropped below threshold within the timeout.
    """
    start = time.time()
    while time.time() - start < timeout:
        watts = read_plug_wattage(plug_name=plug_name, plug_ip=plug_ip)
        elapsed = int(time.time() - start)
        if watts is not None:
            if progress_fn:
                progress_fn(f'POWER: {watts:.1f}W ({elapsed}s)')
            if watts < threshold:
                return True
        else:
            if progress_fn:
                progress_fn(f'POWER: READ FAILED ({elapsed}s)')
        time.sleep(poll_interval)
    return False
