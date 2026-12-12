"""Threshold alerts on chart data.

A rule watches one or more series and notifies when its condition has held
long enough. Everything that decides *whether* to notify is pure (no I/O,
no clock): compile_rule() validates a rule, compute_reading() turns raw
samples into the value a rule compares, step() advances one series' state.
The live engine (AlertEngine, every eval_interval) and the backtest (replaying
history to tune a rule) both run exactly that code, so a preview always
matches what will really happen.

State per (rule, series):

    ok ──breach──▶ pending ──held `hold`──▶ firing ──clear──▶ clearing ──clear for `clear_hold`──▶ ok
                     │                        ▲  └─ every `repeat`: reminder   │
                     └──── clear ───▶ ok      └──────────── breach again ──────┘

Notifications go out on firing, on each reminder and (if notify_resolved) on
the way back to ok. With no data in the window a series' state is held and
reminders pause: a dead sensor is the `stale` condition's job.
"""
import math
import re
import socket
import statistics
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from .model import (PRIORITIES, DurationError, Notification, format_duration, human_duration,
                    lower_priority, parse_duration)

OPS = ('above', 'below', 'stale')
REDUCERS = ('latest', 'avg', 'median', 'min', 'max')
# "latest" ignores a reading older than this: it's no longer "the" value
LATEST_MAX_AGE_S = 900
MAX_SERIES = 20
MIN_WINDOW_S = 30
MAX_WINDOW_S = 86400
MAX_HOLD_S = 7 * 86400
MIN_REPEAT_S = 60
MAX_REPEAT_S = 30 * 86400
MIN_STALE_S = 60
MAX_STALE_S = 30 * 86400
STATES = ('ok', 'pending', 'firing', 'clearing')
# Worst first: a rule's overall state is its worst series'
STATE_RANK = {'firing': 0, 'clearing': 1, 'pending': 2, 'no_data': 3, 'missing': 4, 'ok': 5, 'disabled': 6, 'error': 7}

_RULE_ID = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')


class RuleError(ValueError):
    """An invalid rule; the message names the field."""


@dataclass(frozen=True)
class Rule:
    id: str
    name: str
    enabled: bool
    series: Tuple[str, ...]
    op: str
    value: float          # threshold for above/below; seconds of silence for stale
    reduce: str
    window: float
    hold: float
    repeat: float
    notify_resolved: bool
    hysteresis: float
    clear_hold: float
    priority: str
    channels: Tuple[str, ...]   # () = every enabled channel

    def signature(self) -> list:
        """What a series' state depends on: change any of it and the state restarts."""
        return [self.op, self.value, self.reduce, self.window, self.hold, self.hysteresis, self.clear_hold]

    @property
    def lookback(self) -> float:
        """How far back a reading looks at samples."""
        if self.op == 'stale':
            return 0
        return self.window if self.reduce != 'latest' else LATEST_MAX_AGE_S


# ---------------------------------------------------------------- validation
def _duration(raw, key, default, *, lo=0.0, hi=None, allow_zero=True, label=None):
    label = label or key
    v = raw.get(key, default)
    try:
        s = parse_duration(v, field_name=label)
    except DurationError as e:
        raise RuleError(str(e)) from None
    if s == 0 and allow_zero:
        return 0.0
    if s < lo:
        raise RuleError(f'{label} must be at least {format_duration(lo)}' + (' (or "0")' if allow_zero else ''))
    if hi is not None and s > hi:
        raise RuleError(f'{label} must be at most {format_duration(hi)}')
    return s


def _number(v, label):
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        raise RuleError(f'{label} must be a number')
    return float(v)


def default_name(series, op, value, units=''):
    target = series[0] if series else 'series'
    if len(series) > 1:
        target += f' (+{len(series) - 1})'
    if op == 'stale':
        return f'{target}: no data for {human_duration(value)}'
    return f'{target} {op} {value:g}{units}'


