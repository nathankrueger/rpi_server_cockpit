"""Data management (timeseries/maintenance.py, data_jobs.py): rename / merge,
clearing, retention, backups, journal and crash recovery.

Every test builds its own small database and checks exact sample sets
(timestamp -> value), not just counts, so a lost, duplicated or altered
sample fails loudly.
"""
import json
import os
import sqlite3
import threading
import time
from datetime import datetime

import pytest

from timeseries.db import TimeseriesDB
from timeseries.maintenance import DAY, DataError, Maintenance, clean_node_name, slug
from timeseries import data_jobs
from timeseries.data_jobs import JobRunner, next_prune_time

NOW = 1_800_000_000.0
SENSOR = 'bme280temppressurehumidity'
MEASURES = {'temperature': '°F', 'humidity': '%', 'pressure': 'hPa'}


def add_node(db: TimeseriesDB, node: str, points, *, measures=MEASURES, extra_tags=(), offset=0.0, step=60.0):
    """Register a gateway node's series (gateway naming) and `points` samples each."""
    ids = []
    for measure, units in measures.items():
        sid = f'{slug(node)}_{SENSOR}_{measure}'
        db.register_external_timeseries(sid, f'{node} {measure.title()}', units, category='Remote Sensors',
                                        tags=[node, SENSOR, 'lora', *extra_tags], gateway='gw')
        rows = [(sid, NOW - (points - i) * step + offset, float(i) + (0.5 if measure == 'humidity' else 0))
                for i in range(points)]
        conn = sqlite3.connect(db.db_path)
        conn.executemany('INSERT OR REPLACE INTO timeseries_data (timeseries_id, timestamp, value) VALUES (?, ?, ?)', rows)
        conn.commit()
        conn.close()
        ids.append(sid)
    return ids


def samples(db_path, sid):
    conn = sqlite3.connect(db_path)
    try:
        return dict(conn.execute('SELECT timestamp, value FROM timeseries_data WHERE timeseries_id = ? ORDER BY timestamp', (sid,)))
    finally:
        conn.close()


def meta(m, sid):
    return m.external_series().get(sid)


@pytest.fixture
def env(tmp_path):
    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    m = Maintenance(db.db_path, chunk_rows=7)  # tiny chunks: every operation spans many transactions
    return db, m


# --------------------------------------------------------------------- names

def test_slug_matches_the_gateway():
    assert slug('ab01-4') == 'ab01_4'
    assert slug('Shop Sensor') == 'shop_sensor'
    assert slug('Back patio') == slug('back-patio')


@pytest.mark.parametrize('bad', ['', ' ', 'x' * 33, 'semi;colon', 'slash/', 'émoji', 7, None])
def test_clean_node_name_rejects(bad):
    with pytest.raises(DataError):
        clean_node_name(bad)


def test_clean_node_name_collapses_spaces():
    assert clean_node_name('  Shop   Sensor ') == 'Shop Sensor'


# --------------------------------------------------------------------- inventory

def test_nodes_group_series_by_first_tag(env):
    db, m = env
    add_node(db, 'ab01-4', 10)
    add_node(db, 'Shop', 5, extra_tags=['ab01-4'])
    db.register_external_timeseries('weird', 'Weird', 'x', tags=['NotAPrefix'])  # id not built from tag: no node
    nodes = {n['name']: n for n in m.nodes()}
    assert set(nodes) == {'ab01-4', 'Shop'}
    assert nodes['ab01-4']['count'] == 30 and len(nodes['ab01-4']['series']) == 3
    assert nodes['Shop']['radio_ids'] == ['ab01-4'], 'from the gateway tag layout (4th tag = radio id)'
    assert nodes['ab01-4']['radio_ids'] == [] and nodes['ab01-4']['radios'] == ['ab01-4']


def test_series_ids_skip_scan_matches_distinct(env):
    db, m = env
    add_node(db, 'a', 5)
    add_node(db, 'b-2', 3)
    conn = sqlite3.connect(db.db_path)
    distinct = sorted(r[0] for r in conn.execute('SELECT DISTINCT timeseries_id FROM timeseries_data'))
    assert m.series_ids() == distinct


# --------------------------------------------------------------------- rename

