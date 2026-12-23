"""HTTP layer for data management (timeseries/data_routes.py) on a temp DB."""
import sqlite3
import time

import pytest

from tests.test_data_maintenance import SENSOR, add_node, samples


@pytest.fixture
def api(timeseries_env):
    from timeseries import data_routes
    client, db = timeseries_env
    data_routes.invalidate_stats()
    data_routes._runner = None
    yield client, db
    data_routes._runner = None


def wait_job(client, job_id, timeout=30):
    t = time.time()
    while time.time() - t < timeout:
        job = client.get(f'/api/data/job/{job_id}').get_json()['job']
        if job['status'] != 'running':
            return job
        time.sleep(0.05)
    raise AssertionError('job did not finish')


def test_overview(api):
    client, db = api
    add_node(db, 'ab01-4', 5)
    add_node(db, 'Shop', 3, offset=1)
    o = client.get('/api/data/overview').get_json()
    assert {n['name'] for n in o['nodes']} == {'ab01-4', 'Shop'}
    assert o['stats'][f'ab01_4_{SENSOR}_temperature']['count'] == 5
    assert o['disk']['free'] > 0 and o['schedule']['next_run'] > time.time()
    assert o['job'] is None and o['backup'] is None


def test_two_gateways_pushing_one_node(api):
    """Two sensors with one name, on gateways in different places: the node says so."""
    from timeseries import gateways
    gateways.forget()
    client, _ = api
    push = lambda gateway, value: client.post('/api/timeseries/ingest', json={  # noqa: E731
        'gateway': gateway, 'datapoints': [{'id': 'shop_bme280_temperature', 'name': 'Shop Temperature', 'units': '°F', 'value': value,
                                            'tags': ['Shop', 'env', 'lora'], 'node': 'Shop', 'node_id': 'r1'}]})
    shop = lambda: next(n for n in client.get('/api/data/overview').get_json()['nodes'] if n['name'] == 'Shop')  # noqa: E731
    assert push('home', 50).status_code == 200
    assert push('home', 50).status_code == 200 and shop()['gateways'] == []
    push('cabin', 20)
    assert shop()['gateways'] == []             # it may have moved there
    push('home', 50)
    assert shop()['gateways'] == ['cabin', 'home']
    gateways.forget()


def test_gateway_turns(timeseries_pkg):
    from timeseries import gateways as g
    g.forget()
    for i in range(10):                         # a move: never back
        g.note('a', 'one' if i < 5 else 'two', now=i * 60)
    assert g.shared(['a'], now=600) == []
    for i in range(6):                          # taking turns
        g.note('b', ('one', 'two')[i % 2], now=i * 60)
    assert g.shared(['a', 'b'], now=300) == ['one', 'two'] and g.shared(['a'], now=300) == []
    assert g.shared(['b'], now=300 + g.WINDOW_S + 1) == []      # long over
    g.note('c', 'one', now=0)
    g.note('c', 'two', now=60)
    g.note('c', 'one', now=60 + 2 * g.WINDOW_S)                 # moved back another day
    assert g.shared(['c'], now=60 + 2 * g.WINDOW_S) == []
    g.note('d', None, now=0)
    g.note('d', '', now=0)
    assert g.shared(['d', 'nope'], now=0) == []
    g.forget()


def test_rename_plan_then_merge_end_to_end(api):
    client, db = api
    add_node(db, 'ab01-4', 20)
    add_node(db, 'Shop', 4, offset=1)
    plan = client.post('/api/data/rename/plan', json={'from': 'ab01-4', 'to': 'Shop'}).get_json()['plan']
    assert plan['merge_into_existing'] and plan['samples'] == 60
    r = client.post('/api/data/rename', json={'from': 'ab01-4', 'to': 'Shop', 'backup': True})
    assert r.status_code == 200
    job = wait_job(client, r.get_json()['job']['id'])
    assert job['status'] == 'done' and job['result']['moved'] == 60
    assert len(samples(db.db_path, f'shop_{SENSOR}_temperature')) == 24
    renames = client.get('/api/timeseries/renames?since=0').get_json()['renames']
    assert {r['old_id'] for r in renames} == {f'ab01_4_{SENSOR}_{m}' for m in ('temperature', 'humidity', 'pressure')}
    o = client.get('/api/data/overview').get_json()
    assert {n['name'] for n in o['nodes']} == {'Shop'}, 'stats cache dropped after the job'
    assert o['backup']['op_id'] == job['id']
    assert o['operations'][0]['status'] == 'done'


@pytest.mark.parametrize('body', [{'from': 'nope', 'to': 'x'}, {'from': 'ab01-4', 'to': 'bad/name'}, {}])
def test_rename_validation(api, body):
    client, db = api
    add_node(db, 'ab01-4', 2)
    assert client.post('/api/data/rename/plan', json=body).status_code == 400
    assert client.post('/api/data/rename', json=body).status_code == 400