def compile_rule(raw, rule_id: Optional[str] = None) -> Tuple[dict, Rule]:
    """Validate a rule as written (UI or config file).

    Returns (clean, rule): `clean` is the canonical form to store (known keys,
    durations written as "10m"), `rule` the compiled form the engine runs.
    Raises RuleError naming the offending field.
    """
    if not isinstance(raw, dict):
        raise RuleError('a rule must be a JSON object')
    rid = raw.get('id', rule_id)
    if not isinstance(rid, str) or not _RULE_ID.match(rid):
        raise RuleError('id must be 1-64 lowercase letters, digits, - or _')

    series = raw.get('series')
    if isinstance(series, str):
        series = [series]
    if not isinstance(series, list) or not series:
        raise RuleError('series must name at least one series')
    if len(series) > MAX_SERIES:
        raise RuleError(f'at most {MAX_SERIES} series per rule')
    clean_series = []
    for s in series:
        if not isinstance(s, str) or not s.strip() or len(s) > 200:
            raise RuleError('each series must be a series id')
        if s.strip() not in clean_series:
            clean_series.append(s.strip())

    cond = raw.get('condition')
    if not isinstance(cond, dict):
        raise RuleError('condition must be an object like {"op": "above", "value": 80}')
    op = cond.get('op')
    if op not in OPS:
        raise RuleError(f'condition.op must be one of {", ".join(OPS)}')
    if op == 'stale':
        value = _duration(cond, 'after', None, lo=MIN_STALE_S, hi=MAX_STALE_S, allow_zero=False, label='condition.after')
        clean_cond = {'op': op, 'after': format_duration(value)}
    else:
        if 'value' not in cond:
            raise RuleError('condition.value is required')
        value = _number(cond['value'], 'condition.value')
        clean_cond = {'op': op, 'value': cond['value']}

    smooth = raw.get('smooth') or {}
    if not isinstance(smooth, dict):
        raise RuleError('smooth must be an object like {"reduce": "avg", "window": "5m"}')
    reduce = smooth.get('reduce', 'latest')
    if reduce not in REDUCERS:
        raise RuleError(f'smooth.reduce must be one of {", ".join(REDUCERS)}')
    window = 0.0
    if op == 'stale':
        reduce = 'latest'
    elif reduce != 'latest':
        window = _duration(smooth, 'window', None, lo=MIN_WINDOW_S, hi=MAX_WINDOW_S, allow_zero=False, label='smooth.window')

    hold = _duration(raw, 'hold', '0', hi=MAX_HOLD_S)
    repeat = _duration(raw, 'repeat', '0', lo=MIN_REPEAT_S, hi=MAX_REPEAT_S)
    clear_hold = _duration(raw, 'clear_hold', '0', hi=MAX_HOLD_S, label='clear_hold')

    notify_resolved = raw.get('notify_resolved', True)
    if not isinstance(notify_resolved, bool):
        raise RuleError('notify_resolved must be true or false')
    enabled = raw.get('enabled', True)
    if not isinstance(enabled, bool):
        raise RuleError('enabled must be true or false')

    hysteresis = 0.0
    if op != 'stale':
        hysteresis = _number(raw.get('hysteresis', 0), 'hysteresis')
        if hysteresis < 0:
            raise RuleError('hysteresis must be zero or more')

    priority = raw.get('priority', 'default')
    if priority not in PRIORITIES:
        raise RuleError(f'priority must be one of {", ".join(PRIORITIES)}')

    channels = raw.get('channels') or []
    if not isinstance(channels, list) or not all(isinstance(c, str) and c for c in channels):
        raise RuleError('channels must be a list of channel ids (empty = all)')

    name = raw.get('name')
    if name is None or (isinstance(name, str) and not name.strip()):
        name = default_name(clean_series, op, value)
    if not isinstance(name, str) or len(name.strip()) > 80:
        raise RuleError('name must be at most 80 characters')
    name = name.strip()

    rule = Rule(id=rid, name=name, enabled=enabled, series=tuple(clean_series), op=op, value=value,
                reduce=reduce, window=window, hold=hold, repeat=repeat, notify_resolved=notify_resolved,
                hysteresis=hysteresis, clear_hold=clear_hold, priority=priority, channels=tuple(channels))
    clean = {'id': rid, 'name': name, 'enabled': enabled, 'series': clean_series, 'condition': clean_cond}
    if op != 'stale':
        clean['smooth'] = {'reduce': reduce, 'window': format_duration(window)} if reduce != 'latest' else {'reduce': 'latest'}
    clean.update({'hold': format_duration(hold), 'repeat': format_duration(repeat),
                  'notify_resolved': notify_resolved})
    if op != 'stale':
        clean['hysteresis'] = raw.get('hysteresis', 0)
    clean.update({'clear_hold': format_duration(clear_hold), 'priority': priority, 'channels': list(channels)})
    return clean, rule