def test_rename_moves_every_sample_and_rewrites_metadata(env):
    db, m = env
    src = add_node(db, 'ab01-4', 50)
    before = {sid: samples(db.db_path, sid) for sid in src}
    m.set_policies({'node:ab01-4': 30, f'series:{src[0]}': 10})
    plan = m.plan_rename('ab01-4', 'Workshop')
    assert [mv['kind'] for mv in plan['moves']] == ['rename'] * 3 and not plan['problems']
    res = m.execute_rename(plan, 'op1')
    assert res['moved'] == 150 and res['dropped_duplicates'] == 0
    for sid in src:
        new = 'workshop_' + sid[len('ab01_4_'):]
        assert samples(db.db_path, new) == before[sid], 'every timestamp/value carried over exactly'
        assert samples(db.db_path, sid) == {}
        assert meta(m, sid) is None
        md = meta(m, new)
        assert md['name'].startswith('Workshop ') and md['tags'][0] == 'Workshop' and 'ab01-4' in md['tags']
        assert md['units'] == MEASURES[new.rsplit('_', 1)[1]]
    pol = m.get_policies()
    assert pol == {'node:Workshop': 30, f'series:workshop_{src[0][len("ab01_4_"):]}': 10}
    assert [(r['old_id'], r['new_id']) for r in m.renames_since(0)] == [(s, 'workshop_' + s[len('ab01_4_'):]) for s in sorted(src)]


def test_merge_into_existing_node_target_wins_on_overlap(env):
    db, m = env
    old = add_node(db, 'ab01-4', 40)                       # samples at NOW-40*60 .. NOW-60
    new = add_node(db, 'Shop', 10, offset=1000.0)          # overlaps nothing...
    # ...except these: same timestamps as 3 old samples, different values (the live series)
    conn = sqlite3.connect(db.db_path)
    clash_ts = [NOW - 5 * 60, NOW - 6 * 60, NOW - 7 * 60]
    for sid in new:
        conn.executemany('INSERT OR REPLACE INTO timeseries_data (timeseries_id, timestamp, value) VALUES (?, ?, ?)',
                         [(sid, ts, -1.0) for ts in clash_ts])
    conn.commit()
    conn.close()
    old_s = {sid: samples(db.db_path, sid) for sid in old}
    new_s = {sid: samples(db.db_path, sid) for sid in new}

    plan = m.plan_rename('ab01-4', 'Shop')
    assert plan['merge_into_existing'] and [mv['kind'] for mv in plan['moves']] == ['merge'] * 3
    assert plan['overlap'] == 9
    res = m.execute_rename(plan, 'op')
    assert res['dropped_duplicates'] == 9 and res['moved'] == 120 - 9
    for o, n in zip(sorted(old), sorted(new)):
        merged = samples(db.db_path, n)
        expected = dict(old_s[o])
        expected.update(new_s[n])                          # target wins at shared timestamps
        assert merged == expected
        assert all(merged[ts] == -1.0 for ts in clash_ts)
        assert samples(db.db_path, o) == {} and meta(m, o) is None
        assert meta(m, n)['name'].startswith('Shop ') and 'ab01-4' in meta(m, n)['tags']


def test_relabel_same_id_moves_no_data(env):
    db, m = env
    ids = add_node(db, 'shop', 5)
    before = {sid: samples(db.db_path, sid) for sid in ids}
    plan = m.plan_rename('shop', 'Shop')
    assert [mv['kind'] for mv in plan['moves']] == ['relabel'] * 3
    m.execute_rename(plan, 'op')
    for sid in ids:
        assert samples(db.db_path, sid) == before[sid]
        assert meta(m, sid)['name'].startswith('Shop ') and meta(m, sid)['tags'][0] == 'Shop'
    assert m.renames_since(0) == []


def test_rename_refuses_unit_mismatch_and_builtin_clash(env, tmp_path):
    db, m = env
    add_node(db, 'a', 3, measures={'temperature': '°F'})
    add_node(db, 'b', 3, measures={'temperature': '°C'})
    plan = m.plan_rename('a', 'b')
    assert plan['problems'] and 'units' in plan['problems'][0]
    with pytest.raises(DataError):
        m.execute_rename(plan, 'op')
    assert len(samples(db.db_path, f'a_{SENSOR}_temperature')) == 3, 'nothing moved'
    m2 = Maintenance(db.db_path, is_builtin=lambda sid: sid.startswith('pi_'))
    assert m2.plan_rename('a', 'pi')['problems']


@pytest.mark.parametrize('frm,to', [('nope', 'x'), ('a', 'a'), ('a', 'bad/name')])
def test_rename_rejects_bad_requests(env, frm, to):
    db, m = env
    add_node(db, 'a', 2)
    with pytest.raises(DataError):
        m.plan_rename(frm, to)


class Crash(Exception):
    pass


def crash_after(m, n_chunks, monkeypatch):
    calls = {'n': 0}
    real = Maintenance._commit_chunk

    def commit(conn):
        calls['n'] += 1
        if calls['n'] > n_chunks:
            conn.execute('ROLLBACK')
            raise Crash()
        real(conn)
    monkeypatch.setattr(Maintenance, '_commit_chunk', staticmethod(commit))
    return lambda: monkeypatch.setattr(Maintenance, '_commit_chunk', staticmethod(real))


