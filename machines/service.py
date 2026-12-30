"""The web server's one set of watchers, and doing things to a service."""
import re
import threading

import app_state
from config_loader import get_all_remote_machines
from utils.remote_machine_utils import find_machine_host
from utils.remote_shell import Session
from utils.subprocess_helper import run as _run

from . import scripts
from .config import is_watched, is_windows, services_of, shell_of
from .watcher import Watcher

ACTIONS = ('start', 'stop', 'restart')
_ANSI = re.compile(r'\x1b\[[0-9;?]*[A-Za-z]')


class NotFound(LookupError):
    pass


class Machines:
    def __init__(self, machines=get_all_remote_machines, find_host=find_machine_host, run=_run, session=Session):
        self._find_host, self._run = find_host, run
        self.watchers = {m['id']: Watcher(m, session=session) for m in machines() if is_watched(m)}
        for m in machines():
            services_of(m, warn=print)

    def public(self):
        return {mid: w.public() for mid, w in self.watchers.items()}

    def tick(self, host_of):
        """Every machine looked after once: {id: public state} of those that changed."""
        return {mid: w.public() for mid, w in self.watchers.items() if w.tick(host_of(w.machine))}

    def just_heard_from(self, machine_id):
        return machine_id in self.watchers and self.watchers[machine_id].just_heard_from()

    def poke(self, machine_id):
        if machine_id in self.watchers:
            self.watchers[machine_id].poke()

    # -------------------------------------------------------- one-off jobs

    def _service(self, machine_id, service_id):
        w = self.watchers.get(machine_id)
        svc = next((s for s in w.services if s['id'] == service_id), None) if w else None
        if not svc:
            raise NotFound('No such service')
        return w, svc

    def _ask(self, w, linux, windows, timeout):
        """Run a script on the machine: (exit status, its output)."""
        host = self._find_host(w.machine)
        if not host:
            raise RuntimeError('The machine is off')
        r = self._run(w.command(host), input=w.script(windows() if is_windows(w.machine) else linux()),
                      capture_output=True, text=True, errors='replace', timeout=timeout)
        return r.returncode, r.stdout, r.stderr

    def control(self, machine_id, service_id, action):
        """None if it worked, else why not."""
        w, svc = self._service(machine_id, service_id)
        if svc.get('control') is False:
            return 'This one is only shown here (control is off in its config)'
        try:
            code, out, err = self._ask(w, lambda: scripts.linux_control(svc, action), lambda: scripts.windows_control(svc, action), 75)
        except Exception as e:
            return str(e)
        finally:
            w.poke()
        if is_windows(w.machine):
            said = next((x for x in reversed(out.splitlines()) if x.startswith(('@ok', '@err'))), '')
            return None if said.startswith('@ok') else said[5:].strip() or _last(err) or 'No answer from Windows'
        if code == 0:
            return None
        if 'password is required' in err or 'terminal is required' in err:
            return (f"{w.machine['ssh_user']} may not run systemctl there without a password. Allow it in sudoers: "
                    f"{w.machine['ssh_user']} ALL=(root) NOPASSWD: /usr/bin/systemctl {action} {svc['name']}")
        return _last(err) or f'systemctl ended with status {code}'

    def _text(self, w, linux, windows):
        _, out, err = self._ask(w, linux, windows, 30)
        if is_windows(w.machine):
            out = '\n'.join(x[5:] for x in out.splitlines() if x.startswith('@out '))
        return _ANSI.sub('', out) or err

    def details(self, machine_id, service_id):
        w, svc = self._service(machine_id, service_id)
        return self._text(w, lambda: scripts.linux_details(svc), lambda: scripts.windows_details(svc))

    def logs(self, machine_id, service_id, lines):
        w, svc = self._service(machine_id, service_id)
        if not has_logs(w.machine, svc):
            raise NotFound('Its log isn’t shown here')
        lines = max(10, min(2000, lines))
        return self._text(w, lambda: scripts.linux_logs(svc, lines), lambda: scripts.windows_logs(svc, lines))


def _last(text):
    lines = [x.strip() for x in (text or '').splitlines() if x.strip() and not x.startswith('wsl:')]
    return lines[-1][:300] if lines else ''


def has_logs(machine, svc):
    return svc.get('logs') is not False and (not is_windows(machine) or bool(svc.get('log_file')))


def describe(machine):
    """What a page needs to draw a watched machine, or None for a plain one."""
    if not is_watched(machine):
        return None
    return {'windows': is_windows(machine), 'shell': shell_of(machine), 'services': [{
        'id': s['id'], 'display_name': s.get('display_name') or s['name'], 'service_name': s['name'], 'kind': s['kind'],
        'link_url': s.get('link_url'), 'on_demand': bool(s.get('on_demand')), 'control': s.get('control') is not False,
        'logs': has_logs(machine, s),
    } for s in services_of(machine)]}


_machines = None
_lock = threading.Lock()


def machines():
    global _machines
    with _lock:
        if _machines is None:
            _machines = Machines()
        return _machines


def emit(changed):
    socketio = app_state.get_socketio()
    if changed and socketio:
        socketio.emit('machine_status', changed, namespace='/')
