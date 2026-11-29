"""
Explicit node identity: the gateway sends `node` (published name) and
`node_id` (radio id) on every datapoint, the dashboard stores them as
columns, and history posted before that is backfilled from the gateway's
fixed tag layout `[name, class, lora|local(, radio_id)]`.

This is what tells the Data dialog which radio a node really is, so a merge
of two different radios (the 2026-11-29 ab01-8 -> closet mix-up) is flagged.
"""
import json
import sqlite3

import pytest

from timeseries.db import TimeseriesDB, migrate_node_identity
from timeseries.maintenance import Maintenance
from tests.test_data_maintenance import NOW, SENSOR, add_node


def _identity(db_path, sid):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute('SELECT node, node_id FROM external_timeseries WHERE id = ?', (sid,)).fetchone()
    finally:
        conn.close()


def _legacy_db(path):
    """An external_timeseries table as it was before the identity columns."""
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE external_timeseries (id TEXT PRIMARY KEY, name TEXT NOT NULL, units TEXT NOT NULL DEFAULT '',
                    category TEXT NOT NULL DEFAULT 'External', tags TEXT NOT NULL DEFAULT '[]',
                    description TEXT NOT NULL DEFAULT '', gateway TEXT DEFAULT NULL)''')
    rows = [
        ('ab01_8_bme_temperature', 'ab01-8 Temperature', ['ab01-8', 'bme', 'lora']),                    # unaliased: name IS the radio
        ('camper_basement_bme_temperature', 'Camper Basement Temperature', ['Camper Basement', 'bme', 'lora', 'ab01-8']),
        ('gw_cpu_temp', 'Gateway CPU', ['gw', 'cpu', 'local']),                                        # the gateway's own sensors
        ('garage_temp', 'Garage Temp', ['garage']),                                                    # some other ingest client
        ('weird_x', 'Weird', ['Other', 'bme', 'lora', 'r1']),                                          # id not built from its name
        ('broken_x', 'Broken', 'not json'),
    ]
    for sid, name, tags in rows:
        conn.execute('INSERT INTO external_timeseries (id, name, units, tags) VALUES (?, ?, ?, ?)',
                     (sid, name, '°F', tags if isinstance(tags, str) else json.dumps(tags)))
    conn.commit()
    conn.close()


def test_migration_adds_columns_and_backfills_from_the_gateway_tag_layout(tmp_path):
    path = str(tmp_path / 'ts.db')
    _legacy_db(path)
    TimeseriesDB(path)  # runs the migration
    assert _identity(path, 'ab01_8_bme_temperature') == ('ab01-8', 'ab01-8')
    assert _identity(path, 'camper_basement_bme_temperature') == ('Camper Basement', 'ab01-8')
    assert _identity(path, 'gw_cpu_temp') == ('gw', 'gw')
    for sid in ('garage_temp', 'weird_x', 'broken_x'):
        assert _identity(path, sid) == (None, None), sid
    conn = sqlite3.connect(path)
    assert migrate_node_identity(conn) == 0, 'idempotent: nothing left it can fill'
    conn.close()


def test_backfill_never_overwrites_an_explicit_identity(tmp_path):
    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    db.register_external_timeseries('patio_bme_t', 'Patio T', '°F', tags=['Patio', 'bme', 'lora', 'wrong-tag'],
                                    node='Patio', node_id='ab01-7')
    conn = sqlite3.connect(db.db_path)
    migrate_node_identity(conn)
    conn.commit()
    conn.close()
    assert _identity(db.db_path, 'patio_bme_t') == ('Patio', 'ab01-7')


def test_register_upserts_without_clobbering_identity(tmp_path):
    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    db.register_external_timeseries('patio_bme_t', 'Patio T', '°F', tags=['Patio', 'bme', 'lora', 'ab01-7'],
                                    node='Patio', node_id='ab01-7')
    # an older gateway (no identity fields) keeps posting: the stored identity survives
    db.register_external_timeseries('patio_bme_t', 'Patio Temperature', '°C', tags=['Patio', 'bme', 'lora'])
    meta = db.get_external_timeseries('patio_bme_t')
    assert (meta['name'], meta['units'], meta['tags']) == ('Patio Temperature', '°C', ['Patio', 'bme', 'lora'])
    assert (meta['node'], meta['node_id']) == ('Patio', 'ab01-7')
    # a newer value replaces it
    db.register_external_timeseries('patio_bme_t', 'Patio T', '°F', tags=[], node='Patio', node_id='ab01-9')
    assert _identity(db.db_path, 'patio_bme_t') == ('Patio', 'ab01-9')
    assert [m['node_id'] for m in db.list_external_timeseries()] == ['ab01-9']


def test_ingest_stores_identity_and_validates_it(timeseries_env):
    client, db = timeseries_env
    dp = {'id': 'camper_basement_bme_temperature', 'name': 'Camper Basement Temperature', 'units': '°F', 'value': 50.5,
          'tags': ['Camper Basement', 'bme', 'lora', 'ab01-8'], 'node': 'Camper Basement', 'node_id': 'ab01-8'}
    assert client.post('/api/timeseries/ingest', json={'datapoints': [dp]}).status_code == 200
    assert _identity(db.db_path, dp['id']) == ('Camper Basement', 'ab01-8')
    single = {**dp, 'id': 'camper_basement_bme_humidity', 'name': 'Camper Basement Humidity'}
    assert client.post('/api/timeseries/ingest', json=single).status_code == 200
    assert _identity(db.db_path, single['id']) == ('Camper Basement', 'ab01-8')
    for bad in ({'node_id': 7}, {'node_id': ''}, {'node': ['x']}, {'node_id': 'x' * 129}):
        r = client.post('/api/timeseries/ingest', json={'datapoints': [{**dp, 'id': 'zz_bad_t', **bad}]})
        assert r.status_code == 400, bad
        assert client.post('/api/timeseries/ingest', json={**dp, 'id': 'zz_bad_t', **bad}).status_code == 400, bad
    assert db.get_external_timeseries('zz_bad_t') is None, 'a refused point registers nothing'


# --------------------------------------------------------------------- Data dialog

@pytest.fixture
def env(tmp_path):
    db = TimeseriesDB(str(tmp_path / 'ts.db'))
    return db, Maintenance(db.db_path, chunk_rows=7)


def _set_identity(db, node, node_id):
    conn = sqlite3.connect(db.db_path)
    conn.execute('UPDATE external_timeseries SET node = ?, node_id = ? WHERE tags LIKE ?', (node, node_id, f'["{node}"%'))
    conn.commit()
    conn.close()


def test_nodes_report_their_radios(env):
    db, m = env
    add_node(db, 'ab01-5', 3)                    # unaliased, posted before identity existed: backfill rule
    add_node(db, 'Camper Basement', 3)
    _set_identity(db, 'Camper Basement', 'ab01-8')
    add_node(db, 'Mystery', 3)                   # no identity at all
    _set_identity(db, 'Mystery', None)
    conn = sqlite3.connect(db.db_path)
    migrate_node_identity(conn)
    conn.commit()
    conn.close()
    nodes = {n['name']: n for n in m.nodes()}
    assert nodes['Camper Basement']['radios'] == ['ab01-8'] and nodes['Camper Basement']['radio_ids'] == ['ab01-8']
    assert nodes['ab01-5']['radios'] == ['ab01-5'] and nodes['ab01-5']['radio_ids'] == [], 'its name is its radio id'
    assert nodes['Mystery']['radios'] == ['Mystery'], 'add_node tags follow the gateway layout, so even this backfills'


def test_explicit_node_wins_over_the_first_tag(env):
    db, m = env
    db.register_external_timeseries('shop_bme_t', 'Shop T', '°F', tags=['something else', 'bme', 'lora'], node='Shop', node_id='ab01-4')
    assert [n['name'] for n in m.nodes()] == ['Shop']


def test_merge_across_radios_warns_and_same_radio_does_not(env):
    db, m = env
    add_node(db, 'ab01-8', 5)
    add_node(db, 'Camper Plumbing Closet', 5, offset=1.0)
    add_node(db, 'Camper Basement', 5, offset=2.0)
    _set_identity(db, 'ab01-8', 'ab01-8')
    _set_identity(db, 'Camper Plumbing Closet', 'ab01-7')
    _set_identity(db, 'Camper Basement', 'ab01-8')
    wrong = m.plan_rename('ab01-8', 'Camper Plumbing Closet')
    assert wrong['warnings'] == ['Different radios: ab01-8 is radio ab01-8, Camper Plumbing Closet is radio ab01-7']
    assert not wrong['problems'], 'a warning, not a refusal: a replaced sensor is a legitimate merge'
    right = m.plan_rename('ab01-8', 'Camper Basement')
    assert right['warnings'] == [] and right['from_radios'] == right['to_radios'] == ['ab01-8']


def test_rename_carries_the_radio_id_and_relabel_updates_the_node(env):
    db, m = env
    ids = add_node(db, 'ab01-5', 4)
    _set_identity(db, 'ab01-5', 'ab01-5')
    m.execute_rename(m.plan_rename('ab01-5', 'Porch'), 'op')
    meta = m.external_series()[f'porch_{SENSOR}_temperature']
    assert (meta['node'], meta['node_id']) == ('Porch', 'ab01-5')
    m.execute_rename(m.plan_rename('Porch', 'PORCH'), 'op2')  # same ids: relabel
    meta = m.external_series()[f'porch_{SENSOR}_temperature']
    assert (meta['node'], meta['node_id']) == ('PORCH', 'ab01-5')
    assert [n['name'] for n in m.nodes()] == ['PORCH']
    assert all(_identity(db.db_path, sid) is None for sid in ids)