@pytest.mark.parametrize('crash_at', [0, 1, 3, 7, 11])  # the run spans ~12 chunk commits
def test_rename_interrupted_anywhere_then_resumed_loses_nothing(env, monkeypatch, crash_at):
    db, m = env
    old = add_node(db, 'ab01-4', 25)
    new = add_node(db, 'Shop', 6, offset=7.0)
    conn = sqlite3.connect(db.db_path)
    conn.execute('INSERT OR REPLACE INTO timeseries_data (timeseries_id, timestamp, value) VALUES (?, ?, ?)',
                 (new[0], NOW - 3 * 60, 99.0))  # one overlap in the first series
    conn.commit()
    conn.close()
    expected = {}
    for o, n in zip(sorted(old), sorted(new)):
        e = samples(db.db_path, o)
        e.update(samples(db.db_path, n))
        expected[n] = e
    plan = m.plan_rename('ab01-4', 'Shop')
    restore = crash_after(m, crash_at, monkeypatch)
    with pytest.raises(Crash):
        m.execute_rename(plan, 'op')
    restore()
    # a fresh process re-plans nothing: it re-runs the journaled plan
    m.execute_rename(plan, 'op')
    m.execute_rename(plan, 'op')  # and again: still idempotent
    for n, e in expected.items():
        assert samples(db.db_path, n) == e
    for o in old:
        assert samples(db.db_path, o) == {}
    assert len(m.renames_since(0)) == 3, 'rename log written once per series'


def test_rename_while_ingest_keeps_writing(env):
    """Gateway posts keep landing (on both the new and, briefly, the old id) during a merge."""
    db, m = env
    m.chunk_rows = 10
    old = add_node(db, 'ab01-4', 120)  # 36 chunk boundaries for the writer to race
    new = add_node(db, 'Shop', 5, offset=0.5)
    stop = threading.Event()
    written = {'old': [], 'new': []}

    def writer():
        i = 0
        while not stop.is_set():
            ts = NOW + 10 + i
            db.insert_datapoint(new[0], 1000 + i, ts)
            written['new'].append(ts)
            if i < 30:  # a source still live for a moment
                db.insert_datapoint(old[0], 2000 + i, NOW + 0.25 + i)
                written['old'].append(NOW + 0.25 + i)
            i += 1
            time.sleep(0.001)

    t = threading.Thread(target=writer)
    t.start()
    try:
        m.execute_rename(m.plan_rename('ab01-4', 'Shop'), 'op')
    finally:
        stop.set()
        t.join()
    target = samples(db.db_path, new[0])
    for ts in written['new']:
        assert ts in target, 'no concurrently ingested sample may be lost'
    leftover = samples(db.db_path, old[0])
    # old-id samples written after the final sweep stay put (reported as still live), none vanish
    for ts in written['old']:
        assert ts in target or ts in leftover


# --------------------------------------------------------------------- clearing

def test_clear_range_is_inclusive_and_only_touches_its_series(env):
    db, m = env
    a, b, _ = add_node(db, 'n', 30)
    sa, sb = samples(db.db_path, a), samples(db.db_path, b)
    ts = sorted(sa)
    start, end = ts[5], ts[14]
    assert m.count_range([a], start, end) == 10
    res = m.clear_range([a], start, end)
    assert res['deleted'] == 10
    assert samples(db.db_path, a) == {t: v for t, v in sa.items() if not (start <= t <= end)}
    assert samples(db.db_path, b) == sb


def test_clear_open_ranges(env):
    db, m = env
    a = add_node(db, 'n', 20)[0]
    ts = sorted(samples(db.db_path, a))
    m.clear_range([a], None, ts[4])
    assert sorted(samples(db.db_path, a)) == ts[5:]
    m.clear_range([a], ts[15], None)
    assert sorted(samples(db.db_path, a)) == ts[5:15]
    with pytest.raises(DataError):
        m.clear_range([a], 10, 5)


def test_delete_series_removes_samples_metadata_and_policy(env):
    db, m = env
    a, b, _ = add_node(db, 'n', 10)
    m.set_policies({f'series:{a}': 5})
    m.delete_series([a])
    assert samples(db.db_path, a) == {} and meta(m, a) is None and m.get_policies() == {}
    assert len(samples(db.db_path, b)) == 10


# --------------------------------------------------------------------- split (undo a wrong merge)

