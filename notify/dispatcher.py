"""Gets notifications out without ever making the caller wait.

submit() records the notification in the history and queues one delivery per
target channel; a single worker thread sends them. A slow or unreachable ntfy
server therefore never stalls the alert engine, an ingest request or startup.
Transient failures (no network yet at boot, server busy, 429) are retried with
backoff for up to GIVE_UP_S; permanent ones (bad token, bad topic) fail at once
with the server's own error, shown in the History tab.

Guards, in order:
  * COCKPIT_NOTIFICATIONS=0 in the environment: nothing is sent (preview and
    benchmark instances must set it: their copied DB goes stale and their
    stale-data rules would page the phone).
  * Pause (muted_until): recorded as "muted", rules keep evaluating.
  * Flood guard: at most settings.max_per_hour per rolling hour. Past it, one
    "holding the rest" warning goes out and the rest are recorded as
    "rate_limited".
Test sends (the Send test button) bypass the pause and the flood guard.
"""
import os
import threading
import time
from collections import deque
from typing import Optional

from .channels import ChannelError, make_channel
from .model import Notification

RETRY_DELAYS_S = (10, 30, 60, 120, 300)
GIVE_UP_S = 1800
IDLE_WAIT_S = 60


def sending_enabled() -> bool:
    return os.environ.get('COCKPIT_NOTIFICATIONS', '1').strip().lower() not in ('0', 'off', 'false', 'no')


def overall_status(results: dict) -> str:
    sts = [r.get('status') for r in results.values()]
    if not sts:
        return 'no_channels'
    if all(s == 'delivered' for s in sts):
        return 'delivered'
    if any(s in ('queued', 'retrying') for s in sts):
        return 'sending'
    if any(s == 'delivered' for s in sts):
        return 'partial'
    return 'failed'


