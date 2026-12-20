"""
Formula series (timeseries/derived.py): the formula language and its safety,
time alignment of inputs on different schedules, every DB read a formula
series goes through (range, latest, before, min/max), the routes (create,
edit, delete, preview, listed with the other series, read by id), node
renames remapping inputs, and alert rules on a formula series.
"""
import math

import pytest

from timeseries import derived
from timeseries.derived import FormulaError, compile_formula, evaluate, units_hint


def ev(expr, **env):
    fn, used = compile_formula(expr, env.keys())
    return derived.evaluate_point(fn, env)


# ------------------------------------------------------------------ formulas
@pytest.mark.parametrize('expr, env, want', [
    ('A - B', dict(A=70.0, B=20.0), 50.0),
    ('A − B', dict(A=70.0, B=20.0), 50.0),           # the minus sign people paste
    ('(A + B) / 2', dict(A=70.0, B=20.0), 45.0),
    ('A × 2 ÷ 4', dict(A=10.0), 5.0),
    ('A ^ 2', dict(A=3.0), 9.0),                      # ^ is a power, not xor
    ('A ** 0.5', dict(A=16.0), 4.0),
    ('(A - 32) * 5/9', dict(A=212.0), 100.0),
    ('-A + 1', dict(A=3.0), -2.0),
    ('abs(A - B)', dict(A=1.0, B=4.0), 3.0),
    ('max(A, B, 5)', dict(A=1.0, B=4.0), 5.0),
    ('min(A, B)', dict(A=1.0, B=4.0), 1.0),
    ('avg(A, B)', dict(A=1.0, B=4.0), 2.5),
    ('round(A, 1)', dict(A=1.26), 1.3),
    ('clamp(A, 0, 10)', dict(A=12.0), 10.0),
    ('sqrt(A)', dict(A=9.0), 3.0),
    ('log10(A)', dict(A=1000.0), 3.0),
    ('log(A, 2)', dict(A=8.0), 3.0),
    ('a - b', dict(A=5.0, B=2.0), 3.0),               # lowercase letters are the inputs
    ('A * pi', dict(A=2.0), 2 * math.pi),
])
def test_formulas_compute(expr, env, want):
    assert ev(expr, **env) == pytest.approx(want)


@pytest.mark.parametrize('expr, env', [
    ('A / B', dict(A=1.0, B=0.0)),     # division by zero
    ('sqrt(A)', dict(A=-1.0)),         # math domain
    ('log(A)', dict(A=0.0)),
    ('A ** 0.5', dict(A=-8.0)),        # a complex result
    ('A ** 4000', dict(A=10.0)),       # overflow
    ('exp(A)', dict(A=1e6)),
])
def test_points_without_an_answer_are_left_out(expr, env):
    assert ev(expr, **env) is None


@pytest.mark.parametrize('expr, message', [
    ('', 'Enter a formula'),
    ('A -', 'isn’t a formula'),
    ('__import__("os").system("x")', 'Unknown function'),
    ('A.real', 'Only numbers'),
    ('open("/etc/passwd")', 'Unknown function'),
    ('[A for A in (1,)]', 'Only numbers'),
    ('lambda: 1', 'Only numbers'),
    ('A if B else 1', 'if … else'),
    ('A > B', 'Comparisons'),
    ('"x" + A', 'Only numbers'),
    ('True + A', 'Only numbers'),
    ('C - A', 'C isn’t one of the inputs'),
    ('x + A', 'Unknown name “x”'),
    ('sqrt + A', 'sqrt is a function'),
    ('max(A)', 'max() takes 2 or more values'),
    ('round(A, 1, 2)', 'round() takes 1–2 values'),
    ('abs(x=A)', 'no name=value'),
    ('A // 2', '//'),
    ('2 + 3', 'at least one input'),
    ('A' + ' + A' * 200, 'at most 300 characters'),
])
def test_bad_formulas_explain_themselves(expr, message):
    with pytest.raises(FormulaError) as e:
        compile_formula(expr, 'AB')
    assert message in str(e.value)


