"""Timeseries ingest / query route fixes (temp DB, never the repo's timeseries.db)."""
import time

import pytest


def _rows(db, ts_id):
    return db.query_latest(ts_id, 100)


def test_batch_ingest_without_timestamps(timeseries_env):
    """Batch points without a timestamp used to violate NOT NULL and 500 the whole batch."""
    client, db = timeseries_env
    before = time.time()
    resp = client.post('/api/timeseries/ingest', json={
        'gateway': 'gw',
        'datapoints': [
            {'id': 'ext_a', 'name': 'A', 'units': 'C', 'value': 1.5},
            {'id': 'ext_b', 'name': 'B', 'units': '%', 'value': 2, 'timestamp': 1000.0},
        ],
    })
    assert resp.status_code == 200
    assert resp.get_json() == {'success': True, 'count': 2}
    a = _rows(db, 'ext_a')
    assert len(a) == 1 and a[0]['value'] == 1.5 and a[0]['timestamp'] >= before
    assert _rows(db, 'ext_b') == [{'timestamp': 1000.0, 'value': 2.0}]
    assert db.get_external_timeseries('ext_a')['gateway'] == 'gw'


@pytest.mark.parametrize('bad', ['ididvaluenameunits', 42, None])
def test_batch_ingest_rejects_non_object_datapoints(timeseries_env, bad):
    client, db = timeseries_env
    resp = client.post('/api/timeseries/ingest', json={'datapoints': [bad]})
    assert resp.status_code == 400


def test_batch_ingest_validates_everything_before_registering(timeseries_env):
    client, db = timeseries_env
    resp = client.post('/api/timeseries/ingest', json={'datapoints': [
        {'id': 'ok_1', 'name': 'ok', 'units': '', 'value': 1},
        {'id': 'bad_ts', 'name': 'bad', 'units': '', 'value': 1, 'timestamp': 'yesterday'},
    ]})
    assert resp.status_code == 400
    assert db.get_external_timeseries('ok_1') is None
    assert _rows(db, 'ok_1') == []


def test_single_ingest_timestamp_validation(timeseries_env):
    client, db = timeseries_env
    base = {'id': 'single', 'name': 'S', 'units': 'W', 'value': 3}
    assert client.post('/api/timeseries/ingest', json={**base, 'timestamp': 'soon'}).status_code == 400
    assert client.post('/api/timeseries/ingest', json={**base, 'timestamp': True}).status_code == 400
    # Numeric strings are still accepted (SQLite used to coerce them anyway).
    assert client.post('/api/timeseries/ingest', json={**base, 'timestamp': '2000'}).status_code == 200
    assert _rows(db, 'single') == [{'timestamp': 2000.0, 'value': 3.0}]


def test_ingest_is_not_blocked_for_non_browser_clients(timeseries_env):
    client, _ = timeseries_env
    resp = client.post('/api/timeseries/ingest',
                       json={'id': 'gw_x', 'name': 'X', 'units': '', 'value': 1},
                       headers={'Sec-Fetch-Site': 'cross-site'})
    assert resp.status_code == 403  # a browser on another site is refused...
    resp = client.post('/api/timeseries/ingest',
                       json={'id': 'gw_x', 'name': 'X', 'units': '', 'value': 1})
    assert resp.status_code == 200  # ...a gateway (no Sec-Fetch-* headers) is not


def test_batch_and_minmax_queries(timeseries_env):
    client, db = timeseries_env
    db.insert_datapoints_batch([
        {'timeseries_id': 'q', 'value': v, 'timestamp': float(t)}
        for t, v in [(10, 1), (20, 5), (30, 3)]
    ])
    db.register_external_timeseries('q', 'Q', 'u')

    data = client.post('/api/timeseries/data/batch',
                       json={'timeseries_ids': ['q', 'missing'], 'start': 0, 'end': 100}).get_json()
    assert data == [{'id': 'q', 'name': 'Q', 'units': 'u',
                     'data': [{'timestamp': 10.0, 'value': 1.0}, {'timestamp': 20.0, 'value': 5.0},
                              {'timestamp': 30.0, 'value': 3.0}]}]

    mm = client.post('/api/timeseries/minmax/batch',
                     json={'timeseries_ids': ['q'], 'start': 0, 'end': 100}).get_json()
    assert mm == {'q': {'min': 1.0, 'max': 5.0, 'oldest': 1.0}}

    single = client.get('/api/timeseries/data/q?start=15&end=100').get_json()
    assert [p['timestamp'] for p in single['data']] == [20.0, 30.0]


def test_batch_sends_timestamps_to_the_millisecond(timeseries_env):
    """Sub-millisecond digits are noise that only costs bytes: they're rounded off."""
    client, db = timeseries_env
    db.insert_datapoints_batch([
        {'timeseries_id': 'q', 'value': 48.799999, 'timestamp': 1795879523.5705674},
        {'timeseries_id': 'q', 'value': 2.5, 'timestamp': 1795880005.8371203},
    ])
    db.register_external_timeseries('q', 'Q', 'u')
    for body in ({'start': 0, 'end': 2e9}, {'limit': 10}):
        data = client.post('/api/timeseries/data/batch', json={'timeseries_ids': ['q'], **body}).get_json()
        assert data[0]['data'] == [{'timestamp': 1795879523.571, 'value': 48.799999},
                                   {'timestamp': 1795880005.837, 'value': 2.5}]


@pytest.mark.parametrize('path', ['/api/timeseries/data/batch', '/api/timeseries/minmax/batch'])
def test_query_routes_reject_missing_body_with_400(timeseries_env, path):
    client, _ = timeseries_env
    assert client.post(path, data='nope', content_type='text/plain').status_code == 400