class Dispatcher:
    def __init__(self, svc, enabled: Optional[bool] = None, clock=time.time):
        self.svc = svc
        self.enabled = sending_enabled() if enabled is None else enabled
        self.clock = clock
        self._outbox = []
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._sent = deque()          # submit times counted by the flood guard
        self._flood_warned_at = None

    # ------------------------------------------------------------ helpers
    def _channels(self):
        """Valid, enabled channel configs by id."""
        return {c['cfg']['id']: c['cfg'] for c in self.svc.config.get()['channels']
                if c['cfg'] and c['cfg'].get('enabled', True)}

    def _targets(self, n: Notification):
        enabled = self._channels()
        if n.channels:
            named = [cid for cid in n.channels if cid in enabled]
            if named:
                return named
            # The rule names channels that are gone or off: better every channel than none
        return list(enabled)

    def link_for(self, n: Notification) -> Optional[str]:
        base = self.svc.config.get()['settings'].get('link_base')
        return f'{base}{n.click_path}' if base and n.click_path else None

    def _over_limit(self, now) -> bool:
        limit = self.svc.config.get()['settings']['max_per_hour']
        while self._sent and self._sent[0] <= now - 3600:
            self._sent.popleft()
        return len(self._sent) >= limit

    # ------------------------------------------------------------ submit
    def submit(self, n: Notification, *, _bypass_limit=False) -> dict:
        """Record and queue `n`. Returns its history entry."""
        now = self.clock()
        entry = {'id': n.id, 'at': now, 'title': n.title, 'message': n.message, 'priority': n.priority,
                 'severity': n.severity, 'source': n.source, 'key': n.key, 'results': {}}
        flood_warning = None
        with self._lock:
            if not self.enabled:
                entry['status'] = 'disabled'
            elif n.source != 'test' and (self.svc.state.muted_until() or 0) > now:
                entry['status'] = 'muted'
            elif n.source != 'test' and not _bypass_limit and self._over_limit(now):
                entry['status'] = 'rate_limited'
                if self._flood_warned_at is None or now - self._flood_warned_at >= 3600:
                    self._flood_warned_at = now
                    flood_warning = Notification(
                        title='Too many notifications',
                        message=(f'More than {self.svc.config.get()["settings"]["max_per_hour"]} in the last hour. '
                                 'Holding the rest for now; see the History tab in Charts → Alerts.'),
                        priority='high', severity='warning', source='system', key='flood',
                        click_path='/charts#alerts')
            else:
                targets = self._targets(n)
                if n.source != 'test':
                    self._sent.append(now)
                for cid in targets:
                    entry['results'][cid] = {'status': 'queued', 'attempts': 0}
                    self._outbox.append({'entry': n.id, 'channel': cid, 'n': n, 'attempts': 0,
                                         'first_at': now, 'next_at': now})
                entry['status'] = overall_status(entry['results'])
        self.svc.state.add_history(entry)
        if flood_warning:
            self.submit(flood_warning, _bypass_limit=True)
        self._wake.set()
        return entry

    # ------------------------------------------------------------ worker
    def process_due(self, now: Optional[float] = None) -> float:
        """Attempt every delivery that is due. Returns seconds until the next one."""
        now = self.clock() if now is None else now
        with self._lock:
            due = [it for it in self._outbox if it['next_at'] <= now]
            self._outbox = [it for it in self._outbox if it['next_at'] > now]
        for item in due:
            self._attempt(item, now)
        with self._lock:
            if not self._outbox:
                return IDLE_WAIT_S
            return max(0.0, min(it['next_at'] for it in self._outbox) - self.clock())

    def _attempt(self, item, now):
        n = item['n']
        cfg = self._channels().get(item['channel'])
        item['attempts'] += 1
        result = {'attempts': item['attempts'], 'at': now}
        if cfg is None:
            result.update(status='failed', error='The channel was removed or turned off')
        else:
            try:
                make_channel(cfg).send(n, self.link_for(n))
                result['status'] = 'delivered'
            except ChannelError as e:
                delay = RETRY_DELAYS_S[min(item['attempts'] - 1, len(RETRY_DELAYS_S) - 1)]
                if e.retry_after:
                    delay = max(delay, e.retry_after)
                if e.retriable and now + delay - item['first_at'] <= GIVE_UP_S:
                    item['next_at'] = now + delay
                    with self._lock:
                        self._outbox.append(item)
                    result.update(status='retrying', error=str(e), next_at=item['next_at'])
                else:
                    result.update(status='failed', error=str(e) + (' (gave up after 30 min)' if e.retriable else ''))
            except Exception as e:  # a bug in a channel must not kill the worker
                result.update(status='failed', error=f'{type(e).__name__}: {e}')
        if result['status'] != 'delivered':
            print(f"Notifications: {item['channel']} {result['status']}: {result.get('error')}")

        def apply(entry):
            entry['results'][item['channel']] = result
            entry['status'] = overall_status(entry['results'])
        self.svc.state.update_history(item['entry'], apply)

    def run_forever(self):
        while True:
            try:
                wait = self.process_due()
            except Exception as e:
                print(f'Notifications: dispatcher error: {e}')
                wait = 10
            self._wake.wait(timeout=wait)
            self._wake.clear()

    def pending(self) -> int:
        with self._lock:
            return len(self._outbox)

    # ------------------------------------------------------------ test sends
    def send_now(self, cfg: dict, n: Notification) -> dict:
        """Send synchronously through one channel config (the Send test button).
        Returns {'ok': True} or {'ok': False, 'error', 'retriable'}; recorded in history."""
        now = self.clock()
        entry = {'id': n.id, 'at': now, 'title': n.title, 'message': n.message, 'priority': n.priority,
                 'severity': n.severity, 'source': n.source, 'key': n.key, 'results': {}}
        cid = cfg.get('id') or 'draft'
        if not self.enabled:
            out = {'ok': False, 'error': 'Sending is turned off on this server (COCKPIT_NOTIFICATIONS=0)', 'retriable': False}
            entry['status'] = 'disabled'
        else:
            try:
                make_channel(cfg).send(n, self.link_for(n))
                out = {'ok': True}
                entry['results'][cid] = {'status': 'delivered', 'attempts': 1, 'at': now}
            except ChannelError as e:
                out = {'ok': False, 'error': str(e), 'retriable': e.retriable}
                entry['results'][cid] = {'status': 'failed', 'attempts': 1, 'at': now, 'error': str(e)}
            except Exception as e:
                out = {'ok': False, 'error': f'{type(e).__name__}: {e}', 'retriable': False}
                entry['results'][cid] = {'status': 'failed', 'attempts': 1, 'at': now, 'error': out['error']}
            entry['status'] = overall_status(entry['results'])
        self.svc.state.add_history(entry)
        return out
