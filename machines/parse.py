"""What the loops print, read. Pure: text in, one sample out.

A sample is {'stats': {...}, 'services': {id: {...}}}. Ages stay ages here (the
machine's clock may be off); the watcher turns them into times of our own.
"""
import json

# Task Scheduler results that aren't a failure: ended well, running, never run,
# stopped by someone.
_TASK_FINE = {0, 0x41301, 0x41303, 0x41306, 0x800710E0}
_MB = 1024 * 1024


def _num(text, scale=1):
    try:
        return float(text) * scale
    except (TypeError, ValueError):
        return None         # nvidia-smi: "[N/A]"


def _int(text):
    n = _num(text)
    return None if n is None else int(n)


def nvidia(line):
    f = [x.strip() for x in line.split(',')]
    if len(f) != 6 or _num(f[3]) is None:
        return None
    return {'name': f[0].replace('NVIDIA ', ''), 'util': _num(f[1]), 'mem_used': _int(_num(f[2], _MB)),
            'mem_total': _int(_num(f[3], _MB)), 'temp_c': _num(f[4]), 'watts': _num(f[5])}


class _Traffic:
    """An adapter's running byte counts → its rates."""

    def __init__(self):
        self._last = None

    def rates(self, name, rx, tx, at):
        if not name or None in (rx, tx, at):
            self._last = None
            return None
        last, self._last = self._last, (name, rx, tx, at)
        down = up = None
        # not across a change of adapter, nor a counter that began again
        if last and last[0] == name and at - last[3] > 0.2 and rx >= last[1] and tx >= last[2]:
            down, up = ((b - a) * 8 / 1e6 / (at - last[3]) for a, b in zip(last[1:3], (rx, tx)))
        return {'adapter': name, 'down_mbps': down, 'up_mbps': up}


class Linux:
    """Lines of scripts.linux_loop → samples."""

    def __init__(self, services):
        self._ids = {(s['kind'], _unit(s['name'])): s['id'] for s in services}
        self._facts = {}
        self._ticks = None
        self._traffic = _Traffic()
        self._reset()

    def _reset(self):
        self._s, self._gpus, self._units = {}, [], {'systemd': [{}], 'systemd-user': [{}]}

    def feed(self, line):
        """A sample when this line completes one, else None."""
        if not line.startswith('@'):
            return None
        key, _, value = line[1:].partition(' ')
        if key in ('cores', 'os'):
            self._facts[key] = value
        elif key in self._units:
            k, eq, v = value.partition('=')
            if eq:
                self._units[key][-1][k] = v
            elif self._units[key][-1]:
                self._units[key].append({})
        elif key == 'mem':
            k, _, v = value.partition(' ')
            self._s[k] = _int(_num(v, 1024))
        elif key == 'nvidia':
            self._gpus.append(nvidia(value))
        elif key == 'amd':
            f = [_num(x) for x in value.split()]
            if len(f) == 3:
                self._gpus.append({'name': 'AMD GPU', 'util': f[0], 'mem_used': int(f[1]), 'mem_total': int(f[2]),
                                   'temp_c': None, 'watts': None})
        elif key == 'end':
            sample = self._sample()
            self._reset()
            return sample
        else:
            self._s[key] = value
        return None

    def _cpu(self):
        """Busy share since the last sample, from /proc/stat's running totals."""
        t = [int(x) for x in self._s.get('stat', '').split()[1:9]]
        if len(t) < 8:
            return None
        now, last = (sum(t), t[3] + t[4]), self._ticks
        self._ticks = now
        if not last or now[0] <= last[0]:
            return None
        return max(0.0, min(100.0, 100 * (1 - (now[1] - last[1]) / (now[0] - last[0]))))

    def _net(self, up):
        name, rx, tx = (self._s.get('net', '').split() + [None] * 3)[:3]
        return name, _num(rx), _num(tx), up

    def _sample(self):
        s = self._s
        total, free = s.get('MemTotal:'), s.get('MemAvailable:')
        up = _num((s.get('up') or '').split(' ')[0])
        load = [_num(x) for x in s.get('load', '').split()[:3]]
        stats = {
            'os': self._facts.get('os') or None, 'cores': _int(self._facts.get('cores')),
            'cpu': self._cpu(), 'load': load if len(load) == 3 else None,
            'mem_total': total, 'mem_used': total - free if total and free is not None else None,
            'up': up, 'temp_c': _num(s.get('temp'), 0.001), 'gpus': [g for g in self._gpus if g],
            'net': self._traffic.rates(*self._net(up)),
        }
        services = {}
        for kind, units in self._units.items():
            for u in units:
                sid = self._ids.get((kind, u.get('Id')))
                if sid:
                    services[sid] = _systemd(u, up)
        return {'stats': stats, 'services': services}


