"""
Background jobs for data management (rename/merge, clear, prune, backup),
the nightly retention run, and crash recovery.

One job runs at a time. A job runs in a real OS thread (eventlet's tpool in
production, a plain thread in debug/tests) so long SQLite work never blocks
the event loop; its progress lives in a plain dict the HTTP layer polls.

Every job: [backup] -> journal 'start' (with its plan) -> work -> journal
'done' / 'failed'. Operations are idempotent (see maintenance.py), so one
interrupted by a crash or restart is re-run once at the next start.
"""
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from typing import Callable, Optional

from timeseries.maintenance import DataError, Maintenance, new_op_id, real_lock

# Nightly retention run: local time of day. 03:30 is clear of the midnight
# rollover, any 2-3am DST jump, and active use.
PRUNE_AT = (3, 30)
BUSY_RETRY_S = 600


def _in_background(fn, *args):
    """Run fn in a real OS thread, eventlet-safe."""
    try:
        from eventlet import patcher
        if patcher.is_monkey_patched('thread'):
            import eventlet
            from eventlet import tpool
            eventlet.spawn(tpool.execute, fn, *args)
            return
    except ImportError:
        pass
    threading.Thread(target=fn, args=args, daemon=True).start()


def next_prune_time(now: Optional[datetime] = None) -> datetime:
    now = now or datetime.now()
    at = now.replace(hour=PRUNE_AT[0], minute=PRUNE_AT[1], second=0, microsecond=0)
    return at if at > now else at + timedelta(days=1)