def test_used_inputs_in_order_of_first_use():
    _fn, used = compile_formula('B - A + B', 'AB')
    assert used == ['B', 'A']


@pytest.mark.parametrize('expr, units, want', [
    ('A - B', {'A': '°F', 'B': '°F'}, '°F'),
    ('A - 32', {'A': '°F'}, '°F'),
    ('(A + B) / 2', {'A': '°F', 'B': '°F'}, '°F'),
    ('abs(A - B)', {'A': '°F', 'B': '°F'}, '°F'),
    ('A * 1.8 + 32', {'A': '°C'}, '°C'),     # a guess: a constant factor keeps units
    ('A / B', {'A': 'W', 'B': 'W'}, ''),
    ('A / B', {'A': 'W', 'B': 'V'}, ''),
    ('A - B', {'A': '°F', 'B': '%'}, ''),
    ('A * B', {'A': 'V', 'B': 'A'}, ''),
    ('sqrt(A)', {'A': 'm'}, ''),
])
def test_units_hint(expr, units, want):
    assert units_hint(expr, units) == want


# ------------------------------------------------------------------ alignment
def _fn(expr, letters='AB'):
    return compile_formula(expr, letters)[0]


def test_inputs_on_different_schedules_are_interpolated():
    a = [(t, float(t)) for t in range(0, 601, 60)]      # every 60 s: value = t
    b = [(t, 0.0) for t in range(0, 601, 90)]           # every 90 s
    out = dict(evaluate(_fn('A - B'), {'A': a, 'B': b}))
    # grid = union of both schedules over the shared span
    assert sorted(out) == sorted(set(range(0, 541, 60)) | set(range(0, 541, 90)))   # B ends at 540
    assert out[90] == pytest.approx(90.0)               # A interpolated between 60 and 120
    assert out[540] == pytest.approx(540.0)


def test_only_the_span_every_input_covers():
    a = [(t, 1.0) for t in range(0, 1000, 60)]
    b = [(t, 1.0) for t in range(500, 2000, 60)]
    out = evaluate(_fn('A + B'), {'A': a, 'B': b})
    assert out and out[0][0] >= 500 and out[-1][0] <= 960


def test_a_long_silence_is_a_gap_not_a_ramp():
    a = [(t, 10.0) for t in range(0, 3601, 60)]
    b = [(0, 1.0), (60, 1.0), (120, 1.0), (3480, 5.0), (3540, 5.0), (3600, 5.0)]   # quiet for ~56 min
    out = dict(evaluate(_fn('A - B'), {'A': a, 'B': b}))
    assert 600 not in out and 1800 not in out       # nothing invented across the hole
    assert out[60] == 9.0 and out[3540] == 5.0


def test_division_by_zero_drops_just_that_point():
    a = [(0, 1.0), (60, 1.0), (120, 1.0)]
    b = [(0, 1.0), (60, 0.0), (120, 2.0)]
    assert evaluate(_fn('A / B'), {'A': a, 'B': b}) == [(0, 1.0), (120, 0.5)]


def test_no_data_in_an_input_means_no_points():
    assert evaluate(_fn('A - B'), {'A': [(0, 1.0)], 'B': []}) == []


# ------------------------------------------------------------------ DB reads
NOW = 1_800_000_000.0


def _seed(db, sid, step, values_fn, start=NOW - 7200, end=NOW, units='°F'):
    db.register_external_timeseries(sid, sid.replace('_', ' ').title(), units)
    pts = []
    t = start
    while t <= end:
        pts.append({'timeseries_id': sid, 'timestamp': t, 'value': values_fn(t)})
        t += step
    db.insert_datapoints_batch(pts)