# ---------------------------------------------------------------- the pure core
def _ts(row):
    return row['timestamp'] if isinstance(row, dict) else row[0]


def _val(row):
    return row['value'] if isinstance(row, dict) else row[1]


def reduce_values(kind: str, values: List[float]) -> float:
    if kind == 'avg':
        return sum(values) / len(values)
    if kind == 'median':
        return statistics.median(values)
    if kind == 'min':
        return min(values)
    return max(values)


def compute_reading(rule: Rule, rows, now: float) -> Optional[float]:
    """The value `rule` compares at time `now`, from `rows` (ascending
    (timestamp, value) pairs or dicts, none after `now`). None = no data.

    above/below: the latest reading (≤ LATEST_MAX_AGE_S old), or the
    avg/median/min/max of the readings in (now - window, now].
    stale: seconds since the newest sample.
    """
    if rule.op == 'stale':
        if not rows:
            return None
        return max(0.0, now - _ts(rows[-1]))
    if rule.reduce == 'latest':
        for row in reversed(rows):
            if _ts(row) < now - LATEST_MAX_AGE_S:
                return None
            if _val(row) is not None:
                return float(_val(row))
        return None
    start = now - rule.window
    values = [float(_val(r)) for r in rows if _ts(r) > start and _val(r) is not None]
    return reduce_values(rule.reduce, values) if values else None


def enters(rule: Rule, v: float) -> bool:
    """The condition is breached (from ok / pending)."""
    if rule.op == 'above':
        return v > rule.value
    if rule.op == 'below':
        return v < rule.value
    return v > rule.value


def still_breached(rule: Rule, v: float) -> bool:
    """Firing stays firing until the value is back past the threshold by `hysteresis`."""
    if rule.op == 'above':
        return v > rule.value - rule.hysteresis
    if rule.op == 'below':
        return v < rule.value + rule.hysteresis
    return v > rule.value


def _worse(rule: Rule, a, b):
    if a is None:
        return b
    return min(a, b) if rule.op == 'below' else max(a, b)


def step(rule: Rule, st: dict, value: Optional[float], now: float):
    """Advance one series' state by one evaluation. Returns (state, events).

    `st` is {'state', 'since', 'breach_since', 'fired_at', 'last_notified', 'worst'}
    (missing keys = fresh). Never mutates `st`. Events are
    {'kind': 'firing'|'reminder'|'resolved', 'at', 'value', ...state fields}.
    """
    st = dict(st or {})
    state = st.get('state', 'ok')
    if state not in STATES:
        state = 'ok'
    st['state'] = state
    if value is None:
        return st, []          # no data: hold the state, no reminders
    events = []

    def event(kind):
        events.append({'kind': kind, 'at': now, 'value': value, 'breach_since': st.get('breach_since'),
                       'fired_at': st.get('fired_at'), 'worst': st.get('worst')})

    def to(new_state):
        st['state'] = new_state
        st['since'] = now

    def fire():
        to('firing')
        st['fired_at'] = now
        st['last_notified'] = now
        event('firing')

    def resolve():
        if rule.notify_resolved:
            event('resolved')
        for k in ('breach_since', 'fired_at', 'last_notified', 'worst'):
            st.pop(k, None)
        to('ok')

    if state == 'ok':
        if enters(rule, value):
            st['breach_since'] = now
            st['worst'] = value
            if rule.hold <= 0:
                fire()
            else:
                to('pending')
    elif state == 'pending':
        if not enters(rule, value):
            st.pop('breach_since', None)
            st.pop('worst', None)
            to('ok')
        else:
            st['worst'] = _worse(rule, st.get('worst'), value)
            if now - st.get('breach_since', now) >= rule.hold:
                fire()
    elif state == 'firing':
        if still_breached(rule, value):
            st['worst'] = _worse(rule, st.get('worst'), value)
            if rule.repeat > 0 and now - st.get('last_notified', now) >= rule.repeat:
                st['last_notified'] = now
                event('reminder')
        elif rule.clear_hold <= 0:
            resolve()
        else:
            to('clearing')
    elif state == 'clearing':
        if still_breached(rule, value):
            st['worst'] = _worse(rule, st.get('worst'), value)
            to('firing')        # back to firing, quietly: it never resolved
        elif now - st.get('since', now) >= rule.clear_hold:
            resolve()
    return st, events