def _wrong_merge_scene(db, m):
    """The 2026-11-29 mix-up: radio ab01-8 (the basement) was merged into the closet node.
    Before the gateway alias (T) each radio reported under its id; after, under its name."""
    T = NOW - 1000 * 60
    ab8 = add_node(db, 'ab01-8', 900, step=60.0)              # ends at NOW-60: shift to end before T
    ab7 = add_node(db, 'ab01-7', 900, step=60.0, offset=17.0)
    conn = sqlite3.connect(db.db_path)
    for sid in ab8 + ab7:
        conn.execute('UPDATE timeseries_data SET timestamp = timestamp - 1000 * 60 WHERE timeseries_id = ?', (sid,))
    conn.commit()
    conn.close()
    closet = add_node(db, 'Camper Plumbing Closet', 400, step=60.0, offset=5.0)   # after T, live under the alias
    base = add_node(db, 'Camper Basement', 400, step=60.0, offset=9.0)
    want = {
        'basement': {b: {**samples(db.db_path, a), **samples(db.db_path, b)} for a, b in zip(sorted(ab8), sorted(base))},
        'closet': {c: {**samples(db.db_path, a), **samples(db.db_path, c)} for a, c in zip(sorted(ab7), sorted(closet))},
    }
    last8 = max(max(samples(db.db_path, sid)) for sid in ab8)
    assert last8 <= T < min(min(samples(db.db_path, sid)) for sid in closet)
    m.execute_rename(m.plan_rename('ab01-8', 'Camper Plumbing Closet'), 'oops')   # the mistake
    return last8, want


def test_split_undoes_a_merge_into_the_wrong_node_exactly(env):
    db, m = env
    until, want = _wrong_merge_scene(db, m)
    plan = m.plan_split('Camper Plumbing Closet', 'Camper Basement', until)
    assert not plan['problems'] and plan['samples'] == 2700 and plan['overlap'] == 0
    assert sorted(mv['to_id'] for mv in plan['moves']) == sorted(want['basement'])
    r = m.execute_split(plan, 'fix')
    assert r['moved'] == 2700 and r['dropped_duplicates'] == 0
    m.execute_split(plan, 'fix')  # idempotent: a re-run moves nothing more
    for sid, e in want['basement'].items():
        assert samples(db.db_path, sid) == e, sid
    # then the right radio goes into the closet, through the ordinary merge
    m.execute_rename(m.plan_rename('ab01-7', 'Camper Plumbing Closet'), 'right')
    for sid, e in want['closet'].items():
        assert samples(db.db_path, sid) == e, sid
    assert {n['name'] for n in m.nodes()} == {'Camper Plumbing Closet', 'Camper Basement'}


@pytest.mark.parametrize('crash_at', [0, 3, 8])
def test_split_interrupted_then_recovered(env, monkeypatch, crash_at):
    db, m = env
    until, want = _wrong_merge_scene(db, m)
    plan = m.plan_split('Camper Plumbing Closet', 'Camper Basement', until)
    m.journal('op1', 'start', kind='split', title='Moving history', plan=plan)
    restore = crash_after(m, crash_at, monkeypatch)
    with pytest.raises(Crash):
        m.execute_split(plan, 'op1')
    restore()
    r = JobRunner(Maintenance(db.db_path, journal_path=m.journal_path))
    assert r.recover(sync=True) == ['op1']
    for sid, e in want['basement'].items():
        assert samples(db.db_path, sid) == e, sid
    assert m.operations()[0]['status'] == 'done'


def test_split_target_keeps_its_value_on_overlap_and_later_rows_stay(env):
    db, m = env
    a = add_node(db, 'A', 10)
    b = add_node(db, 'B', 10)            # same timestamps as A: every move collides
    until = sorted(samples(db.db_path, a[0]))[5]
    before_a, before_b = samples(db.db_path, a[0]), samples(db.db_path, b[0])
    plan = m.plan_split('A', 'B', until)
    assert plan['overlap'] == 18 and plan['samples'] == 18
    r = m.execute_split(plan)
    assert r['moved'] == 0 and r['dropped_duplicates'] == 18
    assert samples(db.db_path, b[0]) == before_b, 'target values win'
    assert samples(db.db_path, a[0]) == {t: v for t, v in before_a.items() if t > until}, 'later rows stay put'


def test_split_refuses_bad_plans(env):
    db, m = env
    add_node(db, 'A', 5)
    add_node(db, 'B', 5, measures={'temperature': '°C'})
    with pytest.raises(DataError):
        m.plan_split('nope', 'B', NOW)
    with pytest.raises(DataError):
        m.plan_split('A', 'nope', NOW)
    with pytest.raises(DataError):
        m.plan_split('A', 'B', 'yesterday')
    plan = m.plan_split('A', 'B', NOW)
    assert len(plan['problems']) == 3, plan['problems']   # unit clash + two measures B lacks
    with pytest.raises(DataError):
        m.execute_split(plan)
    with pytest.raises(DataError):
        JobRunner(m).split('A', 'B', NOW, sync=True)


