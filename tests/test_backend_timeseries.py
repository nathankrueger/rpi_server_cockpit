"""Timeseries ingest / query route fixes (temp DB, never the repo's timeseries.db)."""
import math
import random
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


# ------------------------------------------------- points spread evenly over time

def _spark(client, tid, start, end, **extra):
    resp = client.post('/api/timeseries/data/batch', json=dict(
        {'timeseries_ids': [tid], 'start': start, 'end': end, 'max_datapoints': 40}, **extra))
    return [(p['timestamp'], p['value']) for p in resp.get_json()[0]['data']]


def _widest(points):
    return max(b[0] - a[0] for a, b in zip(points, points[1:]))


def _ingest(client, tid, samples):
    resp = client.post('/api/timeseries/ingest', json={'gateway': 'gw', 'datapoints': [
        {'id': tid, 'value': v, 'name': tid, 'units': '°F', 'timestamp': t} for t, v in samples]})
    assert resp.status_code == 200, resp.get_json()


def test_a_change_of_pace_is_not_a_gap(timeseries_env):
    """2026-12-20: half a day of 5-minute history, then a reading a minute. By
    number of points the history got so few of the 40 that two were over 2.4 h
    apart, and the Monitor tile drew a hole in readings that had none."""
    client, _ = timeseries_env
    start = 1_797_000_000.0
    end = start + 86400
    turn = start + 14.5 * 3600
    times = [start + i * 300 for i in range(int(14.5 * 12))]
    times += [turn + i * 60 for i in range(int(9.5 * 60) + 1)]
    _ingest(client, 'pace', [(t, 30 + 3 * math.sin(t / 9000) + (i * 7 % 5) / 10) for i, t in enumerate(times)])
    step = 86400 / 40

    assert _widest(_spark(client, 'pace', start, end)) > 2 * step      # what 'lttb' does with it
    even = _spark(client, 'pace', start, end, downsample_algorithm='lttb_time')
    assert _widest(even) <= 2.2 * step
    assert 36 <= len(even) <= 40
    assert even[0][0] == times[0] and even[-1][0] == times[-1]
    assert len({t for t, _ in even}) == len(even) and even == sorted(even)
    stored = {round(t, 3) for t in times}
    assert all(t in stored for t, _ in even)                           # readings, not averages


def test_a_real_silence_still_shows(timeseries_env):
    client, _ = timeseries_env
    start = 1_797_000_000.0
    times = [start + i * 60 for i in range(1441) if not 600 < i < 900]
    spike = times[200]
    _ingest(client, 'hole', [(t, 90.0 if t == spike else 30.0 + i % 3 / 10) for i, t in enumerate(times)])
    even = _spark(client, 'hole', start, start + 86400, downsample_algorithm='lttb_time')
    assert _widest(even) >= 300 * 60
    assert len([1 for a, b in zip(even, even[1:]) if b[0] - a[0] > 4 * 2160]) == 1
    assert (spike, 90.0) in even                                       # and a spike survives
    # a formula series is spread the same way
    made = client.post('/api/timeseries/derived', json={'name': 'Twice', 'expr': 'A * 2', 'inputs': {'A': 'hole'}, 'units': '°F'})
    assert made.status_code == 201, made.get_json()
    twice = _spark(client, made.get_json()['series']['id'], start, start + 86400, downsample_algorithm='lttb_time')
    assert len([1 for a, b in zip(twice, twice[1:]) if b[0] - a[0] > 4 * 2160]) == 1


def test_the_default_downsampling_is_plain_lttb(timeseries_env):
    """Same picks as the stock chart's LTTB, whatever the pace of the readings."""
    from utils.data_utils import lttb_downsample
    _, db = timeseries_env
    rng = random.Random(4)
    for n, threshold in ((41, 40), (500, 40), (777, 100), (2000, 3), (50, 49)):
        t, data = 0.0, []
        for _ in range(n):
            t += rng.choice((1, 60, 300))
            data.append((t, rng.gauss(0, 5)))
        dicts = [{'timestamp': a, 'value': b} for a, b in data]
        got = [(p['timestamp'], p['value']) for p in db._downsample_lttb(dicts, threshold)]
        assert got == lttb_downsample(data, threshold)
        assert len(db._downsample_lttb(dicts, threshold, by_time=True)) <= threshold
    same_time = [{'timestamp': 5.0, 'value': float(i)} for i in range(100)]
    assert len(db._downsample_lttb(same_time, 40, by_time=True)) == 40   # no span to divide