@pytest.fixture
def formula_db(timeseries_env):
    client, db = timeseries_env
    _seed(db, 'inside_temp', 60, lambda t: 70.0)
    _seed(db, 'outside_temp', 90, lambda t: 20.0 + (t - NOW) / 3600)   # 18 → 20 over the 2 h
    _seed(db, 'humid', 60, lambda t: 40.0, units='%')
    return client, db


def _create(client, **body):
    body.setdefault('name', 'Inside minus outside')
    body.setdefault('units', '°F')
    body.setdefault('expr', 'A - B')
    body.setdefault('inputs', {'A': 'inside_temp', 'B': 'outside_temp'})
    r = client.post('/api/timeseries/derived', json=body)
    assert r.status_code == 201, r.get_json()
    return r.get_json()['series']


def test_create_lists_and_reads_like_any_series(formula_db):
    client, db = formula_db
    s = _create(client)
    assert s['id'] == 'fx_inside_minus_outside'
    assert s['category'] == 'Formulas' and s['units'] == '°F'
    assert s['derived'] == {'expr': 'A - B', 'inputs': {'A': 'inside_temp', 'B': 'outside_temp'}, 'missing': []}
    assert 'A: Inside Temp' in s['description']

    listed = {x['id']: x for x in client.get('/api/timeseries/list').get_json()}
    assert 'fx_inside_minus_outside' in listed and 'inside_temp' in listed

    rows = client.post('/api/timeseries/data/batch', json={
        'timeseries_ids': ['fx_inside_minus_outside', 'inside_temp'], 'start': NOW - 3600, 'end': NOW}).get_json()
    fx = rows[0]
    assert fx['id'] == 'fx_inside_minus_outside' and fx['name'] == 'Inside minus outside' and fx['units'] == '°F'
    for p in fx['data']:
        assert p['value'] == pytest.approx(70.0 - (20.0 + (p['timestamp'] - NOW) / 3600), abs=1e-6)
    assert fx['data'][0]['timestamp'] >= NOW - 3600 and fx['data'][-1]['timestamp'] <= NOW
    # both schedules on the grid
    assert len(fx['data']) > 61

    # downsampled requests are capped like any series
    capped = client.post('/api/timeseries/data/batch', json={
        'timeseries_ids': ['fx_inside_minus_outside'], 'start': NOW - 7200, 'end': NOW, 'max_datapoints': 20}).get_json()
    assert 3 <= len(capped[0]['data']) <= 20

    single = client.get(f'/api/timeseries/data/fx_inside_minus_outside?start={NOW - 600}&end={NOW}').get_json()
    assert single['name'] == 'Inside minus outside' and single['data']


def test_latest_is_the_last_time_every_input_has_a_reading(formula_db):
    client, db = formula_db
    _create(client)
    # the Monitor tiles ask for limit=1 with no range
    latest = client.post('/api/timeseries/data/batch', json={'timeseries_ids': ['fx_inside_minus_outside'], 'limit': 1}).get_json()
    (pt,) = latest[0]['data']
    last_outside = max(t for t in range(int(NOW - 7200), int(NOW) + 1, 90))
    assert pt['timestamp'] == pytest.approx(min(NOW, last_outside))
    assert pt['value'] == pytest.approx(70.0 - (20.0 + (pt['timestamp'] - NOW) / 3600))
    assert len(db.query_latest('fx_inside_minus_outside', 5)) == 5


def test_before_and_minmax(formula_db):
    client, db = formula_db
    _create(client)
    before = db.query_before('fx_inside_minus_outside', NOW - 1800)
    assert before['timestamp'] < NOW - 1800 and before['value'] == pytest.approx(70 - (20 + (before['timestamp'] - NOW) / 3600))
    mm = client.post('/api/timeseries/minmax/batch', json={
        'timeseries_ids': ['fx_inside_minus_outside', 'inside_temp'], 'start': NOW - 3600, 'end': NOW}).get_json()
    assert mm['inside_temp'] == {'min': 70.0, 'max': 70.0, 'oldest': 70.0}
    fx = mm['fx_inside_minus_outside']
    assert fx['min'] == pytest.approx(50.0, abs=0.05) and fx['max'] == pytest.approx(51.0, abs=0.05)