# ---------------------------------------------------------------- backtest
BACKTEST_STEP_S = 60
BACKTEST_MAX_EVENTS = 60
BACKTEST_MAX_INTERVALS = 200


def simulate(rule: Rule, rows, start: float, end: float, step_s: float = BACKTEST_STEP_S):
    """Replay `rule` over one series' history: ticks every `step_s` from
    `start` to `end`, the same step() the engine runs. `rows` must be
    ascending and may begin before `start` (the window's warm-up).

    Returns (events, intervals): intervals are [start, end|None] spans spent
    firing (or clearing back from it)."""
    rows = [(_ts(r), _val(r)) for r in rows]
    st = {'state': 'ok'}
    events = []
    intervals = []
    window = deque()
    total = 0.0     # running sum / count of non-null values in `window` (for avg)
    count = 0
    i = 0
    last_ts = None
    keep = rule.lookback
    t = start
    while t <= end:
        while i < len(rows) and rows[i][0] <= t:
            ts, v = rows[i]
            last_ts = ts
            window.append((ts, v))
            if v is not None:
                total += v
                count += 1
            i += 1
        while window and window[0][0] <= t - keep:
            _, v = window.popleft()
            if v is not None:
                total -= v
                count -= 1
        if rule.op == 'stale':
            value = (t - last_ts) if last_ts is not None else None
        elif rule.reduce == 'avg':
            value = total / count if count else None
        else:
            value = compute_reading(rule, window, t)
        before = st.get('state')
        st, evs = step(rule, st, value, t)
        after = st.get('state')
        if before not in ('firing', 'clearing') and after in ('firing', 'clearing'):
            intervals.append([t, None])
        elif before in ('firing', 'clearing') and after not in ('firing', 'clearing') and intervals:
            intervals[-1][1] = t
        events.extend(evs)
        t += step_s
    return events, intervals


def backtest(rule: Rule, rows_by_series: Dict[str, list], start: float, end: float,
             step_s: float = BACKTEST_STEP_S) -> dict:
    counts = {'firing': 0, 'reminder': 0, 'resolved': 0}
    per_series = {}
    all_events = []
    firing_s = 0.0
    for sid in rule.series:
        events, intervals = simulate(rule, rows_by_series.get(sid) or [], start, end, step_s)
        for ev in events:
            counts[ev['kind']] += 1
            all_events.append({'at': ev['at'], 'kind': ev['kind'], 'series': sid, 'value': ev['value']})
        secs = sum((b if b is not None else end) - a for a, b in intervals)
        firing_s += secs
        per_series[sid] = {'intervals': intervals[-BACKTEST_MAX_INTERVALS:], 'firing_seconds': secs,
                           'samples': len(rows_by_series.get(sid) or [])}
    all_events.sort(key=lambda e: e['at'])
    return {'start': start, 'end': end, 'step': step_s, 'counts': counts,
            'notifications': counts['firing'] + counts['reminder'] + (counts['resolved'] if rule.notify_resolved else 0),
            'firing_seconds': firing_s, 'series': per_series, 'events': all_events[-BACKTEST_MAX_EVENTS:]}


# ---------------------------------------------------------------- wording
def fmt_num(v: float) -> str:
    a = abs(v)
    if a >= 1000:
        return f'{v:,.0f}'
    s = f'{v:.0f}' if a >= 100 else f'{v:.1f}' if a >= 10 else f'{v:.2f}'
    if '.' in s:
        s = s.rstrip('0').rstrip('.')
    return '0' if s in ('-0', '') else s


def fmt_value(v: float, units: str = '') -> str:
    units = (units or '').strip()
    if not units:
        return fmt_num(v)
    return f'{fmt_num(v)}{units}' if units == '%' else f'{fmt_num(v)} {units}'


