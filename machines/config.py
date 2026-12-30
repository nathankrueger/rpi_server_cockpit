"""What a remote machine's config says about watching it (keys `monitor` and
`services` of config/remote_machine_config.local.json)."""
import re

KINDS = {'linux': ('systemd', 'systemd-user'), 'wsl': ('windows-service', 'windows-task'), 'cmd': ('windows-service', 'windows-task')}
_ID = re.compile(r'^[A-Za-z0-9_-]{1,64}$')
_NAME = re.compile(r'^(?!-)[^\x00-\x1f"\']{1,200}$')     # never an option to systemctl


def shell_of(machine):
    return machine.get('shell_type') or 'linux'


def is_windows(machine):
    return shell_of(machine) in ('wsl', 'cmd')


def services_of(machine, warn=lambda message: None):
    """The machine's services, checked; one that can't work is left out."""
    kinds = KINDS.get(shell_of(machine), ())
    out, seen = [], set()
    for s in machine.get('services') or []:
        s = dict(s) if isinstance(s, dict) else {}
        s['kind'] = s.get('kind') or (kinds[0] if kinds else None)
        problem = None
        if not _ID.match(str(s.get('id') or '')) or s['id'] in seen:
            problem = 'needs an id of its own (letters, digits, - and _)'
        elif s['kind'] not in kinds:
            problem = f"kind must be one of {', '.join(kinds)}"
        elif not _NAME.match(str(s.get('name') or '')):
            problem = 'needs the name of its unit, task or service'
        elif s.get('port') is not None and (type(s['port']) is not int or not 0 < s['port'] < 65536):
            problem = 'port must be a port number'
        if problem:
            warn(f"Remote machine {machine.get('id')}: service {s.get('id') or '?'}: {problem}")
            continue
        seen.add(s['id'])
        if s.get('enabled', True):
            out.append(s)
    return out


def is_watched(machine):
    """Opt-in: watching holds an SSH connection open (and in WSL's case keeps
    WSL up), which nobody who only wants a power switch asked for."""
    on = machine.get('monitor')
    return bool(machine.get('ssh_user')) and bool(services_of(machine) if on is None else on)
