"""
Analyses (timeseries/analysis.py) and the first of them, battery life
(timeseries/battery.py), on made-up cells whose real end is known: a cell is a
discharge curve plus a load, so its voltage at any time, and the moment it's
empty, can be worked out exactly. Then the routes on a temp DB.
"""
import random
import time

import pytest

DAY = 86400.0
HOUR = 3600.0
T0 = 1_790_000_000.0


@pytest.fixture
def an(timeseries_pkg):
    from timeseries import analysis
    return analysis


@pytest.fixture
def bat(timeseries_pkg):
    from timeseries import battery
    return battery


class Series:
    """A DB stand-in: {series id: [(time, value)]}, read as means like query_means()."""

    def __init__(self, data):
        self.data = data
        self.reads = 0

    def query_means(self, sid, start, end, width):
        self.reads += 1
        out = {}
        for t, v in self.data.get(sid, []):
            if start <= t <= end:
                out.setdefault(int(t // width), []).append((t, v))
        return [(sum(t for t, _ in b) / len(b), sum(v for _, v in b) / len(b)) for _, b in sorted(out.items())]


def cell(curve, days, start=T0, until=1.0, full=100.0, step=1800, mv=1000, cells=1, seed=1):
    """Readings of a cell drained from `full` % to `until` (share of the way to
    0 %) at a constant load that empties it in `days`: 2 mV steps and a little noise."""
    rng = random.Random(seed)
    out = []
    t = 0.0
    while t <= days * DAY * until:
        v = curve.voltage(full * (1 - t / (days * DAY))) * cells * mv + rng.gauss(0, 0.8 * mv / 1000)
        out.append((start + t, round(v / 2 * 1000 / mv) * 2 * mv / 1000))
        t += step
    return out


def ask(an, data, params=None, sid='a', now=None, units='mV', others=(), kind=None):
    metas = [{'id': s, 'name': s.upper(), 'units': units, 'kind': kind} for s in dict.fromkeys([sid, *others])]
    now = max(t for t, _ in data[sid]) + 60 if now is None and data.get(sid) else now or T0
    ctx = an.Context(Series(data), sid, metas[0], now=now, all_series=lambda: metas)
    return an.analyze(ctx, 'battery', params)


def words(parts):
    return ''.join(p if isinstance(p, str) else '#' for p in parts)


# ------------------------------------------------------------------- curves
def test_curves_rise_with_charge_and_invert(bat):
    for name, c in bat.CURVES.items():
        assert c._v == sorted(set(c._v)) and c._s == sorted(set(c._s)), name
        assert c.points[0][0] == 100 and c.points[-1][0] == 0, name
        for s in range(0, 101, 5):
            assert c.charge(c.voltage(s)) == pytest.approx(s, abs=1e-6), name
        assert c.voltage(0) <= c.empty < c.voltage(50), name


def test_runs_split_at_charges_not_at_noise(bat):
    c = bat.CURVES['liion']
    a = [(t, v / 1000) for t, v in cell(c, 5, until=0.6)]
    b = [(t, v / 1000) for t, v in cell(c, 5, start=a[-1][0] + HOUR, until=0.3, seed=2)]
    runs = bat.split_runs(a + b)
    assert len(runs) == 2
    assert runs[1][0][0] == pytest.approx(b[0][0], abs=6 * HOUR)
    # a slow charge (an hour or two a step) belongs to neither
    climb = [(a[-1][0] + (i + 1) * HOUR, 3.8 + i * 0.03) for i in range(13)]
    b = [(t + 14 * HOUR, v) for t, v in b]
    runs = bat.split_runs(a + climb + b)
    assert runs[0] == a[len(a) - len(runs[0]):] and runs[-1][-1] == b[-1]
    assert runs[-1][0][1] > 4.15 and all(len(r) < 5 for r in runs[1:-1])
    # one wild reading is no charge
    a[100] = (a[100][0], 5.0)
    assert len(bat.split_runs(bat.despike(a))) == 1


# ------------------------------------------------------------- the estimate
@pytest.mark.parametrize('curve,cells', [('liion', 1), ('liion', 3), ('liion-power', 1), ('lipo', 1), ('lead', 6)])
@pytest.mark.parametrize('share', [0.3, 0.6, 0.9])
def test_a_steady_load_is_followed_to_its_end(an, bat, curve, cells, share):
    c = bat.CURVES[curve]
    # "empty" is where the curve says the battery is done, a little above 0 %
    life = 1 - c.charge(c.empty) / 100
    data = {'a': cell(c, 180, until=share * life, cells=cells)}
    r = ask(an, data, {'curve': curve})
    end = T0 + 180 * DAY * life
    d = r['data']
    assert r['state'] == 'ok'
    assert d['empty_at'] == pytest.approx(end, abs=180 * DAY * 0.03)
    assert d['soonest'] < end < d['latest']
    assert d['soonest'] < d['empty_at'] < d['latest']
    assert d['fitted_from'] < T0 + 10 * DAY


def test_volts_and_millivolts_agree(an, bat):
    mv = cell(bat.CURVES['liion'], 60, until=0.5)
    a = ask(an, {'a': mv})
    b = ask(an, {'a': [(t, v / 1000) for t, v in mv]}, units='V')
    assert a['data']['empty_at'] == pytest.approx(b['data']['empty_at'], abs=60)
    assert a['chart']['levels'][0]['value'] == pytest.approx(b['chart']['levels'][0]['value'] * 1000)


def test_the_range_tightens_as_it_drains(an, bat):
    c = bat.CURVES['liion']
    wide = []
    for share in (0.15, 0.4, 0.8):
        d = ask(an, {'a': cell(c, 100, until=share)})['data']
        wide.append(d['latest'] - d['soonest'])
    assert wide[0] > wide[1] > wide[2]


def test_too_early_for_an_end_date_it_says_how_long_at_least(an, bat):
    """A range of a year either way is no answer."""
    c = bat.CURVES['liion']
    early = ask(an, {'a': cell(c, 400, until=0.14)})
    labels = [s['label'] for s in early['stats']]
    assert early['data']['vague'] and 'Lasts at least until' in labels and 'Empty between' not in labels
    assert words(early['headline']).startswith('At least # left, more likely about #')
    assert words(early['summary']).endswith('at least # left')
    end = T0 + 400 * DAY * (1 - c.charge(c.empty) / 100)
    assert early['stats'][1]['value'][0]['date'] < end
    # the drawing doesn't run off into the years either
    d, ch = early['data'], early['chart']
    assert ch['band'][-1][0] <= d['last_reading'] + 1.31 * (d['empty_at'] - d['last_reading']) < d['latest']
    late = ask(an, {'a': cell(c, 400, until=0.5)})
    assert not late['data']['vague'] and late['stats'][1]['label'] == 'Empty between'
    span = [late['data'][k] - late['data']['last_reading'] for k in ('soonest', 'latest')]
    assert span[1] / span[0] < 2.8


def test_a_load_change_starts_the_fit_over(an, bat):
    """New firmware sleeps longer: 20 % gone in 2 days, then 80 % at a twentieth of that rate."""
    c = bat.CURVES['liion']
    fast = cell(c, 10, until=0.2)
    change = fast[-1][0]
    slow = cell(c, 200, start=change, until=0.3, full=80, seed=2)
    # the second cell() empties its 80 % in 200 days
    r = ask(an, {'a': fast + slow[1:]})
    assert r['data']['fitted_from'] == pytest.approx(change, abs=DAY)
    assert r['data']['empty_at'] == pytest.approx(change + 200 * DAY, abs=200 * DAY * 0.06)
    assert any('load last changed' in words(n) for n in r['notes'])


@pytest.mark.parametrize('curve', ['liion', 'liion-power', 'lipo', 'lead'])
def test_a_day_of_heavy_load_is_never_part_of_the_rate(an, bat, curve):
    """A week idling, a day of testing, then the real load, through curves that don't
    fit this cell: the test day once counted into the everyday rate with a poor curve."""
    c = bat.CURVES['liion']
    idle = cell(c, 700, until=0.012)
    test = cell(c, 7, start=idle[-1][0], until=0.12, full=98.8, seed=2)
    since = test[-1][0]
    slow = cell(c, 220, start=since, until=0.16, full=86.9, seed=3)
    if curve == 'lead':         # nothing like it, but in range: a 2 V cell
        idle, test, slow = ([(t, v * 2.122 / 4.2) for t, v in p] for p in (idle, test, slow))
    r = ask(an, {'a': idle + test[1:] + slow[1:]}, {'curve': curve})
    assert r['data']['fitted_from'] == pytest.approx(since, abs=DAY)


def test_time_on_the_charger_is_not_discharge(an, bat):
    c = bat.CURVES['liion']
    held = [(T0 + i * 1800, 4196) for i in range(48 * 12)]          # 12 days plugged in
    out = cell(c, 40, start=held[-1][0], until=0.5)
    r = ask(an, {'a': held + out[1:]})
    assert r['data']['empty_at'] == pytest.approx(out[0][0] + 40 * DAY, abs=40 * DAY * 0.06)


# -------------------------------------------------------- its own curve
def recorded(bat, days_then=7, days_now=150, until=0.35):
    """A cell unlike the default curve: run flat once, recharged, now on a lighter load."""
    c = bat.CURVES['liion-power']
    ran_flat = cell(c, days_then, until=1.0)
    again = ran_flat[-1][0] + 5 * DAY
    return ran_flat, cell(c, days_now, start=again, until=until, seed=3), again


def test_a_battery_that_ran_flat_is_its_own_curve(an, bat):
    flat, now, again = recorded(bat)
    data = {'a': flat + now}
    own = ask(an, data)
    typical = ask(an, data, {'curve': 'liion'})
    end = again + 150 * DAY
    assert own['data']['empty_at'] == pytest.approx(end, abs=150 * DAY * 0.05)
    assert abs(own['data']['empty_at'] - end) < abs(typical['data']['empty_at'] - end)
    assert 'own discharge curve' in words(own['notes'][-1])
    curve = next(f for f in own['fields'] if f['name'] == 'curve')
    mine = [o for o in curve['options'] if o.get('group') == 'Recorded running flat']
    assert [o['value'] for o in mine] == ['a']
    assert mine[0]['dates'][1] == pytest.approx(flat[-1][0], abs=DAY / 2)


def test_another_node_can_borrow_it(an, bat):
    flat, now, again = recorded(bat)
    data = {'b': now, 'a': flat}
    r = ask(an, data, {'curve': 'a'}, sid='b', others=['a'])
    assert r['data']['empty_at'] == pytest.approx(again + 150 * DAY, abs=150 * DAY * 0.06)
    assert r['params']['curve'] == 'a'
    # not from a different pack
    pack = cell(bat.CURVES['lead'], 100, until=0.4, cells=6)
    with pytest.raises(an.AnalysisError, match='different battery'):
        ask(an, {'b': pack, 'a': flat}, {'curve': 'a'}, sid='b', others=['a'])


def test_automatic_borrows_from_the_same_sensor_on_another_node(an, bat):
    flat, now, again = recorded(bat)
    data = {'b': now, 'a': flat}
    end = again + 150 * DAY
    r = ask(an, data, sid='b', others=['a'], kind='battery_voltage')
    assert r['params']['curve'] == 'auto'
    assert r['data']['empty_at'] == pytest.approx(end, abs=150 * DAY * 0.06)
    assert 'recorded from A' in words(r['notes'][-1]) and 'same kind of battery' in words(r['notes'][-1])
    assert r['fields'][0]['options'][0] == {'value': 'auto', 'label': 'Automatic (recorded)'}
    # a typical curve picked over it says there's a closer one
    typical = ask(an, data, {'curve': 'lipo'}, sid='b', others=['a'], kind='battery_voltage')
    assert 'Automatic is closer' in words(typical['notes'][-1]) and 'when A ran flat' in words(typical['notes'][-1])
    # another kind of sensor's voltage isn't assumed to be the same battery
    other = ask(an, data, sid='b', others=['a'])
    assert 'typical' in words(other['notes'][-1]) and other['fields'][0]['options'][0]['label'] == 'Automatic'
    # nor one that has never been near its range
    low = [(t, v * 0.7) for t, v in now]
    assert 'typical' in words(ask(an, {'b': low, 'a': flat}, sid='b', others=['a'], kind='battery_voltage')['notes'][-1])


def test_what_is_not_a_full_run(bat):
    c = bat.CURVES['liion']
    volts = lambda pts: [(t, v / 1000) for t, v in pts]  # noqa: E731
    later = T0 + 400 * DAY
    assert bat.full_discharge(volts(cell(c, 7)), later)
    assert bat.full_discharge([], later) is None
    assert bat.full_discharge(volts(cell(c, 7, until=0.8)), later) is None             # recharged before the end
    run = volts(cell(c, 7))
    assert bat.full_discharge(run, run[-1][0] + 60) is None                            # still running
    assert bat.full_discharge([p for p in run if not 2 < (p[0] - T0) / DAY < 4], later) is None    # a hole
    half = volts(cell(c, 7, full=60))
    assert bat.full_discharge([(T0 - DAY, 4.2), (T0 - DAY + 60, 4.2)] + half, later) is None       # not from full


# ------------------------------------------------------------ no answer yet
def test_says_when_it_cannot_say(an, bat):
    c = bat.CURVES['liion']
    assert ask(an, {'a': []})['state'] == 'waiting'
    assert ask(an, {'a': [(T0, 4000)]})['state'] == 'waiting'
    fresh = ask(an, {'a': cell(c, 100, until=0.001)})
    assert fresh['state'] == 'waiting' and words(fresh['headline']).startswith('Charged #')
    held = ask(an, {'a': [(T0 + i * 1800, 3900) for i in range(480)]})
    assert held['state'] == 'waiting' and 'holding' in words(held['summary'])
    assert 'empty_at' not in held['data']


def test_flat_silent_and_overdue(an, bat):
    c = bat.CURVES['liion']
    assert ask(an, {'a': cell(c, 20)})['tone'] == 'bad'
    data = {'a': cell(c, 20, until=0.7)}
    last = data['a'][-1][0]
    quiet = ask(an, data, now=last + 2 * DAY)
    assert any('last reading' in words(n) for n in quiet['notes'])
    due = ask(an, data, now=last + 30 * DAY)
    assert words(due['headline']).startswith('Should be empty by now') and due['tone'] == 'bad'
    soon = ask(an, {'a': cell(c, 60, until=0.82)})
    assert soon['tone'] == 'warn'


def test_settings(an, bat):
    data = {'a': cell(bat.CURVES['liion'], 100, until=0.5)}
    base = ask(an, data)
    high = ask(an, data, {'empty': 3600})
    assert high['data']['empty_at'] < base['data']['empty_at'] - 20 * DAY
    assert high['chart']['levels'][0]['value'] == 3600
    assert high['chart']['forecast'][-1][1] == 3600
    assert base['placeholders']['empty'] == '3000'
    week = ask(an, data, {'window': '7'})
    assert week['data']['fitted_from'] > data['a'][-1][0] - 7.1 * DAY
    for bad in (9000, -1, 'lots', True, float('nan')):
        with pytest.raises(an.AnalysisError) as e:
            ask(an, data, {'empty': bad})
        assert e.value.field == 'empty'
    # a choice that's gone (its recording was cleared) is the default again
    assert ask(an, data, {'curve': 'cleared_series', 'junk': 1})['params'] == {'curve': 'auto', 'window': 'auto', 'empty': None}


def test_the_chart_joins_up(an, bat):
    r = ask(an, {'a': cell(bat.CURVES['liion'], 100, until=0.5)})
    ch = r['chart']
    assert ch['fit'][-1][0] == ch['forecast'][0][0] == ch['band'][0][0]
    assert ch['forecast'][0][1] == pytest.approx(ch['history'][-1][1], abs=4)
    assert [p[1] for p in ch['forecast']] == sorted((p[1] for p in ch['forecast']), reverse=True)
    assert all(lo <= hi for _, lo, hi in ch['band'])
    assert len(ch['history']) <= 301


# ---------------------------------------------------------- the framework
def test_an_analysis_is_one_class(an, monkeypatch):
    monkeypatch.setattr(an, 'REGISTRY', dict(an.REGISTRY))

    @an.register
    class Latest(an.Analysis):
        type = 'latest'
        label = 'Latest'
        fields = [an.Field('n', 'Points', 'number', default=3, min=1, max=9),
                  an.Field('how', 'How', default='a', options=[{'value': 'a', 'label': 'A'}, {'value': 'b', 'label': 'B'}])]

        def run(self, ctx, params):
            return {'headline': [f'{ctx.means(60)[-1][1]:g} {ctx.units}, {params["n"]:g}{params["how"]}']}

    ctx = an.Context(Series({'a': [(T0, 70), (T0 + 60, 72)]}), 'a', {'name': 'A', 'units': '°F'}, now=T0 + 90)
    r = an.analyze(ctx, 'latest', {'n': '5', 'how': 'zzz'})
    assert r['headline'] == ['72 °F, 5a']
    assert (r['label'], r['units'], r['series_id'], r['state']) == ('Latest', '°F', 'a', 'ok')
    with pytest.raises(an.AnalysisError, match='between 1 and 9'):
        an.analyze(ctx, 'latest', {'n': 10})
    with pytest.raises(an.AnalysisError, match='needs a voltage .* A is in °F'):
        an.analyze(ctx, 'battery', {})


# ---------------------------------------------------------------- the DB, the routes
def fill(db, sid, points, units='mV'):
    db.register_external_timeseries(sid, sid.title(), units)
    db.insert_datapoints_batch([{'timeseries_id': sid, 'value': v, 'timestamp': t} for t, v in points])


@pytest.fixture
def env(timeseries_env, bat):
    client, db = timeseries_env
    from timeseries import analysis_routes
    analysis_routes.invalidate()
    now = time.time()
    fill(db, 'cell_mv', cell(bat.CURVES['liion'], 60, start=now - 30 * DAY, until=0.4999))
    fill(db, 'shed_temp', [(now - i * 600, 50) for i in range(20)], '°F')
    yield client, db
    analysis_routes.invalidate()


def post(client, *items, **kw):
    return client.post('/api/timeseries/analyze', json={'items': list(items)}, **kw)


def test_query_means(timeseries_env):
    _, db = timeseries_env
    fill(db, 's', [(3600 + i * 60, i) for i in range(180)] + [(20000, None)])
    assert db.query_means('s', 0, 1e6, 3600) == [(3600 + 29.5 * 60, 29.5), (7200 + 29.5 * 60, 89.5), (10800 + 29.5 * 60, 149.5)]
    assert db.query_means('s', 7200, 10700, 3600)[0][1] == 89.0
    assert db.query_means('nope', 0, 1e6, 3600) == []


def test_routes_answer_in_order(env):
    client, _ = env
    kinds = client.get('/api/timeseries/analyses').get_json()['analyses']
    assert [k['type'] for k in kinds] == ['battery', 'weather'] and kinds[0]['units'] == ['mV', 'V']
    assert kinds[1]['units'] == ['°F', '°C', 'F', 'C']
    r = post(client, {'type': 'battery', 'series_id': 'cell_mv'}, {'type': 'battery', 'series_id': 'gone'},
             {'type': 'battery', 'series_id': 'shed_temp'}, {'type': 'nope', 'series_id': 'cell_mv'},
             {'type': 'battery', 'series_id': 'cell_mv', 'params': {'empty': 9000}}, 'junk',
             {'type': ['x'], 'series_id': 'cell_mv', 'params': ['x']})
    assert r.status_code == 200
    ok, gone, temp, nope, high, junk, odd = r.get_json()['results']
    assert ok['data']['empty_at'] == pytest.approx(time.time() + 29 * DAY, abs=3 * DAY)
    assert gone['error'] == 'Series not found'
    assert 'needs a voltage' in temp['error'] and nope['error'] == 'No such analysis'
    assert high['field'] == 'empty' and junk['error'] and odd['error'] == 'No such analysis'


def test_routes_hand_an_analysis_its_series_alerts(env, notify_env, monkeypatch):
    """An analysis has no thresholds of its own: the series' enabled above/below
    alert rules are its lines, and a changed alert is a new question."""
    import json as _json
    import os
    from timeseries import analysis as an

    runs = []

    class Echo(an.Analysis):
        type = 'echo'
        label = 'Echo'
        units = None

        def run(self, ctx, params):
            runs.append(ctx.alerts)
            return {'data': {'alerts': ctx.alerts}}

    monkeypatch.setitem(an.REGISTRY, 'echo', Echo)
    client, _ = env
    path = notify_env.path / 'notifications.json'

    def rules(*items):
        path.write_text(_json.dumps({'rules': list(items)}))
        st = path.stat()
        os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + len(runs) * 10**9 + 10**9))

    cold = {'id': 'cold', 'name': 'Shed cold', 'series': ['shed_temp', 'cell_mv'], 'condition': {'op': 'below', 'value': 38}}
    rules(cold,
          {'id': 'hot', 'name': 'Shed hot', 'series': ['shed_temp'], 'condition': {'op': 'above', 'value': 90}},
          {'id': 'off', 'name': 'Off', 'enabled': False, 'series': ['shed_temp'], 'condition': {'op': 'below', 'value': 10}},
          {'id': 'quiet', 'name': 'Quiet', 'series': ['shed_temp'], 'condition': {'op': 'stale', 'after': '30m'}},
          {'id': 'other', 'name': 'Other', 'series': ['cell_mv'], 'condition': {'op': 'below', 'value': 3300}})
    got = post(client, {'type': 'echo', 'series_id': 'shed_temp'}).get_json()['results'][0]
    assert got['data']['alerts'] == [{'op': 'above', 'value': 90.0, 'name': 'Shed hot'},
                                     {'op': 'below', 'value': 38.0, 'name': 'Shed cold'}]
    post(client, {'type': 'echo', 'series_id': 'shed_temp'})
    assert len(runs) == 1                                       # the same question: answered from the cache
    rules(dict(cold, condition={'op': 'below', 'value': 36}))
    got = post(client, {'type': 'echo', 'series_id': 'shed_temp'}).get_json()['results'][0]
    assert len(runs) == 2 and got['data']['alerts'] == [{'op': 'below', 'value': 36.0, 'name': 'Shed cold'}]