# --------------------------------------------------------------------- extract (exact samples)

def _interleaved_scene(db, m):
    """Radio ab01-9 (not ours) was merged into the basement, whose own history
    interleaves with it in time: no time bound separates them."""
    mine = add_node(db, 'Camper Basement', 60, step=60.0)
    theirs = add_node(db, 'ab01-9', 20, step=60.0, offset=30.0)       # timestamps between ours
    want_mine = {sid: samples(db.db_path, sid) for sid in mine}
    want_theirs = {sid: samples(db.db_path, sid) for sid in theirs}
    metas = m.external_series()
    plan = {'moves': [{'from_id': f'camper_basement_{sid[len("ab01_9_"):]}', 'to_id': sid,
                       'timestamps': sorted(want_theirs[sid]), 'meta': {k: metas[sid][k] for k in
                       ('name', 'units', 'category', 'tags', 'description', 'gateway', 'node', 'node_id')}}
                      for sid in theirs], 'samples': 60}
    m.execute_rename(m.plan_rename('ab01-9', 'Camper Basement'), 'oops')    # the mistake
    assert all(meta(m, sid) is None for sid in theirs)
    return plan, want_mine, want_theirs


def test_extract_pulls_out_exactly_the_listed_samples(env):
    db, m = env
    plan, want_mine, want_theirs = _interleaved_scene(db, m)
    r = m.execute_extract(plan, 'fix')
    assert r['moved'] == 60 and r['dropped_duplicates'] == 0
    assert m.execute_extract(plan, 'fix')['moved'] == 0, 'idempotent'
    for sid, e in {**want_mine, **want_theirs}.items():
        assert samples(db.db_path, sid) == e, sid
    nodes = {n['name']: n for n in m.nodes()}
    assert set(nodes) == {'Camper Basement', 'ab01-9'} and nodes['ab01-9']['radios'] == ['ab01-9']


@pytest.mark.parametrize('crash_at', [0, 2, 5])
def test_extract_interrupted_then_recovered(env, monkeypatch, crash_at):
    db, m = env
    plan, want_mine, want_theirs = _interleaved_scene(db, m)
    m.journal('op1', 'start', kind='extract', title='Moving ab01-9 out', plan=plan)
    restore = crash_after(m, crash_at, monkeypatch)
    with pytest.raises(Crash):
        m.execute_extract(plan, 'op1')
    restore()
    assert JobRunner(Maintenance(db.db_path, journal_path=m.journal_path)).recover(sync=True) == ['op1']
    for sid, e in {**want_mine, **want_theirs}.items():
        assert samples(db.db_path, sid) == e, sid


def test_extract_target_keeps_its_own_value(env):
    db, m = env
    a = add_node(db, 'A', 6)
    b = add_node(db, 'B', 6)                       # same timestamps
    before_b = samples(db.db_path, b[0])
    ts = sorted(samples(db.db_path, a[0]))[:3]
    plan = {'moves': [{'from_id': a[0], 'to_id': b[0], 'timestamps': ts, 'meta': {'name': 'x', 'units': 'y'}}], 'samples': 3}
    r = m.execute_extract(plan)
    assert r == {'moved': 0, 'dropped_duplicates': 3, 'series': [{'from_id': a[0], 'to_id': b[0], 'moved': 0, 'dropped_duplicates': 3}]}
    assert samples(db.db_path, b[0]) == before_b and meta(m, b[0])['name'] != 'x', 'existing metadata untouched'
    assert len(samples(db.db_path, a[0])) == 3


# --------------------------------------------------------------------- delete node

def test_delete_node_spares_nodes_sharing_its_id_prefix(env):
    """`ab01` and `ab01-5` coexist on the live DB, and ab01-5's ids also start with
    `ab01_`: a node is resolved by its tag, never by an id prefix."""
    db, m = env
    gone = add_node(db, 'ab01', 12)
    keep = {sid: None for sid in add_node(db, 'ab01-5', 9) + add_node(db, 'Shop', 4)}
    for sid in keep:
        keep[sid] = samples(db.db_path, sid)
    plan = m.plan_delete_node('ab01')
    assert plan['series_ids'] == sorted(gone) and plan['samples'] == 36
    assert plan['first'] == NOW - 12 * 60 and plan['last'] == NOW - 60
    assert all(len(samples(db.db_path, sid)) == 12 for sid in gone), 'planning changes nothing'
    m.set_policies({'node:ab01': 30, f'series:{gone[0]}': 9, 'node:ab01-5': 7, '*': 365})
    r = m.delete_node('ab01', plan['series_ids'])
    assert r['deleted'] == 36 and r['node'] == 'ab01'
    for sid in gone:
        assert samples(db.db_path, sid) == {} and meta(m, sid) is None
    for sid, before in keep.items():
        assert samples(db.db_path, sid) == before and meta(m, sid) is not None
    assert m.get_policies() == {'node:ab01-5': 7, '*': 365}, "only the node's own policies go"
    assert {n['name'] for n in m.nodes()} == {'ab01-5', 'Shop'}


