"""System alerts: the host rebooted without the dashboard's Restart host button,
or the dashboard itself restarted without being asked.

At startup the monitor asks host_state.begin_boot() what happened since the
dashboard last ran. For a reboot it waits for the clock to be synced (the Pi
has no battery-backed clock: until NTP answers, "back up at" would be wrong),
then notifies according to config system{}:

  crash      no clean shutdown: crashed, hung or lost power   → crash_priority (high)
  clean      shut down normally, but not from the dashboard   → reboot_priority (default)
  requested  the Restart host button                          → silent, unless
                                                                notify_dashboard_reboot
When the host didn't reboot but the dashboard's previous run left no clean
stop, the dashboard went away unasked (crashed, killed, or hung until gunicorn
replaced it): reported through the service watcher (notify/services.py),
which words it and keeps a crash loop from flooding.

Then it writes the heartbeat every HEARTBEAT_S for as long as it runs.
"""
import socket
import time

from . import host_state
from .alerts import clock
from .model import Notification, human_duration

CLOCK_WAIT_S = 180
# Past this uptime the clock has had every chance to sync (or never will)
CLOCK_WAIT_UPTIME_S = 600


class SystemMonitor:
    def __init__(self, svc, path=None, *, sleep=time.sleep, clock_fn=time.time):
        self.svc = svc
        self.path = path
        self.sleep = sleep
        self.now = clock_fn
        self.host = socket.gethostname()
        self.boot_event = None
        self.last_restart = None

    def info(self) -> dict:
        rec = host_state.load(self.path or host_state.STATE_FILE)
        return {'boot_id': (rec.get('boot_id') or '')[:8], 'booted_at': rec.get('booted_at'),
                'alive_at': rec.get('alive_at'), 'last_reboot': rec.get('last_reboot'),
                'pending_reboot': rec.get('pending_reboot')}

    def wait_for_clock(self):
        uptime = host_state.read_uptime()
        if uptime is None or uptime > CLOCK_WAIT_UPTIME_S:
            return
        deadline = self.now() + CLOCK_WAIT_S
        while not host_state.clock_synced() and self.now() < deadline:
            self.sleep(5)

    def compose(self, report, booted_at) -> Notification:
        how = report['how']
        last_seen = report.get('last_seen')
        prev = report.get('prev_booted_at')
        down = f' (down {human_duration(booted_at - last_seen)})' if last_seen and booted_at >= last_seen else ''
        back = f'Back up at {clock(booted_at, self.now())}{down}.'
        had = f' It had been up {human_duration(last_seen - prev)}.' if last_seen and prev and last_seen > prev else ''
        system = self.svc.config.get()['system']
        if how == 'crash':
            seen = f'Last heard from at {clock(last_seen, self.now())}. ' if last_seen else ''
            return Notification(
                title=f'{self.host} rebooted unexpectedly',
                message=f"It didn't shut down cleanly: a crash, hang or power loss. {seen}{back}{had}",
                priority=system['crash_priority'], severity='critical', source='system', key='system:reboot',
                click_path='/', tags=['boom'])
        if how == 'clean':
            stopped = report.get('clean_stop_at')
            when = f' at {clock(stopped, self.now())}' if stopped else ''
            return Notification(
                title=f'{self.host} rebooted',
                message=f'Clean shutdown{when}, but not from the dashboard. {back}{had}',
                priority=system['reboot_priority'], severity='warning', source='system', key='system:reboot',
                click_path='/', tags=['arrows_counterclockwise'])
        return Notification(
            title=f'{self.host} is back online',
            message=f'Restarted from the dashboard. {back}',
            priority='low', severity='ok', source='system', key='system:reboot', click_path='/')

    def should_notify(self, report) -> bool:
        system = self.svc.config.get()['system']
        if report['how'] == 'requested':
            return system['notify_dashboard_reboot']
        return system['reboot_alert']

    def check_restart(self, previous):
        """Same boot: how did the dashboard's previous run end?"""
        info = host_state.classify_restart(previous, host_state.process_identity()[1])
        self.last_restart = info
        if info and info['how'] in ('worker', 'process'):
            return self.svc.services.dashboard_restarted(info, self.now())
        return []

    def startup(self):
        """Classify this boot and send the reboot notice if there is one."""
        result = host_state.begin_boot(self.path)
        self.boot_event = result
        if result.get('kind') == 'same_boot':
            try:
                self.check_restart(result.get('previous'))
            except Exception as e:
                print(f'Notifications: dashboard restart check failed: {e}')
        report = result.get('report') or result.get('pending')
        if not report:
            return None
        self.wait_for_clock()
        uptime = host_state.read_uptime()
        booted_at = self.now() - uptime if uptime is not None else self.now()
        sent = None
        if self.should_notify(report):
            sent = self.svc.notify(self.compose(report, booted_at))
        host_state.finish_reboot(booted_at, self.path)
        return sent

    def run_forever(self):
        try:
            self.startup()
        except Exception as e:
            print(f'Notifications: reboot check failed: {e}')
        while True:
            self.sleep(host_state.HEARTBEAT_S)
            host_state.heartbeat(path=self.path)