def test_a_series_kind_is_its_id_without_the_node(env):
    _, db = env
    from timeseries import analysis_routes as ar
    db.register_external_timeseries('shop_battery_voltage', 'Shop V', 'mV', node='Shop', node_id='ab01-4')
    kinds = {s['id']: s['kind'] for s in ar._stored_series()}
    assert kinds['shop_battery_voltage'] == 'battery_voltage' and kinds['cell_mv'] is None


def test_routes_refuse_nonsense(env):
    client, _ = env
    for body in (None, [], {}, {'items': []}, {'items': 'x'}, {'items': [{}] * 33}):
        assert client.post('/api/timeseries/analyze', json=body).status_code == 400
    r = post(client, {'type': 'battery', 'series_id': 'cell_mv'}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403


def test_answers_are_shared_until_the_data_changes(env, monkeypatch):
    client, db = env
    from timeseries import data_routes
    reads = []
    real = db.query_means
    monkeypatch.setattr(db, 'query_means', lambda *a, **k: reads.append(a) or real(*a, **k))
    item = {'type': 'battery', 'series_id': 'cell_mv'}
    first = post(client, item).get_json()
    n = len(reads)
    assert n and post(client, item).get_json() == first and len(reads) == n
    post(client, dict(item, params={'window': '7'}))
    assert len(reads) > n               # other settings, another answer
    n = len(reads)
    data_routes._data_changed()         # what a rename / clear / prune calls when it's done
    post(client, item)
    assert len(reads) > n


def test_a_formula_series_has_a_battery_life_too(env):
    client, _ = env
    made = client.post('/api/timeseries/derived', json={'name': 'Cell volts', 'units': 'V', 'expr': 'A / 1000',
                                                       'inputs': {'A': 'cell_mv'}}).get_json()['series']
    a, b = post(client, {'type': 'battery', 'series_id': 'cell_mv'},
                {'type': 'battery', 'series_id': made['id']}).get_json()['results']
    assert b['data']['empty_at'] == pytest.approx(a['data']['empty_at'], abs=DAY)