def test_clear_plan_and_run(api):
    client, db = api
    sid = add_node(db, 'n', 30)[0]
    ts = sorted(samples(db.db_path, sid))
    body = {'series_ids': [sid], 'start': ts[0], 'end': ts[9]}
    assert client.post('/api/data/clear/plan', json=body).get_json()['samples'] == 10
    job = wait_job(client, client.post('/api/data/clear', json={**body, 'backup': False}).get_json()['job']['id'])
    assert job['result']['deleted'] == 10 and len(samples(db.db_path, sid)) == 20


@pytest.mark.parametrize('body', [
    {'series_ids': []}, {'series_ids': 'x'}, {'series_ids': ['nope']},
    {'series_ids': ['__s__'], 'start': 'yesterday'}, {'series_ids': ['__s__'], 'start': 10, 'end': 5},
])
def test_clear_validation(api, body):
    client, db = api
    sid = add_node(db, 'n', 3)[0]
    body = {k: ([sid] if v == ['__s__'] else v) for k, v in body.items()}
    assert client.post('/api/data/clear', json=body).status_code == 400
    assert len(samples(db.db_path, sid)) == 3


def test_retention_put_preview_run(api):
    client, db = api
    add_node(db, 'n', 50, step=86400)
    assert client.put('/api/data/retention', json={'policies': {'*': 0}}).status_code == 400
    assert client.put('/api/data/retention', json={'policies': 'x'}).status_code == 400
    prev = client.post('/api/data/retention/preview', json={'policies': {'*': 7}}).get_json()
    assert client.get('/api/data/retention').get_json()['policies'] == {}, 'preview saves nothing'
    r = client.put('/api/data/retention', json={'policies': {'*': 7}})
    assert r.get_json()['policies'] == {'*': 7}
    job = wait_job(client, client.post('/api/data/retention/run', json={'backup': False}).get_json()['job']['id'])
    assert job['status'] == 'done' and job['result']['deleted'] == prev['samples']


def test_delete_series_refuses_builtin(api, monkeypatch):
    client, db = api
    from timeseries import data_routes
    sid = add_node(db, 'n', 3)[0]
    monkeypatch.setattr(data_routes, 'get_timeseries', lambda s: object() if s == sid else None)
    assert client.post('/api/data/delete_series', json={'series_ids': [sid]}).status_code == 400


def test_second_job_conflicts(api, monkeypatch):
    client, db = api
    from timeseries import data_routes
    import threading
    add_node(db, 'ab01-4', 5)
    gate = threading.Event()
    runner = data_routes.get_runner()
    runner.start('slow', 'Slow thing', lambda op_id, p: gate.wait(5))
    r = client.post('/api/data/rename', json={'from': 'ab01-4', 'to': 'Shop'})
    assert r.status_code == 409 and 'running' in r.get_json()['error']
    gate.set()


def test_writes_are_cross_site_guarded(api):
    client, db = api
    add_node(db, 'ab01-4', 2)
    for path, body in [('/api/data/rename', {'from': 'ab01-4', 'to': 'Shop'}), ('/api/data/backup', {}),
                       ('/api/data/retention/run', {})]:
        assert client.post(path, json=body, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    assert client.put('/api/data/retention', json={'policies': {'*': 5}}, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    conn = sqlite3.connect(db.db_path)
    assert conn.execute("SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id LIKE 'ab01_4_%'").fetchone()[0] == 6


def test_delete_node_plan_then_run(api):
    client, db = api
    gone = add_node(db, 'ab01', 6)
    add_node(db, 'ab01-5', 4)
    plan = client.post('/api/data/delete_node/plan', json={'name': 'ab01'}).get_json()['plan']
    assert plan['samples'] == 18 and plan['series_ids'] == sorted(gone)
    assert client.post('/api/data/delete_node/plan', json={'name': 'nope'}).status_code == 400
    assert client.post('/api/data/delete_node', json={'name': 'nope'}).status_code == 400
    assert client.post('/api/data/delete_node', json={'name': 'ab01'}, headers={'Sec-Fetch-Site': 'cross-site'}).status_code == 403
    r = client.post('/api/data/delete_node', json={'name': 'ab01', 'backup': False})
    job = wait_job(client, r.get_json()['job']['id'])
    assert job['status'] == 'done' and job['result']['deleted'] == 18
    assert [n['name'] for n in client.get('/api/data/overview').get_json()['nodes']] == ['ab01-5']


def test_delete_node_conflicts_with_a_running_job(api):
    client, db = api
    import threading
    from timeseries import data_routes
    add_node(db, 'n', 3)
    gate = threading.Event()
    data_routes.get_runner().start('slow', 'Slow thing', lambda op_id, p: gate.wait(5))
    r = client.post('/api/data/delete_node', json={'name': 'n'})
    assert r.status_code == 409
    gate.set()
    assert len(samples(db.db_path, f'n_{SENSOR}_temperature')) == 3
