"""Service alerts: a watched service went down or restarted, and nobody asked.

"Asked" means a stop or restart someone requested: the dashboard's buttons,
or `systemctl stop` / `restart` from anywhere (systemd records every stop job
in the journal). Anything else is unexpected, whatever the cause: the process
exited or was killed, systemd restarted it on its own, it didn't come back
after a reboot, or a restart someone asked for left it failed.

What is watched, and how (config services{}, see config/notifications.json.example):

  down       a watched unit stopped running and stayed down for `hold`, and the
             journal shows no stop request since it was last seen running
             -> `priority` (high); reminders every `repeat`; "running again"
             afterwards if `notify_recovered`
  restarted  systemd's restart counter (NRestarts) went up: the unit died and
             systemd started it again, usually faster than any poll would see
             -> `crash_priority`; more restarts within CRASH_QUIET_S are counted
             and summed up in one notification afterwards, so a crash loop
             can't flood the phone
  dashboard  the dashboard itself can't report its own outage while it's down,
             so it reports it when it's back: the previous run left no clean
             stop (notify/host_state.py), whether gunicorn replaced its worker or
             the whole service restarted -> `crash_priority`, same coalescing

The watcher reads the status the service broadcaster already collects
(app_state.service_status_cache: one `systemctl show` for every unit per
interval) and only reads the journal when it has to judge something. Its
state (notify_state.json, `services`) survives dashboard restarts, so a
service that went down or was restarted while the dashboard was away is still
reported; it's keyed to the boot, and after a reboot every unit that was
running before must come back within BOOT_SETTLE_S.
"""
import copy
import signal
import socket
import threading
import time

from . import host_state
from .alerts import clock
from .model import Notification, human_duration, lower_priority

TICK_S = 5
START_DELAY_S = 10
# After a restart notice, more unexpected restarts of the same service are
# counted and reported together once this has passed.
CRASH_QUIET_S = 1800
# After a reboot, units get this long (from boot) to come up before one that
# was running before the reboot counts as down.
BOOT_SETTLE_S = 180
# Journal reads start this much before the last time a unit was seen running.
JOURNAL_SLACK_S = 5
DASHBOARD = '_dashboard'

# systemd's Result= values (systemd.service(5)), for people. The exit-code,
# signal and core-dump results are spelled out from the exit itself instead.
RESULT_TEXT = {
    'timeout': 'timed out',
    'watchdog': 'stopped answering its watchdog',
    'oom-kill': 'was killed for running out of memory',
    'start-limit-hit': 'failed too many times in a row, so systemd stopped restarting it',
    'resources': "couldn't get the resources it needs to start",
    'protocol': 'broke the service protocol',
    'exec-condition': 'failed its start condition',
}


def _default_services():
    from config_loader import get_all_services
    return get_all_services()


def _default_status():
    from app_state import service_status_cache, service_status_lock
    with service_status_lock:
        return {k: dict(v) for k, v in service_status_cache.items() if isinstance(v, dict)}


def _default_unit_events(unit, since=None, this_boot=False, user=False):
    from utils.service_utils import get_unit_events
    return get_unit_events(unit, since, this_boot, user=user)


def _default_own_unit():
    from utils.server_control import SERVICE_UNIT
    return SERVICE_UNIT


def _signame(status):
    try:
        return signal.Signals(int(status)).name
    except (TypeError, ValueError):
        return f'signal {status}'


def describe(events):
    """How a unit's last run ended, from its journal events: ('exited with
    status 1', at) or (None, None)."""
    events = events or []
    ex = next((e for e in reversed(events) if e['kind'] == 'exited'), None)
    fl = next((e for e in reversed(events) if e['kind'] in ('failed', 'start_failed') and e.get('result')), None)
    if fl and fl['result'] in RESULT_TEXT:
        return RESULT_TEXT[fl['result']], fl['at']
    if ex:
        code, st = ex.get('exit_code'), ex.get('exit_status')
        if code == 'exited':
            return f'exited with status {st}', ex['at']
        if code == 'killed':
            return f'was killed by {_signame(st)}', ex['at']
        if code == 'dumped':
            return f'crashed with {_signame(st)}', ex['at']
    if fl:
        return f"failed ({fl['result']})", fl['at']
    return None, None