def fmt_threshold(v: float, units: str = '') -> str:
    s = f'{v:g}'
    units = (units or '').strip()
    return s if not units else (f'{s}{units}' if units == '%' else f'{s} {units}')


def reduce_label(rule: Rule) -> str:
    if rule.reduce == 'latest':
        return ''
    w = int(rule.window)
    span = f'{w // 3600}-hour' if w % 3600 == 0 else f'{w // 60}-min' if w % 60 == 0 else f'{w}-s'
    return f'{span} ' + {'avg': 'average', 'median': 'median', 'min': 'low', 'max': 'high'}[rule.reduce]


def clock(ts: float, now: Optional[float] = None) -> str:
    """'3:10 AM', with the date when it isn't today."""
    lt = time.localtime(ts)
    s = time.strftime('%I:%M %p', lt).lstrip('0')
    if now is not None and time.localtime(now)[:3] != lt[:3]:
        s = time.strftime('%b %d', lt).replace(' 0', ' ') + ', ' + s
    return s


def compose(rule: Rule, sid: str, ev: dict, meta: dict, host: str) -> Notification:
    """The notification for one event of one series."""
    m = meta.get(sid) or {}
    name = m.get('name') or sid
    units = m.get('units') or ''
    now = ev['at']
    kind = ev['kind']
    if rule.op == 'stale':
        if kind == 'firing':
            msg = f'{name}: no data for {human_duration(ev["value"])} (last reading {clock(now - ev["value"], now)}).'
        elif kind == 'reminder':
            msg = f'{name} is still silent: no data for {human_duration(ev["value"])}.'
        else:
            msg = f'{name} is reporting again after {human_duration(ev.get("worst") or 0)} without data.'
    else:
        val = fmt_value(ev['value'], units)
        label = reduce_label(rule)
        shown = f'{val} ({label})' if label else val
        thr = fmt_threshold(rule.value, units)
        if kind == 'firing':
            held = now - (ev.get('breach_since') or now)
            msg = f'{name} is {shown}, {rule.op} {thr}' + (f' for {human_duration(held)}.' if held >= 60 else '.')
        elif kind == 'reminder':
            msg = f'Still {rule.op} {thr}: {name} is {shown}, for {human_duration(now - (ev.get("breach_since") or now))} now.'
        else:
            lasted = now - (ev.get('fired_at') or now)
            worst = ev.get('worst')
            extreme = ''
            if worst is not None:
                extreme = f', peaking at {fmt_value(worst, units)}' if rule.op == 'above' else f', down to {fmt_value(worst, units)}'
            msg = f'Back to normal: {name} is {shown}. It was {rule.op} {thr} for {human_duration(lasted)}{extreme}.'
    if kind == 'resolved':
        priority, severity, title = lower_priority(rule.priority, 'default'), 'ok', f'Resolved: {rule.name}'
    else:
        priority = rule.priority
        severity = 'critical' if rule.priority in ('high', 'urgent') else 'warning'
        title = rule.name if kind == 'firing' else f'Still: {rule.name}'
    return Notification(title=title, message=f'{msg}\n{host}', priority=priority, severity=severity,
                        source='alert', key=f'alert:{rule.id}:{sid}', click_path='/charts#alerts',
                        channels=list(rule.channels) or None)