def _unit(name):
    """systemd's full name for a unit, as `show` reports it."""
    return name if name.rpartition('.')[2] in ('service', 'timer', 'socket', 'target', 'mount', 'path') and '.' in name else name + '.service'


def _systemd(u, up):
    running = u.get('ActiveState') == 'active'
    started = (_num(u.get('ActiveEnterTimestampMonotonic')) or 0) / 1e6
    return {
        'running': running, 'state': u.get('ActiveState'), 'substate': u.get('SubState'),
        'missing': u.get('LoadState') == 'not-found',
        'starting': u.get('ActiveState') == 'activating' and u.get('SubState') != 'auto-restart',
        'restarts': _int(u.get('NRestarts')) or 0, 'result': u.get('Result') or None,
        'memory_bytes': (_int(u.get('Rss')) or None) if running else None,
        'age': up - started if running and up and started else None,
    }


class Windows:
    """Lines of scripts.windows_loop → samples."""

    def __init__(self, services):
        self._services = {s['id']: s for s in services}
        self._facts = {}
        self._traffic = _Traffic()

    def feed(self, line):
        key, _, value = line.partition(' ')
        if key not in ('@win', '@sample'):
            return None
        try:
            d = json.loads(value)
        except ValueError:
            return None
        net = self._traffic.rates(*(d.get('net') or [None] * 4))
        if key == '@win':
            self._facts = d
            return None
        cores = self._facts.get('cores')
        total, free = (d.get('mem') or [None, None])[:2]
        busy, temp = _num(d.get('busy')), _num(d.get('temp'))
        stats = {
            'os': (self._facts.get('os') or '').replace('Microsoft ', '') or None, 'cores': cores,
            # what Task Manager shows; turbo takes it past 100
            'cpu': min(100.0, _num(d.get('cpu')) or 0.0), 'load': None,
            'mem_total': total, 'mem_used': total - free if total and free is not None else None,
            'up': _num(d.get('up')), 'temp_c': temp if temp and 0 < temp < 130 else None,    # 0xFFFFFFFF: no such sensor
            'gpus': [g for g in map(nvidia, d.get('gpu') or []) if g], 'net': net,
            # what Linux's load counts, near enough: cores at work, plus threads waiting for one
            'waiting': (busy or 0) / 100 * (cores or 1) + (_num(d.get('queue')) or 0),
        }
        svc = d.get('svc') or {}
        return {'stats': stats, 'services': {sid: _windows(self._services[sid], svc[sid]) for sid in svc if sid in self._services}}


def _windows(config, r):
    state, port, listening = r.get('state'), config.get('port'), bool(r.get('listening'))
    out = {'running': False, 'state': 'inactive', 'substate': None, 'missing': state is None and not listening,
           'starting': False, 'restarts': 0, 'result': None, 'memory_bytes': _int(r.get('mem')), 'age': _num(r.get('age'))}
    if config['kind'] == 'windows-task':
        up = state == 4 or listening        # listening alone: somebody started it by hand
        result = _int(r.get('result'))
        if not up and result is not None and (result & 0xFFFFFFFF) not in _TASK_FINE:
            out.update(state='failed', result=f'exit code {result}')
        out['silent'] = bool(up and port and not listening)
    else:
        up = state == 'Running'
        out['starting'] = state == 'StartPending'
        out['silent'] = bool(up and port and not listening)
    if up:
        out.update(running=True, state='active')
    else:
        out.update(memory_bytes=None, age=None)
    return out
