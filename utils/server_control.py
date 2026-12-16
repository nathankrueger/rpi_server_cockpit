"""Dashboard self-management: version info, update (git pull), restart, host reboot.

The restart/reboot run *after* the HTTP response is sent: a detached child
waits a moment, then calls systemd. The unit runs with KillMode=process, so
stopping the service kills only the main gunicorn process and the child that
issued `systemctl restart` survives to see it through (the same mechanism the
old restart_webserver.sh automation relied on).
"""
import os
import subprocess
import time

import psutil

from utils.subprocess_helper import run as _run

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SERVICE_UNIT = os.environ.get('COCKPIT_SERVICE_UNIT', 'pi-dashboard.service')
VENV_PIP = os.path.join(REPO_DIR, '.venv', 'bin', 'pip')
# Delay between answering the request and acting, so the response (and the
# browser's switch to its "restarting" screen) always lands first.
ACTION_DELAY_S = 1.5


class ServerControlError(RuntimeError):
    pass


def _git(*args, timeout=20):
    result = _run(['git', '-C', REPO_DIR, *args], capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        raise ServerControlError((result.stderr or result.stdout).strip() or f'git {args[0]} failed')
    return result.stdout.strip()


def _commits(rev_range, limit=30):
    out = _git('log', f'--max-count={limit}', '--format=%h%x09%ct%x09%an%x09%s', rev_range)
    commits = []
    for line in out.splitlines():
        parts = line.split('\t', 3)
        if len(parts) == 4:
            commits.append({'hash': parts[0], 'time': int(parts[1]), 'author': parts[2], 'subject': parts[3]})
    return commits


def _upstream_counts():
    """(behind, ahead) vs the tracked upstream, or (None, None) without one."""
    try:
        out = _git('rev-list', '--left-right', '--count', '@{u}...HEAD')
    except ServerControlError:
        return None, None
    behind, ahead = (int(x) for x in out.split())
    return behind, ahead


def get_info():
    """Cheap, local-only status (no network): version, uptimes, local state."""
    info = {
        'service_unit': SERVICE_UNIT,
        'webserver_started': psutil.Process(os.getpid()).create_time(),
        'host_booted': psutil.boot_time(),
        'now': time.time(),
    }
    try:
        head = _commits('HEAD', limit=1)[0]
        branch = _git('rev-parse', '--abbrev-ref', 'HEAD')
        dirty = bool(_git('status', '--porcelain', '--untracked-files=no'))
        behind, ahead = _upstream_counts()
        info['git'] = {'branch': branch, 'commit': head, 'dirty': dirty,
                       'behind': behind, 'ahead': ahead}
    except (ServerControlError, IndexError, OSError) as e:
        info['git'] = {'error': str(e)}
    return info


def check_for_updates():
    """`git fetch`, then what a pull would bring in (and what's local-only)."""
    _git('fetch', '--quiet', timeout=60)
    behind, ahead = _upstream_counts()
    if behind is None:
        raise ServerControlError('this branch has no upstream to update from')
    return {
        'behind': behind,
        'ahead': ahead,
        'incoming': _commits('HEAD..@{u}') if behind else [],
        'dirty': bool(_git('status', '--porcelain', '--untracked-files=no')),
    }


def pull_update():
    """Fast-forward to the upstream. Returns what changed; raises if it can't.

    Never merges or rebases: a diverged or dirty checkout is reported back
    instead of being "fixed" on the Pi. Reinstalls Python dependencies when
    requirements.txt changed, and flags a changed systemd unit (that needs
    scripts/service_mod.sh --install, which this can't do unprivileged).
    """
    before = _git('rev-parse', 'HEAD')
    output = _git('pull', '--ff-only', timeout=120)
    after = _git('rev-parse', 'HEAD')
    result = {'output': output, 'updated': before != after, 'from': before[:7], 'to': after[:7],
              'commits': [], 'requirements_installed': False, 'unit_changed': False}
    if before == after:
        return result
    result['commits'] = _commits(f'{before}..{after}')
    changed = _git('diff', '--name-only', before, after).splitlines()
    result['changed_files'] = len(changed)
    if 'requirements.txt' in changed and os.path.exists(VENV_PIP):
        pip = _run([VENV_PIP, 'install', '-q', '-r', os.path.join(REPO_DIR, 'requirements.txt')],
                   capture_output=True, text=True, timeout=600)
        if pip.returncode != 0:
            raise ServerControlError('updated the code, but installing requirements failed: '
                                     + (pip.stderr or pip.stdout).strip()[-800:])
        result['requirements_installed'] = True
    result['unit_changed'] = any(f.startswith('services/') for f in changed)
    return result


def _spawn_later(command):
    """Run `command` (argv) ACTION_DELAY_S from now, detached from this request."""
    subprocess.Popen(
        ['/bin/sh', '-c', f'sleep {ACTION_DELAY_S}; exec "$@"', 'cockpit-action', *command],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        start_new_session=True, close_fds=True,
    )


def schedule_restart():
    # Recorded so a restart that doesn't stop cleanly still isn't reported as
    # an unexpected one (notify/host_state.py). Never blocks the restart.
    try:
        from notify import host_state
        host_state.mark_restart_requested()
    except Exception as e:
        print(f'Could not record the restart request: {e}')
    _spawn_later(['sudo', '-n', 'systemctl', 'restart', SERVICE_UNIT])


def schedule_reboot():
    # Note that this reboot was asked for, so the next boot doesn't report it
    # as unexpected (notify/host_state.py). Never blocks the reboot.
    try:
        from notify import host_state
        host_state.mark_reboot_requested()
    except Exception as e:
        print(f'Could not record the reboot request: {e}')
    # /sbin/reboot exactly: it's the path the documented sudoers rule allows
    _spawn_later(['sudo', '-n', '/sbin/reboot'])
