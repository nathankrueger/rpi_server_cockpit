"""
Threshold alerts (notify/alerts.py): the duration syntax, rule validation,
the readings rules compare (latest / avg / median / min / max / stale), the
state machine's timelines (hold, repeat, notify_resolved, clear_hold,
hysteresis, no data), the backtest replaying the same machine, the wording,
and the engine against a real temp TimeseriesDB: notifying, persisting across
a restart without firing twice, following series renames.
"""
import json

import pytest

from notify.alerts import (LATEST_MAX_AGE_S, RuleError, backtest, compile_rule, compose, compute_reading,
                           simulate, step)
from notify.model import DurationError, format_duration, human_duration, parse_duration

T0 = 1_800_000_000.0


def rule(**kw):
    raw = {'id': 'r1', 'series': ['s1'], 'condition': {'op': 'below', 'value': 34}}
    raw.update(kw)
    return compile_rule(raw)[1]


# ------------------------------------------------------------------ durations
@pytest.mark.parametrize('text,seconds', [('10m', 600), (600, 600), ('600', 600), ('1h30m', 5400), ('1h 30m', 5400),
                                          ('0', 0), (0, 0), ('90s', 90), ('1d', 86400), ('2.5m', 150), ('1H', 3600)])
def test_parse_duration_accepts(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize('text', ['-5m', '10x', '', '   ', True, False, None, 'm', '1h-5m', [], float('inf'), -1])
def test_parse_duration_rejects(text):
    with pytest.raises(DurationError):
        parse_duration(text, field_name='hold')


def test_format_and_human_durations():
    assert [format_duration(s) for s in (0, 59, 600, 5400, 86400, 90061)] == ['0', '59s', '10m', '1h30m', '1d', '1d1h1m1s']
    assert [human_duration(s) for s in (42, 600, 4200, 7200, 273600)] == ['42 s', '10 min', '1h 10m', '2h', '3d 4h']


# ------------------------------------------------------------------ validation
def test_compile_rule_defaults_and_canonical_form():
    clean, r = compile_rule({'id': 'garage-freeze', 'series': 'garage_temp', 'condition': {'op': 'below', 'value': 34},
                             'smooth': {'reduce': 'avg', 'window': 300}, 'hold': '600', 'repeat': '1h', 'extra': 1})
    assert clean == {'id': 'garage-freeze', 'name': 'garage_temp below 34', 'enabled': True, 'series': ['garage_temp'],
                     'condition': {'op': 'below', 'value': 34}, 'smooth': {'reduce': 'avg', 'window': '5m'},
                     'hold': '10m', 'repeat': '1h', 'notify_resolved': True, 'hysteresis': 0, 'clear_hold': '0',
                     'priority': 'default', 'channels': []}
    assert (r.window, r.hold, r.repeat, r.clear_hold, r.series) == (300, 600, 3600, 0, ('garage_temp',))
    # what was stored compiles to the same rule
    assert compile_rule(clean)[1] == r


def test_compile_stale_rule_drops_threshold_fields():
    clean, r = compile_rule({'id': 'gw', 'series': ['a', 'b', 'a'], 'condition': {'op': 'stale', 'after': '30m'},
                             'smooth': {'reduce': 'avg', 'window': '5m'}, 'hysteresis': 3})
    assert r.series == ('a', 'b') and r.value == 1800 and r.reduce == 'latest' and r.hysteresis == 0
    assert 'smooth' not in clean and 'hysteresis' not in clean and clean['condition'] == {'op': 'stale', 'after': '30m'}


@pytest.mark.parametrize('patch,message', [
    ({'id': 'Bad Id'}, 'id must'),
    ({'series': []}, 'series'),
    ({'series': [3]}, 'series'),
    ({'condition': {'op': 'between', 'value': 3}}, 'condition.op'),
    ({'condition': {'op': 'above'}}, 'condition.value is required'),
    ({'condition': {'op': 'above', 'value': 'hot'}}, 'condition.value must be a number'),
    ({'condition': {'op': 'above', 'value': True}}, 'condition.value must be a number'),
    ({'condition': {'op': 'stale', 'after': '10s'}}, 'condition.after must be at least 1m'),
    ({'smooth': {'reduce': 'mean'}}, 'smooth.reduce'),
    ({'smooth': {'reduce': 'avg'}}, 'smooth.window'),
    ({'smooth': {'reduce': 'avg', 'window': '2d'}}, 'smooth.window must be at most 1d'),
    ({'hold': 'soon'}, 'hold'),
    ({'repeat': '30s'}, 'repeat must be at least 1m'),
    ({'hysteresis': -1}, 'hysteresis'),
    ({'priority': 'loud'}, 'priority'),
    ({'channels': 'phone'}, 'channels'),
    ({'notify_resolved': 'yes'}, 'notify_resolved'),
    ({'name': 'x' * 81}, 'name'),
])
def test_compile_rule_errors_name_the_field(patch, message):
    raw = {'id': 'r1', 'series': ['s1'], 'condition': {'op': 'below', 'value': 34}}
    raw.update(patch)
    with pytest.raises(RuleError, match=message):
        compile_rule(raw)


# ------------------------------------------------------------------ readings
def test_latest_reading_skips_nulls_and_goes_stale():
    r = rule()
    rows = [(T0 - 120, 30.0), (T0 - 60, 31.0), (T0 - 30, None)]
    assert compute_reading(r, rows, T0) == 31.0
    assert compute_reading(r, [(T0 - LATEST_MAX_AGE_S - 1, 30.0)], T0) is None
    assert compute_reading(r, [], T0) is None


@pytest.mark.parametrize('reduce,expected', [('avg', 4.0), ('median', 2.5), ('min', 1.0), ('max', 10.0)])
def test_window_reducers_use_only_the_window(reduce, expected):
    r = rule(smooth={'reduce': reduce, 'window': '5m'})
    rows = [(T0 - 400, 100.0), (T0 - 240, 1.0), (T0 - 180, 3.0), (T0 - 120, None), (T0 - 60, 10.0), (T0 - 1, 2.0)]
    assert compute_reading(r, rows, T0) == expected
    assert compute_reading(r, [(T0 - 400, 100.0)], T0) is None


def test_stale_reading_is_the_age_of_the_newest_sample():
    r = rule(condition={'op': 'stale', 'after': '30m'})
    assert compute_reading(r, [{'timestamp': T0 - 2000, 'value': 1}], T0) == 2000
    assert compute_reading(r, [], T0) is None


# ------------------------------------------------------------------ the state machine
def run(r, values, start=T0, step_s=60, st=None):
    """Feed one value per minute; returns (final state, [(minute, kind)])."""
    st = st or {'state': 'ok'}
    events = []
    for i, v in enumerate(values):
        st, evs = step(r, st, v, start + i * step_s)
        events += [(i, e['kind']) for e in evs]
    return st, events


def test_hold_must_be_met_before_firing():
    r = rule(hold='5m')
    st, ev = run(r, [33] * 5)
    assert st['state'] == 'pending' and ev == []
    st, ev = run(r, [33] * 6)
    assert st['state'] == 'firing' and ev == [(5, 'firing')]


def test_pending_is_cancelled_by_a_recovery():
    st, ev = run(rule(hold='5m'), [33, 33, 33, 35, 33, 33, 33, 33, 33, 33])
    assert ev == [(9, 'firing')]      # the clock restarted at minute 4


def test_zero_hold_fires_at_once_and_repeat_reminds():
    st, ev = run(rule(repeat='10m'), [33] * 25)
    assert ev == [(0, 'firing'), (10, 'reminder'), (20, 'reminder')]


def test_no_repeat_means_one_notification():
    st, ev = run(rule(), [33] * 100)
    assert ev == [(0, 'firing')]


def test_resolved_notification_is_optional():
    assert run(rule(), [33, 33, 35])[1] == [(0, 'firing'), (2, 'resolved')]
    st, ev = run(rule(notify_resolved=False), [33, 33, 35])
    assert ev == [(0, 'firing')] and st['state'] == 'ok'


def test_hysteresis_keeps_a_hovering_value_from_flapping():
    r = rule(condition={'op': 'above', 'value': 80}, hysteresis=5)
    st, ev = run(r, [81, 79, 82, 76, 80, 75])
    assert ev == [(0, 'firing'), (5, 'resolved')]
    # without it, every dip below 80 resolves
    st, ev = run(rule(condition={'op': 'above', 'value': 80}), [81, 79, 82, 76])
    assert ev == [(0, 'firing'), (1, 'resolved'), (2, 'firing'), (3, 'resolved')]


def test_clear_hold_returns_to_firing_quietly():
    r = rule(clear_hold='3m')
    st, ev = run(r, [33, 35, 35, 33, 35, 35, 35, 35])
    assert ev == [(0, 'firing'), (7, 'resolved')]   # minute 3 went back to firing without a word


def test_no_data_holds_the_state_and_pauses_reminders():
    r = rule(repeat='5m')
    st, ev = run(r, [33] + [None] * 20)
    assert st['state'] == 'firing' and ev == [(0, 'firing')]
    st, ev = run(r, [None, None], st={'state': 'pending', 'breach_since': T0 - 600, 'since': T0 - 600})
    assert st['state'] == 'pending' and ev == []


def test_stale_fires_on_silence_and_resolves_when_data_returns():
    r = rule(condition={'op': 'stale', 'after': '30m'}, hold='5m')
    ages = [600, 1200, 1900, 2000, 2100, 2200, 2300, 2400, 10]
    st, ev = run(r, ages)
    assert ev == [(7, 'firing'), (8, 'resolved')]


def test_step_does_not_mutate_its_input():
    st = {'state': 'ok'}
    step(rule(), st, 33, T0)
    assert st == {'state': 'ok'}


# ------------------------------------------------------------------ backtest
def test_simulate_matches_stepping_by_hand():
    r = rule(smooth={'reduce': 'avg', 'window': '3m'}, hold='2m', repeat='5m', clear_hold='2m')
    rows = [(T0 + i * 60, v) for i, v in enumerate([40, 39, 33, 32, 31, 30, 30, 30, 30, 30, 30, 36, 38, 40, 40, 40, 40])]
    events, intervals = simulate(r, rows, T0, T0 + 16 * 60)
    by_hand = []
    st = {'state': 'ok'}
    for i in range(17):
        t = T0 + i * 60
        st, evs = step(r, st, compute_reading(r, [x for x in rows if x[0] <= t], t), t)
        by_hand += evs
    assert [(e['kind'], e['at']) for e in events] == [(e['kind'], e['at']) for e in by_hand]
    assert [e['kind'] for e in events] == ['firing', 'reminder', 'resolved']
    assert len(intervals) == 1 and intervals[0][1] is not None


def test_backtest_counts_and_firing_time():
    r = rule(series=['s1', 's2'], condition={'op': 'above', 'value': 10})
    hot = [(T0 + i * 60, 20.0 if 10 <= i < 40 else 0.0) for i in range(120)]
    cold = [(T0 + i * 60, 0.0) for i in range(120)]
    out = backtest(r, {'s1': hot, 's2': cold}, T0, T0 + 119 * 60)
    assert out['counts'] == {'firing': 1, 'reminder': 0, 'resolved': 1}
    assert out['notifications'] == 2
    assert out['firing_seconds'] == 30 * 60
    assert out['series']['s1']['intervals'] == [[T0 + 600, T0 + 2400]]
    assert out['series']['s2']['intervals'] == []
    assert [e['series'] for e in out['events']] == ['s1', 's1']


def test_backtest_open_interval_counts_to_the_end():
    r = rule(condition={'op': 'stale', 'after': '10m'})
    out = backtest(r, {'s1': [(T0 - 60, 1.0)]}, T0, T0 + 3600)
    assert out['counts']['firing'] == 1
    assert out['series']['s1']['intervals'][0][1] is None
    assert out['firing_seconds'] == 3000      # stale from the first tick past 10 min of silence


# ------------------------------------------------------------------ wording
META = {'s1': {'name': 'Garage Temperature', 'units': '°F'}}


def test_messages_say_what_happened():
    r = rule(name='Garage freezing', smooth={'reduce': 'avg', 'window': '5m'}, hold='10m', priority='high')
    fired = compose(r, 's1', {'kind': 'firing', 'at': T0, 'value': 33.12, 'breach_since': T0 - 600}, META, 'manserv')
    assert fired.title == 'Garage freezing'
    assert fired.message == 'Garage Temperature is 33.1 °F (5-min average), below 34 °F for 10 min.\nmanserv'
    assert (fired.priority, fired.severity, fired.key, fired.channels) == ('high', 'critical', 'alert:r1:s1', None)
    back = compose(r, 's1', {'kind': 'resolved', 'at': T0 + 7500, 'value': 36.2, 'fired_at': T0, 'worst': 31.2}, META, 'manserv')
    assert back.title == 'Resolved: Garage freezing'
    assert back.message.startswith('Back to normal: Garage Temperature is 36.2 °F (5-min average). It was below 34 °F for 2h 05m, down to 31.2 °F.')
    assert (back.priority, back.severity) == ('default', 'ok')
    rem = compose(r, 's1', {'kind': 'reminder', 'at': T0 + 4200, 'value': 31.8, 'breach_since': T0}, META, 'h')
    assert rem.message.startswith('Still below 34 °F: Garage Temperature is 31.8 °F (5-min average), for 1h 10m now.')


def test_stale_messages():
    r = rule(name='Gateway silent', condition={'op': 'stale', 'after': '30m'}, channels=['phone'])
    fired = compose(r, 's1', {'kind': 'firing', 'at': T0, 'value': 1920}, META, 'h')
    assert fired.message.startswith('Garage Temperature: no data for 32 min (last reading ')
    assert fired.channels == ['phone'] and fired.severity == 'warning'
    back = compose(r, 's1', {'kind': 'resolved', 'at': T0, 'value': 5, 'worst': 11400}, META, 'h')
    assert back.message.startswith('Garage Temperature is reporting again after 3h 10m without data.')


# ------------------------------------------------------------------ the engine
def put_config(svc, **raw):
    svc.config.update(lambda r: r.update(raw))


FAKE = {'id': 'phone', 'type': 'fake', 'name': 'Phone', 'target': 'x'}


def ingest(db, sid, points):
    db.register_external_timeseries(sid, 'Garage Temperature', '°F', 'Sensors', [], '')
    db.insert_datapoints_batch([{'timeseries_id': sid, 'timestamp': t, 'value': v} for t, v in points])


def test_engine_notifies_delivers_and_survives_a_restart(notify_env):
    svc, db = notify_env.svc, notify_env.db
    put_config(svc, channels=[FAKE], rules=[{'id': 'freeze', 'name': 'Garage freezing', 'series': ['garage'],
                                              'condition': {'op': 'below', 'value': 34}, 'hold': '2m'}])
    ingest(db, 'garage', [(T0 + i * 60, 33.0) for i in range(10)])
    assert svc.engine.evaluate(T0 + 60) == []
    assert svc.rules_view()[0]['state'] == 'pending'
    raised = svc.engine.evaluate(T0 + 180)
    assert [(e['kind'], e['rule'], e['series']) for e in raised] == [('firing', 'freeze', 'garage')]
    svc.dispatcher.process_due(T0 + 181)
    (cfg, n, link), = notify_env.fake.sent
    assert cfg['id'] == 'phone' and n.title == 'Garage freezing' and link is None
    assert svc.state.history()[-1]['status'] == 'delivered'
    view = svc.rules_view()[0]
    assert view['state'] == 'firing' and view['status']['garage']['value'] == 33.0

    # A new process over the same files: still firing, nothing sent twice
    from notify.core import NotifyService
    again = NotifyService(svc.config.path, svc.state.path, db=lambda: db, builtin_meta=lambda: [],
                          renames=lambda seq: [], sending_enabled=True)
    assert again.engine.evaluate(T0 + 240) == []
    assert again.rules_view()[0]['state'] == 'firing'


def test_engine_marks_missing_series_and_skips_disabled_and_broken_rules(notify_env):
    svc = notify_env.svc
    put_config(svc, rules=[
        {'id': 'ghost', 'series': ['nope'], 'condition': {'op': 'above', 'value': 1}},
        {'id': 'off', 'enabled': False, 'series': ['cpu_temp'], 'condition': {'op': 'above', 'value': -100}},
        {'id': 'broken', 'series': ['cpu_temp'], 'condition': {'op': 'sideways'}},
    ])
    notify_env.db.insert_datapoint('cpu_temp', 150, T0)
    assert svc.engine.evaluate(T0 + 1) == []
    states = {r['id']: (r['state'], r['error']) for r in svc.rules_view()}
    assert states['ghost'] == ('missing', None)
    assert states['off'] == ('disabled', None)
    assert states['broken'][0] == 'error' and 'condition.op' in states['broken'][1]


def test_editing_a_condition_resets_the_state(notify_env):
    svc = notify_env.svc
    put_config(svc, rules=[{'id': 'hot', 'series': ['cpu_temp'], 'condition': {'op': 'above', 'value': 100}}])
    notify_env.db.insert_datapoints_batch([{'timeseries_id': 'cpu_temp', 'timestamp': T0 + i * 60, 'value': 150} for i in range(5)])
    assert [e['kind'] for e in svc.engine.evaluate(T0 + 60)] == ['firing']
    put_config(svc, rules=[{'id': 'hot', 'series': ['cpu_temp'], 'condition': {'op': 'above', 'value': 120}}])
    assert [e['kind'] for e in svc.engine.evaluate(T0 + 120)] == ['firing']   # a new rule, judged afresh
    # a change that isn't part of the condition (the name) keeps it
    put_config(svc, rules=[{'id': 'hot', 'name': 'Hot', 'series': ['cpu_temp'], 'condition': {'op': 'above', 'value': 120}}])
    assert svc.engine.evaluate(T0 + 180) == []


def test_rules_follow_series_renames(notify_env):
    svc = notify_env.svc
    notify_env.renames.append({'seq': 1, 'old_id': 'ancient', 'new_id': 'garage'})
    put_config(svc, rules=[{'id': 'freeze', 'series': ['ancient'], 'condition': {'op': 'below', 'value': 34}}])
    svc.engine.evaluate(T0)
    # the first run only records where the log ends: that rename predates the rule
    assert svc.state.rename_seq() == 1
    assert svc.config.get()['rules'][0]['rule'].series == ('ancient',)

    put_config(svc, rules=[{'id': 'freeze', 'series': ['ab01_4_temp', 'shop_temp'], 'condition': {'op': 'below', 'value': 34}}])
    notify_env.renames += [{'seq': 2, 'old_id': 'ab01_4_temp', 'new_id': 'tmp_temp'},
                           {'seq': 3, 'old_id': 'tmp_temp', 'new_id': 'shop_temp'}]
    svc.engine.evaluate(T0 + 60)
    assert svc.config.get()['rules'][0]['rule'].series == ('shop_temp',)   # chained and deduplicated
    assert svc.state.rename_seq() == 3
    on_disk = json.loads((notify_env.path / 'notifications.json').read_text())
    assert on_disk['rules'][0]['series'] == ['shop_temp']


def test_hand_edits_apply_and_bad_json_is_reported_not_overwritten(notify_env):
    svc = notify_env.svc
    path = notify_env.path / 'notifications.json'
    path.write_text(json.dumps({'rules': [{'id': 'hot', 'series': ['cpu_temp'], 'condition': {'op': 'above', 'value': 1}}]}))
    assert [r['id'] for r in svc.rules_view()] == ['hot']
    path.write_text('{"rules": [')
    cfg = svc.config.get()
    assert cfg['errors'] and 'not valid JSON' in cfg['errors'][0]
    assert [r['id'] for r in svc.rules_view()] == ['hot']      # the last good config keeps running
    from notify.store import StoreError
    with pytest.raises(StoreError, match='Fix or remove the file first'):
        svc.config.update(lambda raw: raw.setdefault('rules', []).append({}))
    assert path.read_text() == '{"rules": ['


def test_preview_reads_now_and_replays_history_without_writing(notify_env):
    svc, db = notify_env.svc, notify_env.db
    import time
    now = time.time()
    ingest(db, 'garage', [(now - 3 * 86400 + i * 600, 30.0 if (i // 36) % 2 else 40.0) for i in range(432)])
    out = svc.preview({'series': ['garage'], 'condition': {'op': 'below', 'value': 34}, 'hold': '30m'}, days=2, now=now)
    assert out['valid'] and out['current']['garage']['value'] in (30.0, 40.0)
    assert out['backtest']['counts']['firing'] >= 4
    assert svc.preview({'series': ['garage'], 'condition': {'op': 'nope'}})['valid'] is False
    assert svc.preview({'series': ['nope'], 'condition': {'op': 'above', 'value': 1}})['current'] == {'nope': {'missing': True}}
    assert not (notify_env.path / 'notifications.json').exists()
    assert not (notify_env.path / 'notify_state.json').exists()