def test_long_ranges_use_bucket_means_on_one_grid(timeseries_env):
    client, db = timeseries_env
    # 3 days at 30 s: enough that the request downsamples in SQL
    _seed(db, 'a', 30, lambda t: 100.0 + math.sin(t / 3000), start=NOW - 3 * 86400)
    _seed(db, 'b', 45, lambda t: math.sin(t / 3000), start=NOW - 3 * 86400)
    _create(client, name='Offset', expr='A - B', inputs={'A': 'a', 'B': 'b'}, units='')
    rows = db.query_range('fx_offset', NOW - 3 * 86400, NOW, max_points=500)
    assert 100 < len(rows) <= 500
    for r in rows:   # A - B is 100 everywhere; misaligned extremes would swing it by up to 2
        assert r['value'] == pytest.approx(100.0, abs=0.05)


def test_edit_and_delete(formula_db):
    client, db = formula_db
    s = _create(client)
    r = client.put(f'/api/timeseries/derived/{s["id"]}', json={
        'name': 'Inside minus outside', 'units': '°F', 'expr': '(A - B) * 2', 'inputs': s['derived']['inputs']})
    assert r.status_code == 200 and r.get_json()['series']['derived']['expr'] == '(A - B) * 2'
    assert db.query_latest(s['id'], 1)[0]['value'] > 99
    assert client.put('/api/timeseries/derived/fx_nope', json={}).status_code == 404
    assert client.delete(f'/api/timeseries/derived/{s["id"]}').status_code == 200
    assert client.delete(f'/api/timeseries/derived/{s["id"]}').status_code == 404
    assert db.query_range(s['id'], NOW - 3600, NOW) == []
    assert s['id'] not in {x['id'] for x in client.get('/api/timeseries/list').get_json()}


def test_same_name_gets_its_own_id(formula_db):
    client, _ = formula_db
    assert _create(client)['id'] == 'fx_inside_minus_outside'
    assert _create(client)['id'] == 'fx_inside_minus_outside_2'


@pytest.mark.parametrize('body, field, message', [
    ({'inputs': {}}, 'inputs', 'Pick at least one input'),
    ({'inputs': {'A': 'nope', 'B': 'outside_temp'}}, 'inputs', 'there’s no series “nope”'),
    ({'inputs': {'A': 'inside_temp', 'B': 'outside_temp', 'C': 'humid'}}, 'expr', 'C isn’t used'),
    ({'inputs': {'Z': 'inside_temp'}, 'expr': 'A'}, 'inputs', 'Inputs are named A–H'),
    ({'expr': 'A - '}, 'expr', 'isn’t a formula'),
    ({'name': '  '}, 'name', 'Give the series a name'),
    ({'units': 'x' * 30}, 'units', 'Units can be at most'),
])
def test_bad_definitions_are_refused_with_the_field(formula_db, body, field, message):
    client, _ = formula_db
    full = {'name': 'X', 'units': '', 'expr': 'A - B', 'inputs': {'A': 'inside_temp', 'B': 'outside_temp'}}
    full.update(body)
    r = client.post('/api/timeseries/derived', json=full)
    assert r.status_code == 400
    j = r.get_json()
    assert j['field'] == field and message in j['error'], j


def test_a_formula_cant_use_a_formula(formula_db):
    client, _ = formula_db
    s = _create(client)
    r = client.post('/api/timeseries/derived', json={'name': 'Y', 'expr': 'A', 'inputs': {'A': s['id']}})
    assert r.status_code == 400 and 'only use stored series' in r.get_json()['error']