# ---------------------------------------------------------------- the engine
class AlertEngine:
    """Evaluates every enabled rule each eval_interval against the timeseries
    DB, notifies on events and persists state transitions (notify_state.json)."""

    def __init__(self, svc):
        self.svc = svc
        self._status: Dict[str, Dict[str, dict]] = {}
        self._lock = threading.Lock()
        self.last_eval = None
        self.host = socket.gethostname()

    def status(self) -> Dict[str, Dict[str, dict]]:
        with self._lock:
            return {rid: {sid: dict(s) for sid, s in per.items()} for rid, per in self._status.items()}

    # -------------------------------------------------- one pass
    def evaluate(self, now: Optional[float] = None) -> List[dict]:
        """Evaluate every rule once. Returns the events it raised (for tests)."""
        now = time.time() if now is None else now
        self.apply_renames()
        cfg = self.svc.config.get()
        meta = self.svc.series_meta()
        states = self.svc.state.rule_states()
        new_states = {}
        status = {}
        raised = []
        changed = False
        for entry in cfg['rules']:
            rule = entry['rule']
            if rule is None:
                continue
            sig = rule.signature()
            rs = states.get(rule.id) or {}
            if rs.get('_sig') != sig:
                rs = {'_sig': sig}
                changed = True
            per = {}
            if not rule.enabled:
                if len(rs) > 1:
                    changed = True
                new_states[rule.id] = {'_sig': sig}
                status[rule.id] = {sid: {'state': 'disabled'} for sid in rule.series}
                continue
            keep = {'_sig': sig}
            for sid in rule.series:
                st = rs.get(sid) or {'state': 'ok'}
                if sid not in meta:
                    per[sid] = {'state': 'missing', 'checked': now}
                    keep[sid] = st
                    continue
                try:
                    rows = self.svc.read_series(sid, rule, now)
                except Exception as e:
                    print(f'Alerts: reading {sid} failed: {e}')
                    keep[sid] = st
                    per[sid] = {'state': st.get('state', 'ok'), 'checked': now, 'no_data': True}
                    continue
                value = compute_reading(rule, rows, now)
                new_st, events = step(rule, st, value, now)
                if new_st.get('state') != st.get('state') or events:
                    changed = True
                keep[sid] = new_st
                for ev in events:
                    raised.append({**ev, 'rule': rule.id, 'series': sid})
                    try:
                        self.svc.notify(compose(rule, sid, ev, meta, self.host))
                    except Exception as e:
                        print(f'Alerts: notifying {rule.id}/{sid} failed: {e}')
                # A quiet series that's ok reads "no data"; one mid-alert keeps its state (held)
                shown = 'no_data' if value is None and new_st['state'] == 'ok' else new_st['state']
                per[sid] = {'state': shown, 'value': value, 'no_data': value is None, 'checked': now,
                            'since': new_st.get('since'), 'breach_since': new_st.get('breach_since'),
                            'fired_at': new_st.get('fired_at'), 'last_notified': new_st.get('last_notified')}
            if set(keep) != set(rs):
                changed = True
            new_states[rule.id] = keep
            status[rule.id] = per
        if set(new_states) != set(states):
            changed = True
        if changed:
            self.svc.state.set_rule_states(new_states)
        with self._lock:
            self._status = status
            self.last_eval = now
        return raised

    # -------------------------------------------------- series renames
    def apply_renames(self):
        """Rules follow node renames / merges (Charts → Data), as charts do.

        On the very first run the rename log's current end is recorded
        without applying anything: older renames predate every rule."""
        try:
            seq = self.svc.state.rename_seq()
            log = self.svc.renames_since(seq or 0)
        except Exception as e:
            print(f'Alerts: reading series renames failed: {e}')
            return
        if not log:
            if seq is None:
                self.svc.state.set_rename_seq(0)
            return
        last = max(r['seq'] for r in log)
        if seq is None:
            self.svc.state.set_rename_seq(last)
            return
        mapping = {}
        for r in log:
            for k, v in list(mapping.items()):     # chain A→B then B→C
                if v == r['old_id']:
                    mapping[k] = r['new_id']
            mapping.setdefault(r['old_id'], r['new_id'])

        def remap(raw):
            changed = False
            for rule in raw.get('rules', []):
                series = rule.get('series')
                if isinstance(series, str):
                    series = [series]
                if not isinstance(series, list):
                    continue
                out = []
                for s in series:
                    s2 = mapping.get(s, s)
                    changed |= s2 != s
                    if s2 not in out:
                        out.append(s2)
                rule['series'] = out
            return changed

        self.svc.config.update(remap)
        self.svc.state.remap_series(mapping)
        self.svc.state.set_rename_seq(last)

    # -------------------------------------------------- loop
    def run_forever(self, sleep=time.sleep):
        while True:
            try:
                self.evaluate()
            except Exception as e:
                print(f'Alerts: evaluation failed: {e}')
            try:
                interval = self.svc.config.get()['settings']['eval_interval_s']
            except Exception:
                interval = 30
            sleep(max(5.0, interval))