def stop_requested(events):
    """Did someone ask the unit to stop, after its last start? Walks the events
    in order: a stop job ("Stopping", or "Stopped" by a stop job) means asked;
    a start or a restart job afterwards means it was meant to be running again."""
    asked = False
    for e in events or []:
        if e['kind'] == 'stopping' or (e['kind'] == 'stopped' and e.get('job') == 'stop'):
            asked = True
        elif e['kind'] in ('starting', 'started') or (e['kind'] == 'stopped' and e.get('job') == 'restart'):
            asked = False
    return asked


def restart_gap(events):
    """Seconds between the last exit and the start that followed it, or None."""
    events = events or []
    for i in range(len(events) - 1, -1, -1):
        if events[i]['kind'] == 'started':
            prior = next((e for e in reversed(events[:i]) if e['kind'] in ('exited', 'failed')), None)
            return events[i]['at'] - prior['at'] if prior else None
    return None


class ServiceWatcher:
    def __init__(self, svc, *, services=None, status=None, unit_events=None, boot_id=None,
                 uptime=None, own_unit=None, clock_fn=time.time):
        self.svc = svc
        self._services = services or _default_services
        self._status = status or _default_status
        self._events = unit_events or _default_unit_events
        self._boot_id = boot_id or host_state.read_boot_id
        self._uptime = uptime or host_state.read_uptime
        self._own_unit = own_unit
        self.now = clock_fn
        self.host = socket.gethostname()
        self._lock = threading.RLock()
        self._data = None
        self._requests = {}     # service id -> (action, at): control requests made through this dashboard

    @property
    def own_unit(self):
        if self._own_unit is None:
            self._own_unit = _default_own_unit()
        return self._own_unit

    # -------------------------------------------------- inputs
    def note_request(self, sid, action, now=None):
        """The dashboard is about to start / stop / restart a service. No lock:
        a tick may be reading the journal, and a button press shouldn't wait."""
        self._requests[sid] = (action, self.now() if now is None else now)

    def _watched(self, cfg):
        want = set(cfg['watch'])
        return [s for s in self._services()
                if s.get('id') in want and s.get('service_name') and s['service_name'] != self.own_unit]

    @staticmethod
    def _name(s):
        name = s.get('display_name') or s['id']
        # ALL CAPS config names read as shouting in a notification
        return name.title() if name.isupper() and len(name) > 4 else name

    def _service_events(self, s, since=None, this_boot=False):
        """What systemd logged about a configured service: the system's, or the user's own."""
        return self._events(s['service_name'], since, this_boot, user=s.get('kind') == 'systemd-user')

    # -------------------------------------------------- state
    def _load(self):
        """The working state, reset to this boot. Returns True if it changed."""
        if self._data is None:
            self._data = self.svc.state.service_states() or {}
            self._data.setdefault('units', {})
        bid = self._boot_id()
        if self._data.get('boot_id') == bid:
            return False
        units = {}
        if self._data.get('boot_id'):
            # A reboot: what was running before has to come back
            for sid, st in (self._data.get('units') or {}).items():
                if sid == DASHBOARD:
                    units[sid] = {'last_event': st.get('last_event')}
                else:
                    units[sid] = {'rebooted': True, 'expect_up': bool(st.get('up')), 'last_event': st.get('last_event')}
        self._data = {'boot_id': bid, 'units': units}
        return True

    def _save(self):
        self.svc.state.set_service_states(self._data)

    # -------------------------------------------------- one pass
    def tick(self, now=None):
        """Observe every watched service once. Returns the notifications sent (tests)."""
        now = self.now() if now is None else now
        cfg = self.svc.config.get()['services']
        sent = []
        with self._lock:
            dirty = self._load()
            units = self._data['units']
            status = self._status()
            keep = {DASHBOARD}
            for s in self._watched(cfg):
                keep.add(s['id'])
                obs = status.get(s['id'])
                if isinstance(obs, dict) and 'running' in obs:
                    dirty |= self._observe(s, obs, cfg, now, sent)
            for sid in [k for k in units if k not in keep]:
                del units[sid]
                dirty = True
            dash = units.get(DASHBOARD)
            if dash and cfg['dashboard']:
                dirty |= self._flush_restarts(DASHBOARD, 'Dashboard', dash, cfg, now, sent)
            if dirty:
                self._save()
        return sent

    def _observe(self, s, obs, cfg, now, sent):
        sid = s['id']
        units = self._data['units']
        st = units.get(sid)
        running = obs.get('running') is True or obs.get('state') == 'reloading'
        restarts = obs.get('restarts') if isinstance(obs.get('restarts'), int) else None

        if st is None or (st.get('up') is None and not st.get('rebooted')):
            # First sight: whatever it's doing now is the baseline
            units[sid] = {'up': running, 'restarts': restarts, 'seen_up_at': now if running else None,
                          'down': None, 'last_event': (st or {}).get('last_event')}
            return True
        if st.pop('rebooted', False):
            expect = st.pop('expect_up', False)
            st.update(up=running, restarts=restarts, seen_up_at=now if running else None, down=None)
            if expect and not running:
                uptime = self._uptime()
                st['down'] = self._episode(obs, now - uptime if uptime is not None else now, None, after_boot=True)
            return True

        dirty = False
        if restarts is not None and st.get('restarts') is not None and restarts > st['restarts']:
            self._restarted(s, st, restarts - st['restarts'], cfg, now, sent)
            dirty = True
        if restarts is not None and restarts != st.get('restarts'):
            st['restarts'] = restarts
            dirty = True

        if running:
            st['seen_up_at'] = now
            if not st.get('up'):
                st['up'] = True
                dirty = True
            down = st.get('down')
            if down:
                st['down'] = None
                dirty = True
                if down.get('notified_at') and cfg['notify_recovered']:
                    self._recovered(s, st, down, cfg, now, sent)
        else:
            if st.get('up'):
                st['up'] = False
                st['down'] = self._episode(obs, now, st.get('seen_up_at'))
                dirty = True
            down = st.get('down')
            if down:
                if (down.get('state'), down.get('substate')) != (obs.get('state'), obs.get('substate')):
                    down.update(state=obs.get('state'), substate=obs.get('substate'))
                    dirty = True
                if down.get('expected') is None and self._settled(down) and now >= self._due(down, cfg):
                    self._judge(s, st, down, cfg, now, sent)
                    dirty = True
                elif down.get('notified_at') and cfg['repeat_s'] and \
                        now - (down.get('reminded_at') or down['notified_at']) >= cfg['repeat_s']:
                    self._remind(s, st, down, cfg, now, sent)
                    dirty = True
        dirty |= self._flush_restarts(sid, self._name(s), st, cfg, now, sent, service=s)
        return dirty

    @staticmethod
    def _episode(obs, since, seen_up_at, after_boot=False):
        return {'since': since, 'from': seen_up_at, 'state': obs.get('state'), 'substate': obs.get('substate'),
                'after_boot': after_boot, 'expected': None, 'notified_at': None, 'reminded_at': None,
                'reason': None, 'restarts': 0}

    @staticmethod
    def _settled(down):
        """Starting or stopping is still in progress (systemd ends either with
        its own timeout); only a unit that's down, or waiting to be restarted,
        is judged."""
        return down.get('state') not in ('activating', 'deactivating') or down.get('substate') == 'auto-restart'

    @staticmethod
    def _due(down, cfg):
        due = down['since'] + cfg['hold_s']
        if down.get('after_boot'):
            due = max(due, down['since'] + BOOT_SETTLE_S)
        return due

    # -------------------------------------------------- judging and telling
    def _send(self, n, sent):
        self.svc.notify(n)
        sent.append(n)

    def _judge(self, s, st, down, cfg, now, sent):
        """The unit has been down for `hold`: was that asked for?"""
        sid = s['id']
        since = (down.get('from') or down['since']) - JOURNAL_SLACK_S
        events = self._service_events(s, this_boot=True) if down.get('after_boot') else self._service_events(s, since)
        action, at = self._requests.get(sid, (None, 0))
        marked = action == 'stop' and at >= since
        if marked or (events is not None and stop_requested(events)):
            down['expected'] = True
            return
        down['expected'] = False
        reason, at = describe(events)
        down['reason'] = reason
        down['notified_at'] = now
        name = self._name(s)
        when = clock(at or down['since'], now)
        if down.get('after_boot'):
            what = f"It was running before {self.host} rebooted and hasn't come back" + (f': it {reason}.' if reason else '.')
        else:
            what = f'It {reason} at {when}.' if reason else \
                f"It {'failed' if down.get('state') == 'failed' else 'stopped'} at {when}."
            if down.get('substate') == 'auto-restart':
                what += ' systemd is trying to restart it.'
            what += " Nobody stopped it, here or with systemctl." if events is not None else \
                " It wasn't stopped from the dashboard."
        priority = cfg['priority']
        st['last_event'] = {'kind': 'down', 'at': now, 'text': f'Went down{": " + reason if reason else ""}'}
        self._send(Notification(
            title=f'{name} on {self.host} is down', message=what, priority=priority,
            severity='critical' if priority in ('high', 'urgent') else 'warning', source='service',
            key=f'service:{sid}', click_path='/', tags=['rotating_light']), sent)

    def _remind(self, s, st, down, cfg, now, sent):
        down['reminded_at'] = now
        reason = down.get('reason')
        priority = cfg['priority']
        self._send(Notification(
            title=f'Still down: {self._name(s)} on {self.host}',
            message=f"Down for {human_duration(now - down['since'])}" + (f' (it {reason}).' if reason else '.'),
            priority=priority, severity='critical' if priority in ('high', 'urgent') else 'warning',
            source='service', key=f'service:{s["id"]}', click_path='/'), sent)

    def _recovered(self, s, st, down, cfg, now, sent):
        n = down.get('restarts') or 0
        msg = f"Back at {clock(now, now)} after {human_duration(now - down['since'])} down"
        msg += f'; systemd restarted it {n} time{"" if n == 1 else "s"} meanwhile.' if n else '.'
        st['last_event'] = {'kind': 'recovered', 'at': now, 'text': f"Running again after {human_duration(now - down['since'])}"}
        self._send(Notification(
            title=f'{self._name(s)} on {self.host} is running again', message=msg,
            priority=lower_priority(cfg['priority'], 'default'), severity='ok', source='service',
            key=f'service:{s["id"]}', click_path='/'), sent)

    def _restarted(self, s, st, n, cfg, now, sent):
        """systemd restarted the unit n times on its own since the last look."""
        down = st.get('down')
        if down and down.get('notified_at'):
            down['restarts'] = (down.get('restarts') or 0) + n     # part of an outage already reported
            return
        since = (st.get('seen_up_at') or now - 3600) - JOURNAL_SLACK_S
        events = self._service_events(s, since)
        reason, at = describe(events)
        gap = restart_gap(events)
        self._notify_restart(s['id'], self._name(s), st, n, reason, at, gap, cfg, now, sent)

    def _notify_restart(self, sid, name, st, n, reason, at, gap, cfg, now, sent, message=None):
        crash = st.get('crash')
        if crash and now - crash['notified_at'] < CRASH_QUIET_S:
            crash['count'] += n
            crash['reason'] = reason or crash.get('reason')
            return
        if message is None:
            if n > 1:
                message = f'systemd restarted it {n} times.' + (f' Last time it {reason} at {clock(at, now)}.' if reason else '')
            elif reason:
                message = f'It {reason} at {clock(at, now)}; systemd started it again' + \
                    (f' {human_duration(gap)} later.' if gap is not None and gap >= 0 else '.')
            else:
                message = 'It stopped without being asked to, and systemd started it again.'
        st['crash'] = {'notified_at': now, 'count': 0, 'reason': None}
        st['last_event'] = {'kind': 'restarted', 'at': now, 'text': 'Restarted unexpectedly' + (f': {reason}' if reason else '')}
        self._send(Notification(
            title=f'{name} on {self.host} restarted unexpectedly', message=message,
            priority=cfg['crash_priority'], severity='warning', source='service',
            key=f'service:{sid}', click_path='/', tags=['arrows_counterclockwise']), sent)

    def _flush_restarts(self, sid, name, st, cfg, now, sent, service=None):
        """Once the quiet period after a restart notice is over, report the
        restarts it held back (or just forget it)."""
        crash = st.get('crash')
        if not crash or now - crash['notified_at'] < CRASH_QUIET_S:
            return False
        count = crash.get('count') or 0
        if not count:
            st['crash'] = None
            return True
        reason = crash.get('reason')
        if service:
            # Restarts in the quiet period weren't looked up; one read for the summary
            reason = describe(self._service_events(service, crash['notified_at'] - JOURNAL_SLACK_S))[0] or reason
        msg = f'It restarted {count} more time{"" if count == 1 else "s"} since {clock(crash["notified_at"], now)}.' + \
            (f' Last time it {reason}.' if reason else '')
        st['crash'] = None
        self._notify_restart(sid, name, st, count, reason, None, None, cfg, now, sent, message=msg)
        return True

    # -------------------------------------------------- the dashboard itself
    def dashboard_restarted(self, info, now=None):
        """The dashboard's previous run ended without a clean stop (see
        host_state.classify_restart). Reported now that it's back, unless the
        journal shows the stop was asked for after all."""
        now = self.now() if now is None else now
        cfg = self.svc.config.get()['services']
        sent = []
        with self._lock:
            self._load()
            st = self._data['units'].setdefault(DASHBOARD, {})
            if not cfg['dashboard']:
                return sent
            last_seen = info.get('last_seen')
            reason = None
            if info['how'] == 'process':
                events = self._events(self.own_unit, (last_seen or now - 3600) - JOURNAL_SLACK_S)
                # Any stop job ended that run on request, even if it then didn't stop
                # cleanly. (stop_requested() asks something else: whether a unit that's
                # down now should be; a restart job there means it should be running.)
                # systemd's own restarts never log one: the process was already gone.
                if events is not None and any(e['kind'] == 'stopping' for e in events):
                    return sent
                reason, _ = describe(events)
            seen = f'Last heard from at {clock(last_seen, now)}, back at {clock(now, now)}.' if last_seen else ''
            if info['how'] == 'worker':
                msg = f'Its worker process stopped without a clean shutdown and gunicorn started a new one. {seen}'
            else:
                msg = 'It stopped without a clean shutdown' + (f' (it {reason})' if reason else '') + \
                      f' and was started again. {seen}'
            self._notify_restart(DASHBOARD, 'Dashboard', st, 1, reason, None, None, cfg, now, sent, message=msg.strip())
            self._save()
        return sent

    # -------------------------------------------------- views
    def view(self) -> dict:
        cfg = self.svc.config.get()['services']
        status = self._status()
        with self._lock:
            if self._data is None:
                self._load()
            units = copy.deepcopy(self._data.get('units') or {})
        want = set(cfg['watch'])
        out = [{'id': DASHBOARD, 'name': 'This dashboard', 'unit': self.own_unit, 'self': True,
                'watched': cfg['dashboard'], 'running': True,
                'last_event': (units.get(DASHBOARD) or {}).get('last_event')}]
        for s in self._services():
            if not s.get('service_name') or s['service_name'] == self.own_unit:
                continue
            obs = status.get(s['id']) or {}
            st = units.get(s['id']) or {}
            down = st.get('down') or {}
            episode = None
            if down:
                episode = 'expected' if down.get('expected') else 'down' if down.get('notified_at') else 'pending'
            out.append({'id': s['id'], 'name': self._name(s), 'unit': s['service_name'], 'self': False,
                        'watched': s['id'] in want, 'running': obs.get('running'), 'state': obs.get('state'),
                        'substate': obs.get('substate'), 'since': obs.get('since'), 'restarts': obs.get('restarts'),
                        'episode': episode, 'down_since': down.get('since'), 'reason': down.get('reason'),
                        'last_event': st.get('last_event')})
        return {'settings': {k: v for k, v in cfg.items() if not k.endswith('_s')}, 'services': out}

    # -------------------------------------------------- run
    def run_forever(self, sleep=time.sleep):
        sleep(START_DELAY_S)
        while True:
            try:
                self.tick()
            except Exception as e:
                print(f'Service watcher: {e}')
            sleep(TICK_S)