@pytest.mark.parametrize('bad', ['nope', '', None, 7])
def test_delete_node_rejects_unknown(env, bad):
    db, m = env
    add_node(db, 'a', 3)
    with pytest.raises(DataError):
        m.plan_delete_node(bad)


def test_delete_node_takes_samples_pushed_mid_delete(env, monkeypatch):
    """A live node keeps reporting: samples landing after the chunked clear must not
    outlive the metadata as an invisible orphan series."""
    db, m = env
    ids = add_node(db, 'live', 20)
    real_clear = Maintenance.clear_range

    def clear_then_push(self, *a, **k):
        r = real_clear(self, *a, **k)
        conn = sqlite3.connect(db.db_path)
        conn.executemany('INSERT INTO timeseries_data (timeseries_id, timestamp, value) VALUES (?, ?, ?)',
                         [(sid, NOW + 1, 1.0) for sid in ids])
        conn.commit()
        conn.close()
        return r
    monkeypatch.setattr(Maintenance, 'clear_range', clear_then_push)
    r = m.delete_node('live', m.plan_delete_node('live')['series_ids'])
    assert r['deleted'] == 63
    assert m.series_ids() == []


@pytest.mark.parametrize('crash_at', [0, 2, 5])
def test_delete_node_interrupted_then_recovered(env, monkeypatch, crash_at):
    db, m = env
    add_node(db, 'old', 15)
    keep = add_node(db, 'other', 5)
    before = {sid: samples(db.db_path, sid) for sid in keep}
    plan = m.plan_delete_node('old')
    m.journal('op1', 'start', kind='delete_node', title='Deleting node old', plan=plan)
    restore = crash_after(m, crash_at, monkeypatch)
    with pytest.raises(Crash):
        m.delete_node('old', plan['series_ids'])
    restore()
    # --- server restarts ---
    r = JobRunner(Maintenance(db.db_path, journal_path=m.journal_path))
    assert r.recover(sync=True) == ['op1']
    assert [n['name'] for n in m.nodes()] == ['other']
    assert all(samples(db.db_path, sid) == {} for sid in plan['series_ids'])
    assert {sid: samples(db.db_path, sid) for sid in keep} == before
    assert m.operations()[0]['status'] == 'done' and m.operations()[0]['resumed']


def test_delete_node_job_backs_up_first_and_journals_the_plan(env):
    db, m = env
    ids = add_node(db, 'n', 8)
    job = JobRunner(m).delete_node('n', backup=True, sync=True)
    assert job['status'] == 'done' and job['result']['deleted'] == 24, job
    bak = sqlite3.connect(m.backup_path)
    assert bak.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ?', (ids[0],)).fetchone()[0] == 8, \
        'the backup holds the node as it was'
    bak.close()
    start = next(e for e in m.read_journal() if e['event'] == 'start')
    assert start['kind'] == 'delete_node' and start['plan']['series_ids'] == sorted(ids)


# --------------------------------------------------------------------- retention

def test_policy_validation(env):
    _, m = env
    for bad in [{'*': 0}, {'*': -1}, {'*': True}, {'*': 'x'}, {'nodes:x': 5}, {'*': 40000}]:
        with pytest.raises(DataError):
            m.set_policies(bad)
    m.set_policies({'*': None, 'node:a': 30})
    assert m.get_policies() == {'node:a': 30}, 'keep-forever default is the absence of a row'


def test_effective_retention_precedence(env):
    db, m = env
    a1, a2, _ = add_node(db, 'a', 2)
    b1 = add_node(db, 'b', 2)[0]
    m.set_policies({'*': 365, 'node:a': 30, f'series:{a2}': None})
    eff = m.effective_retention()
    assert eff[a1] == 30 and eff[a2] is None and eff[b1] == 365