def test_preview_never_writes(formula_db, monkeypatch):
    client, db = formula_db
    monkeypatch.setattr('time.time', lambda: NOW)
    r = client.post('/api/timeseries/derived/preview', json={
        'expr': 'A - B', 'inputs': {'A': 'inside_temp', 'B': 'outside_temp'}, 'hours': 1})
    j = r.get_json()
    assert r.status_code == 200, j
    assert 0 < len(j['points']) <= 240 and j['count'] >= len(j['points'])
    assert j['latest']['value'] == pytest.approx(50.0, abs=0.05)
    assert j['min'] == pytest.approx(50.0, abs=0.05) and j['max'] == pytest.approx(51.0, abs=0.05)
    assert j['units_hint'] == '°F'
    assert db.derived.list() == []
    bad = client.post('/api/timeseries/derived/preview', json={'expr': 'A -', 'inputs': {'A': 'inside_temp'}})
    assert bad.status_code == 400 and bad.get_json()['field'] == 'expr'
    mixed = client.post('/api/timeseries/derived/preview', json={'expr': 'A - B', 'inputs': {'A': 'inside_temp', 'B': 'humid'}}).get_json()
    assert mixed['units_hint'] == ''


def test_ingest_refuses_the_formula_prefix(formula_db):
    client, _ = formula_db
    r = client.post('/api/timeseries/ingest', json={'id': 'fx_sneaky', 'name': 'x', 'units': '', 'value': 1})
    assert r.status_code == 400 and 'reserved for formula series' in r.get_json()['error']
    r = client.post('/api/timeseries/ingest', json={'datapoints': [{'id': 'fx_sneaky', 'name': 'x', 'units': '', 'value': 1}]})
    assert r.status_code == 400


def test_a_node_rename_remaps_formula_inputs(timeseries_env, tmp_path):
    from timeseries.maintenance import Maintenance
    client, db = timeseries_env
    for sid, node in (('garage_bme_temperature', 'Garage'), ('shop_bme_temperature', 'Shop')):
        db.register_external_timeseries(sid, f'{node} Temperature', '°F', tags=[node, 'bme', 'lora'], node=node, node_id=node)
        db.insert_datapoints_batch([{'timeseries_id': sid, 'timestamp': NOW - i * 60, 'value': 50.0 + i % 3} for i in range(30)])
    s = _create(client, name='Garage vs shop', inputs={'A': 'garage_bme_temperature', 'B': 'shop_bme_temperature'})
    m = Maintenance(db.db_path, str(tmp_path / 'j.jsonl'), str(tmp_path / 'b.db'))
    plan = m.plan_rename('Garage', 'Barn')
    assert not plan['problems']
    m.execute_rename(plan, 'op1')
    d = db.derived.get(s['id'])
    assert d['inputs'] == {'A': 'barn_bme_temperature', 'B': 'shop_bme_temperature'}
    assert db.query_latest(s['id'], 1)


def test_alert_rules_watch_formula_series(notify_env):
    env = notify_env
    db = env.db
    db.register_external_timeseries('inside', 'Inside', '°F')
    db.register_external_timeseries('outside', 'Outside', '°F')
    import time as _t
    now = _t.time()
    db.insert_datapoints_batch([{'timeseries_id': 'inside', 'timestamp': now - i * 60, 'value': 70.0} for i in range(20)]
                               + [{'timeseries_id': 'outside', 'timestamp': now - i * 60, 'value': 20.0} for i in range(20)])
    fx = db.derived.create({'name': 'Delta', 'units': '°F', 'expr': 'A - B', 'inputs': {'A': 'inside', 'B': 'outside'}})
    assert env.svc.series_meta()[fx['id']] == {'name': 'Delta', 'units': '°F'}
    from notify.alerts import compile_rule
    _clean, rule = compile_rule({'id': 'delta', 'series': [fx['id']], 'condition': {'op': 'above', 'value': 45}})
    rows = env.svc.read_series(fx['id'], rule, now)
    assert rows and rows[-1]['value'] == pytest.approx(50.0)