class JobRunner:
    def __init__(self, maintenance: Maintenance, on_change: Optional[Callable[[], None]] = None):
        self.m = maintenance
        self.on_change = on_change  # e.g. drop cached stats when data changed
        self._lock = real_lock()
        self.current: Optional[dict] = None
        self.recent = deque(maxlen=20)
        self.last_prune: Optional[dict] = None

    def busy(self) -> bool:
        with self._lock:
            return self.current is not None

    def get(self, job_id: str) -> Optional[dict]:
        with self._lock:
            if self.current and self.current['id'] == job_id:
                return dict(self.current, steps=[dict(s) for s in self.current['steps']])
            for j in self.recent:
                if j['id'] == job_id:
                    return dict(j)
        return None

    def snapshot(self) -> Optional[dict]:
        with self._lock:
            return dict(self.current, steps=[dict(s) for s in self.current['steps']]) if self.current else None

    def start(self, kind: str, title: str, work: Callable, *, plan=None, backup: bool = False,
              op_id: Optional[str] = None, resumed: bool = False, sync: bool = False) -> dict:
        """Queue a job. `work(op_id, progress)` returns a JSON-able result."""
        with self._lock:
            if self.current is not None:
                raise DataError(f'Another data operation is running: {self.current["title"]}')
            steps = ([{'key': 'backup', 'label': 'Backing up the database', 'state': 'pending', 'progress': 0}] if backup else []) + [
                {'key': 'work', 'label': title, 'state': 'pending', 'progress': 0},
            ]
            job = {'id': op_id or new_op_id(), 'kind': kind, 'title': title, 'status': 'running', 'steps': steps,
                   'started': time.time(), 'finished': None, 'result': None, 'error': None, 'resumed': resumed}
            self.current = job
        if sync:
            self._run(job, work, plan, backup)
        else:
            _in_background(self._run, job, work, plan, backup)
        return dict(job)

    def _step(self, job, key, **fields):
        with self._lock:
            for s in job['steps']:
                if s['key'] == key:
                    s.update(fields)

    def _run(self, job, work, plan, backup):
        op_id = job['id']
        backup_info = None
        try:
            if backup:
                self._step(job, 'backup', state='running')
                backup_info = self.m.backup(reason=job['title'], op_id=op_id,
                                            progress=lambda f: self._step(job, 'backup', progress=f))
                self._step(job, 'backup', state='done', progress=1)
            self.m.journal(op_id, 'resumed' if job['resumed'] else 'start', kind=job['kind'], title=job['title'],
                           plan=plan, backup=backup_info and backup_info['path'])
            self._step(job, 'work', state='running')
            result = work(op_id, lambda f: self._step(job, 'work', progress=f))
            self._step(job, 'work', state='done', progress=1)
            self.m.journal(op_id, 'done', result=result)
            with self._lock:
                job.update(status='done', result=result, finished=time.time())
        except Exception as e:  # noqa: BLE001 - reported to the UI and the journal
            for s in job['steps']:
                if s['state'] == 'running':
                    self._step(job, s['key'], state='failed')
            try:
                self.m.journal(op_id, 'failed', error=str(e))
            except OSError:
                pass
            with self._lock:
                job.update(status='failed', error=str(e), finished=time.time())
        finally:
            with self._lock:
                self.recent.appendleft(dict(job))
                self.current = None
                if job['kind'] == 'prune':
                    self.last_prune = dict(job)
            if self.on_change:
                try:
                    self.on_change()
                except Exception:  # noqa: BLE001
                    pass

    # ---------------------------------------------------- job definitions
    def rename(self, from_name: str, to_name: str, backup: bool = True, sync: bool = False, plan: Optional[dict] = None) -> dict:
        # Always planned server-side; routes pass a plan they computed off the event loop.
        plan = plan or self.m.plan_rename(from_name, to_name)
        if plan['problems']:
            raise DataError('; '.join(plan['problems']))
        verb = 'Merging' if plan['merge_into_existing'] else 'Renaming'
        return self.start('rename', f'{verb} {plan["from"]} → {plan["to"]}',
                          lambda op_id, progress: self.m.execute_rename(plan, op_id, progress),
                          plan=plan, backup=backup, sync=sync)

    def split(self, from_name: str, to_name: str, until: float, backup: bool = True, sync: bool = False) -> dict:
        plan = self.m.plan_split(from_name, to_name, until)
        if plan['problems']:
            raise DataError('; '.join(plan['problems']))
        return self.start('split', f'Moving {from_name} history into {to_name}',
                          lambda op_id, progress: self.m.execute_split(plan, op_id, progress),
                          plan=plan, backup=backup, sync=sync)

    def extract(self, plan: dict, title: str, backup: bool = True, sync: bool = False) -> dict:
        return self.start('extract', title, lambda op_id, progress: self.m.execute_extract(plan, op_id, progress),
                          plan=plan, backup=backup, sync=sync)

    def delete_node(self, name: str, backup: bool = True, sync: bool = False, plan: Optional[dict] = None) -> dict:
        plan = plan or self.m.plan_delete_node(name)
        return self.start('delete_node', f'Deleting node {plan["name"]}',
                          lambda op_id, progress: self.m.delete_node(plan['name'], plan['series_ids'], progress),
                          plan=plan, backup=backup, sync=sync)

    def clear(self, series_ids, start, end, backup: bool = True, sync: bool = False) -> dict:
        n = len(series_ids)
        plan = {'series_ids': list(series_ids), 'start': start, 'end': end}
        return self.start('clear', f'Clearing data from {n} series' if n != 1 else f'Clearing data from {series_ids[0]}',
                          lambda op_id, progress: self.m.clear_range(series_ids, start, end, progress),
                          plan=plan, backup=backup, sync=sync)

    def delete_series(self, series_ids, backup: bool = True, sync: bool = False) -> dict:
        plan = {'series_ids': list(series_ids)}
        return self.start('delete', f'Deleting {len(series_ids)} series',
                          lambda op_id, progress: self.m.delete_series(series_ids, progress),
                          plan=plan, backup=backup, sync=sync)

    def prune(self, backup: bool = False, sync: bool = False, reason: str = 'Applying retention policies') -> dict:
        plan = self.m.plan_prune()
        return self.start('prune', reason, lambda op_id, progress: self.m.prune(plan=plan, progress=progress),
                          plan={'series': plan, 'samples': sum(p['samples'] for p in plan)}, backup=backup, sync=sync)

    def backup_now(self, sync: bool = False) -> dict:
        return self.start('backup', 'Backing up the database',
                          lambda op_id, progress: self.m.backup(reason='Manual backup', op_id=op_id, progress=progress),
                          sync=sync)

    # ---------------------------------------------------- recovery + schedule
    def recover(self, sync: bool = False) -> list:
        """Re-run operations a crash interrupted (once each; a second failure is left for a human)."""
        resumed = []
        for op in self.m.incomplete_operations():
            if op.get('resumed'):
                self.m.journal(op['op_id'], 'interrupted', error='interrupted twice; not retried again')
                continue
            plan = op.get('plan') or {}
            kind = op.get('kind')
            try:
                if kind == 'rename' and plan.get('moves'):
                    self.start('rename', f'{op.get("title")} (resumed)', lambda op_id, progress, p=plan: self.m.execute_rename(p, op_id, progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                elif kind == 'clear' and plan.get('series_ids'):
                    self.start('clear', f'{op.get("title")} (resumed)',
                               lambda op_id, progress, p=plan: self.m.clear_range(p['series_ids'], p.get('start'), p.get('end'), progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                elif kind == 'delete' and plan.get('series_ids'):
                    self.start('delete', f'{op.get("title")} (resumed)', lambda op_id, progress, p=plan: self.m.delete_series(p['series_ids'], progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                elif kind == 'split' and plan.get('moves') and plan.get('until') is not None:
                    self.start('split', f'{op.get("title")} (resumed)', lambda op_id, progress, p=plan: self.m.execute_split(p, op_id, progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                elif kind == 'extract' and plan.get('moves'):
                    self.start('extract', f'{op.get("title")} (resumed)', lambda op_id, progress, p=plan: self.m.execute_extract(p, op_id, progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                elif kind == 'delete_node' and plan.get('series_ids') and plan.get('name'):
                    self.start('delete_node', f'{op.get("title")} (resumed)',
                               lambda op_id, progress, p=plan: self.m.delete_node(p['name'], p['series_ids'], progress),
                               plan=plan, op_id=op['op_id'], resumed=True, sync=True)
                else:
                    # prune / backup: nothing to finish; the next run starts over
                    self.m.journal(op['op_id'], 'interrupted', error='server restarted during the operation')
                    continue
                resumed.append(op['op_id'])
            except DataError as e:
                self.m.journal(op['op_id'], 'failed', error=f'resume: {e}')
        return resumed

    def nightly_loop(self, sleep: Callable[[float], None] = time.sleep):
        """Forever: at PRUNE_AT local time, prune by policy (if any) and compact the journal."""
        while True:
            wait = (next_prune_time() - datetime.now()).total_seconds()
            # wake at least hourly so clock changes / suspend can't strand the schedule
            sleep(max(1.0, min(wait, 3600.0)))
            if (next_prune_time() - datetime.now()).total_seconds() < 23.5 * 3600:
                continue  # woke early; not time yet
            self.run_scheduled(sleep)

    def run_scheduled(self, sleep: Callable[[float], None] = time.sleep):
        for _ in range(12):
            if not self.busy():
                break
            sleep(BUSY_RETRY_S)
        try:
            self.m.compact_journal()
            if self.m.get_policies():
                self.prune(reason='Nightly retention')  # runs in its own worker thread
        except DataError as e:
            print(f'Nightly retention skipped: {e}')


def start_data_maintenance(runner: JobRunner):
    """At server start: re-run interrupted operations (in a worker thread, since a
    resumed rename can take a while), then keep the nightly schedule (a cheap
    sleeping thread that only kicks off the prune job)."""
    _in_background(runner.recover, True)
    threading.Thread(target=runner.nightly_loop, daemon=True, name='Data maintenance').start()