def test_prune_deletes_strictly_older_than_cutoff(env, monkeypatch):
    db, m = env
    a, b, c = add_node(db, 'a', 100, step=DAY / 4)   # ~25 days of data
    m.set_policies({'node:a': 10, f'series:{c}': None})
    sa = samples(db.db_path, a)
    cutoff = NOW - 10 * DAY
    plan = m.plan_prune(now=NOW)
    assert {p['series_id'] for p in plan} == {a, b}
    res = m.prune(plan=plan)
    assert samples(db.db_path, a) == {t: v for t, v in sa.items() if t >= cutoff}
    assert len(samples(db.db_path, c)) == 100, 'keep-forever override untouched'
    assert res['deleted'] == sum(1 for t in sa if t < cutoff) * 2
    assert m.plan_prune(now=NOW) == [] and m.prune(now=NOW)['deleted'] == 0, 'idempotent'


def test_prune_interrupted_then_rerun(env, monkeypatch):
    db, m = env
    a = add_node(db, 'a', 200, step=DAY / 10)[0]
    m.set_policies({'*': 5})
    keep = {t: v for t, v in samples(db.db_path, a).items() if t >= NOW - 5 * DAY}
    restore = crash_after(m, 2, monkeypatch)
    with pytest.raises(Crash):
        m.prune(now=NOW)
    restore()
    m.prune(now=NOW)
    assert samples(db.db_path, a) == keep


# --------------------------------------------------------------------- backups

def test_backup_keeps_exactly_one_copy(env):
    db, m = env
    add_node(db, 'a', 50)
    b1 = m.backup(reason='first')
    assert os.path.exists(m.backup_path) and b1['reason'] == 'first'
    add_node(db, 'b', 5)
    m.backup(reason='second')
    files = sorted(os.listdir(os.path.dirname(m.backup_path)))
    assert [f for f in files if '.bak' in f] == ['ts.db.bak', 'ts.db.bak.json']
    conn = sqlite3.connect(m.backup_path)
    assert conn.execute('SELECT COUNT(*) FROM timeseries_data').fetchone()[0] == 165, 'latest state'
    assert conn.execute('PRAGMA quick_check').fetchone()[0] == 'ok'
    assert m.backup_info()['reason'] == 'second'


def test_backup_refused_without_disk_space(env, monkeypatch):
    db, m = env
    add_node(db, 'a', 5)
    m.backup(reason='good')
    from timeseries import maintenance as mod

    class Usage:
        free, total, used = 10, 100, 90
    monkeypatch.setattr(mod.shutil, 'disk_usage', lambda p: Usage)
    with pytest.raises(DataError, match='disk space'):
        m.backup(reason='bad')
    assert m.backup_info()['reason'] == 'good', 'previous backup untouched'
    assert not os.path.exists(m.backup_path + '.tmp')


def test_failed_backup_keeps_previous_and_cleans_up(env, monkeypatch):
    db, m = env
    add_node(db, 'a', 5)
    m.backup(reason='good')
    real_connect = sqlite3.connect

    class Boom:
        def __init__(self, conn):
            self.conn = conn

        def backup(self, *a, **k):
            raise sqlite3.OperationalError('disk I/O error')

        def __getattr__(self, name):
            return getattr(self.conn, name)
    from timeseries import maintenance as mod
    monkeypatch.setattr(mod.sqlite3, 'connect', lambda path, *a, **k: Boom(real_connect(path, *a, **k)) if path == db.db_path else real_connect(path, *a, **k))
    with pytest.raises(sqlite3.OperationalError):
        m.backup(reason='bad')
    monkeypatch.setattr(mod.sqlite3, 'connect', real_connect)
    assert m.backup_info()['reason'] == 'good'
    assert not os.path.exists(m.backup_path + '.tmp')


# --------------------------------------------------------------------- journal

def test_journal_folds_ops_and_survives_a_torn_line(env):
    _, m = env
    m.journal('a', 'start', kind='rename', title='A', plan={'x': 1})
    m.journal('a', 'done', result={'moved': 3})
    m.journal('b', 'start', kind='clear', title='B')
    with open(m.journal_path, 'a') as f:
        f.write('{"op_id": "c", "event": "sta')  # crash mid-write
    ops = {o['op_id']: o for o in m.operations()}
    assert ops['a']['status'] == 'done' and ops['a']['result'] == {'moved': 3}
    assert ops['b']['status'] == 'running'
    assert [o['op_id'] for o in m.incomplete_operations()] == ['b']


def test_journal_compaction_keeps_the_newest(env, monkeypatch):
    _, m = env
    from timeseries import maintenance as mod
    monkeypatch.setattr(mod, 'JOURNAL_KEEP', 10)
    for i in range(30):
        m.journal(f'op{i}', 'done')
    m.compact_journal()
    lines = open(m.journal_path).read().splitlines()
    assert len(lines) == 10 and json.loads(lines[-1])['op_id'] == 'op29'


# --------------------------------------------------------------------- jobs

def test_job_runs_backup_then_journals_plan_then_result(env):
    db, m = env
    add_node(db, 'ab01-4', 10)
    r = JobRunner(m)
    job = r.rename('ab01-4', 'Shop', backup=True, sync=True)
    done = r.get(job['id'])
    assert done['status'] == 'done' and [s['state'] for s in done['steps']] == ['done', 'done']
    events = [e for e in m.read_journal() if e['op_id'] == job['id']]
    assert [e['event'] for e in events] == ['start', 'done']
    assert events[0]['plan']['moves'] and events[0]['backup'] == m.backup_path
    assert m.backup_info()['op_id'] == job['id']
    conn = sqlite3.connect(m.backup_path)
    assert conn.execute("SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id LIKE 'ab01_4_%'").fetchone()[0] == 30, \
        'the backup is the state BEFORE the change'


def test_one_job_at_a_time(env):
    _, m = env
    r = JobRunner(m)
    gate = threading.Event()
    r.start('x', 'Slow', lambda op_id, progress: gate.wait(5))
    with pytest.raises(DataError, match='running'):
        r.start('y', 'Other', lambda op_id, progress: None)
    gate.set()
    for _ in range(100):
        if not r.busy():
            break
        time.sleep(0.01)
    assert not r.busy()


def test_failed_job_is_journaled(env):
    _, m = env
    r = JobRunner(m)

    def boom(op_id, progress):
        raise RuntimeError('kaboom')
    job = r.start('x', 'Boom', boom, sync=True)
    assert r.get(job['id'])['status'] == 'failed' and 'kaboom' in r.get(job['id'])['error']
    assert m.operations()[0]['status'] == 'failed'


def test_recover_resumes_an_interrupted_rename_once(env, monkeypatch):
    db, m = env
    old = add_node(db, 'ab01-4', 30)
    before = {sid: samples(db.db_path, sid) for sid in old}
    plan = m.plan_rename('ab01-4', 'Shop')
    m.journal('op1', 'start', kind='rename', title='Renaming ab01-4 → Shop', plan=plan)
    restore = crash_after(m, 2, monkeypatch)
    with pytest.raises(Crash):
        m.execute_rename(plan, 'op1')
    restore()
    # --- server restarts ---
    r = JobRunner(Maintenance(db.db_path, journal_path=m.journal_path))
    assert r.recover(sync=True) == ['op1']
    for sid in old:
        assert samples(db.db_path, 'shop_' + sid[len('ab01_4_'):]) == before[sid]
    assert m.operations()[0]['status'] == 'done' and m.operations()[0]['resumed']
    assert r.recover(sync=True) == [], 'nothing left to resume'


def test_recover_gives_up_after_a_second_interruption(env):
    _, m = env
    m.journal('op1', 'start', kind='rename', title='x', plan={'moves': []})
    m.journal('op1', 'resumed', kind='rename', title='x', plan={'moves': []})
    assert JobRunner(m).recover(sync=True) == []
    assert m.operations()[0]['status'] == 'interrupted'


def test_recover_marks_interrupted_prune(env):
    _, m = env
    m.journal('p', 'start', kind='prune', title='Nightly retention', plan={})
    assert JobRunner(m).recover(sync=True) == []
    assert m.operations()[0]['status'] == 'interrupted'


# --------------------------------------------------------------------- schedule

@pytest.mark.parametrize('now,expected', [
    (datetime(2026, 11, 29, 1, 0), datetime(2026, 11, 29, 3, 30)),
    (datetime(2026, 11, 29, 3, 30), datetime(2026, 11, 30, 3, 30)),
    (datetime(2026, 11, 29, 23, 59), datetime(2026, 11, 30, 3, 30)),
])
def test_next_prune_time(now, expected):
    assert next_prune_time(now) == expected


def test_nightly_run_prunes_only_with_policies(env, monkeypatch):
    db, m = env
    add_node(db, 'a', 50, step=DAY)
    r = JobRunner(m)
    monkeypatch.setattr(r, 'prune', lambda **kw: r.start('prune', 'Nightly', lambda op_id, p: m.prune(now=NOW), sync=True))
    r.run_scheduled(sleep=lambda s: None)
    assert len(samples(db.db_path, f'a_{SENSOR}_temperature')) == 50, 'no policy: keep everything'
    m.set_policies({'*': 7})
    r.run_scheduled(sleep=lambda s: None)
    left = samples(db.db_path, f'a_{SENSOR}_temperature')
    assert 0 < len(left) < 50 and min(left) >= NOW - 7 * DAY
