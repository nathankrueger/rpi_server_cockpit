"""
The list of weather-station sources (timeseries/sources.py) and its routes:
any number of Ambient Weather / Weather Underground connections, each its
own file under config/sources/. Adding one through POST /api/sources (keys
tried first, nothing left behind when refused, numbered ids), its own name,
listing, removing (stops it, deletes its keys, keeps its series), loading the
folder, a broken file, and moving the first version's single files over.
Uses the fake services from tests/test_ambient_weather.py and
tests/test_wunderground.py.
"""
import json
import os
import stat
import time

import pytest

from tests.test_ambient_weather import APP, API, MAC, FakeAWN, device
from tests.test_wunderground import KEY, SID, FakeWU
from utils import ambient_weather as awn
from utils import wunderground as wu


@pytest.fixture
def fakes(monkeypatch):
    a, w = FakeAWN(), FakeWU()
    monkeypatch.setattr(awn, 'API_BASE', a.base)
    monkeypatch.setattr(awn, 'MIN_INTERVAL_S', 0)
    monkeypatch.setattr(wu, 'API_BASE', w.base)
    monkeypatch.setattr(wu, 'MIN_INTERVAL_S', 0)
    yield a, w
    a.close()
    w.close()


@pytest.fixture
def env(fakes, timeseries_env, tmp_path):
    """(registry on a temp folder, db, client); the registry is the process's."""
    from timeseries import sources
    client, db = timeseries_env
    reg = sources.SourceRegistry(lambda: db, directory=str(tmp_path / 'sources')).load()
    sources.set_registry(reg)
    yield reg, db, client
    for src in reg.list():
        src.stop()
    sources.set_registry(None)


def _no_secrets(text):
    for secret in (APP, API, KEY):
        assert secret not in text


def test_nothing_is_listed_at_first(env):
    reg, _db, client = env
    r = client.get('/api/sources')
    assert r.status_code == 200
    body = r.get_json()
    assert body['sources'] == []
    assert [t['type'] for t in body['types']] == ['ambient', 'wunderground']
    assert not os.path.exists(reg.directory)                   # nothing written until something's added


def test_adding_sources_numbers_them_and_keeps_keys_private(env, fakes):
    reg, _db, client = env
    r = client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API})
    assert r.status_code == 201
    st = r.get_json()
    assert (st['id'], st['type'], st['label'], st['name'], st['configured']) == \
        ('ambient', 'ambient', 'Ambient Weather', None, True)
    path = os.path.join(reg.directory, 'ambient.json')
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert json.load(open(path))['type'] == 'ambient'
    # a second account, named, and a Weather Underground key
    r = client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API,
                                          'name': '  Cabin   station '})
    assert r.status_code == 201 and r.get_json()['id'] == 'ambient-2' and r.get_json()['name'] == 'Cabin station'
    r = client.post('/api/sources', json={'type': 'wunderground', 'api_key': KEY, 'stations': {SID: {}}})
    assert r.status_code == 201 and r.get_json()['id'] == 'wunderground'
    listed = client.get('/api/sources')
    _no_secrets(listed.get_data(as_text=True))
    assert [s['id'] for s in listed.get_json()['sources']] == ['ambient', 'ambient-2', 'wunderground']
    assert client.get('/api/sources/ambient-2').get_json()['name'] == 'Cabin station'


def test_refused_or_incomplete_adds_leave_nothing_behind(env):
    reg, _db, client = env
    r = client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': 'wrong'})
    assert r.status_code == 400 and 'API key' in r.get_json()['error']
    r = client.post('/api/sources', json={'type': 'ambient'})
    assert r.status_code == 400 and 'both keys' in r.get_json()['error']
    r = client.post('/api/sources', json={'type': 'wunderground', 'api_key': KEY})
    assert r.status_code == 400 and 'station ID' in r.get_json()['error']
    r = client.post('/api/sources', json={'type': 'wunderground', 'api_key': 'nope', 'stations': {SID: {}}})
    assert r.status_code == 400
    r = client.post('/api/sources', json={'type': 'barometer'})
    assert r.status_code == 400
    r = client.post('/api/sources', data='nope', content_type='application/json')
    assert r.status_code == 400
    assert client.get('/api/sources').get_json()['sources'] == []
    assert not os.path.isdir(reg.directory) or os.listdir(reg.directory) == []
    # the refused tries didn't use up ids
    r = client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API})
    assert r.get_json()['id'] == 'ambient'


def test_a_source_name_can_be_set_and_cleared(env):
    _reg, _db, client = env
    client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API})
    r = client.put('/api/sources/ambient', json={'name': 'Home'})
    assert r.get_json()['name'] == 'Home'
    r = client.put('/api/sources/ambient', json={'name': 'x' * 41})
    assert r.status_code == 400
    r = client.put('/api/sources/ambient', json={'name': ''})
    assert r.get_json()['name'] is None


def test_two_accounts_record_their_stations_as_their_own_nodes(env, fakes):
    reg, db, client = env
    a, _w = fakes
    a.devices = [device(), device(mac='00:0E:C6:20:0F:7C', name='Cabin WS-2902')]
    client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API})
    src = reg.get('ambient')
    src.poll_once()
    assert db.list_external_timeseries() == []              # nothing until readings are picked
    devices = {d['id']: d for d in src.status()['devices']}
    assert devices[MAC]['node'] == 'Kalispell PWS' and devices['00:0E:C6:20:0F:7C']['node'] == 'Cabin WS-2902'
    client.put('/api/sources/ambient', json={'devices': {MAC: {'fields': ['tempf']},
                                                         '00:0E:C6:20:0F:7C': {'fields': ['tempf'], 'node': 'Cabin'}}})
    src.poll_once()
    assert sorted(m['id'] for m in db.list_external_timeseries()) == \
        ['cabin_outdoor_temperature', 'kalispell_pws_outdoor_temperature']


def test_removing_a_source_stops_it_and_deletes_its_keys(env, fakes):
    reg, db, client = env
    client.post('/api/sources', json={'type': 'wunderground', 'api_key': KEY, 'stations': {SID: {'fields': ['temp']}}})
    src = reg.get('wunderground')
    src.poll_once()
    assert [m['id'] for m in db.list_external_timeseries()] == ['kmtdad123_outdoor_temperature']
    reg.start()
    assert src._thread.is_alive()
    r = client.delete('/api/sources/wunderground')
    assert r.status_code == 200
    src._thread.join(2)
    assert not src._thread.is_alive()                       # its poller ended
    assert not os.path.exists(src.config_path)              # the key is gone
    assert client.get('/api/sources/wunderground').status_code == 404
    assert client.delete('/api/sources/wunderground').status_code == 404
    assert [m['id'] for m in db.list_external_timeseries()] == ['kmtdad123_outdoor_temperature']   # data stays
    r = client.delete('/api/sources/ambient', headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403


def test_loading_the_folder_and_a_broken_file(env, tmp_path):
    from timeseries import sources
    reg, db, _client = env
    os.makedirs(reg.directory)
    with open(os.path.join(reg.directory, 'wunderground-3.json'), 'w') as f:
        json.dump({'type': 'wunderground', 'api_key': KEY, 'enabled': False, 'stations': {SID: {}}}, f)
    with open(os.path.join(reg.directory, 'ambient.json'), 'w') as f:
        f.write('{"type": "ambient", oops')
    with open(os.path.join(reg.directory, 'notes.txt'), 'w') as f:
        f.write('ignored')
    with open(os.path.join(reg.directory, 'Bad Name.json'), 'w') as f:
        f.write('{}')
    again = sources.SourceRegistry(lambda: db, directory=reg.directory).load()
    listed = {s.source_id: s for s in again.list()}
    assert list(listed) == ['ambient', 'wunderground-3']
    st = listed['ambient'].status()
    assert st['config_error'] and 'valid JSON' in st['config_error'] and not st['configured']
    assert listed['wunderground-3'].status()['configured']
    assert again._new_id('wunderground') == 'wunderground'   # the next one fills the first free id


def test_the_first_versions_files_move_into_the_folder(fakes, timeseries_env, tmp_path):
    from timeseries import sources
    _client, db = timeseries_env
    legacy = tmp_path / 'config'
    legacy.mkdir()
    (legacy / 'ambient_weather.json').write_text(json.dumps(
        {'enabled': True, 'application_key': APP, 'api_key': API, 'devices': {MAC: {'fields': ['tempf']}}}))
    (legacy / 'wunderground.json').write_text('not json')   # left alone
    reg = sources.SourceRegistry(lambda: db, directory=str(legacy / 'sources'), legacy_dir=str(legacy)).load()
    assert [s.source_id for s in reg.list()] == ['ambient']
    moved = json.load(open(legacy / 'sources' / 'ambient.json'))
    assert moved == {'type': 'ambient', 'enabled': True, 'application_key': APP, 'api_key': API,
                     'devices': {MAC: {'fields': ['tempf']}}}
    assert stat.S_IMODE(os.stat(legacy / 'sources' / 'ambient.json').st_mode) == 0o600
    assert not (legacy / 'ambient_weather.json').exists()
    assert (legacy / 'wunderground.json').read_text() == 'not json'
    src = reg.get('ambient')
    src.poll_once()                                         # it keeps recording what it recorded
    assert [m['id'] for m in db.list_external_timeseries()] == ['kalispell_pws_outdoor_temperature']
    again = sources.SourceRegistry(lambda: db, directory=str(legacy / 'sources'), legacy_dir=str(legacy)).load()
    assert [s.source_id for s in again.list()] == ['ambient']   # migrating twice changes nothing


def test_a_migrated_station_keeps_its_existing_node(fakes, timeseries_env, tmp_path):
    """The live install: its station's series are under "Weather station";
    the new naming applies to new stations only."""
    from timeseries import sources
    _client, db = timeseries_env
    db.register_external_timeseries('weather_station_outdoor_temperature', 'Weather station Outdoor Temperature',
                                    '°F', tags=['Weather station'], gateway='ambient-weather',
                                    node='Weather station', node_id=MAC)
    legacy = tmp_path / 'config'
    legacy.mkdir()
    (legacy / 'ambient_weather.json').write_text(json.dumps(
        {'enabled': True, 'application_key': APP, 'api_key': API, 'devices': {MAC: {'fields': ['tempf']}}}))
    reg = sources.SourceRegistry(lambda: db, directory=str(legacy / 'sources'), legacy_dir=str(legacy)).load()
    reg.get('ambient').poll_once()
    assert db.query_latest('weather_station_outdoor_temperature', 1)
    assert [m['id'] for m in db.list_external_timeseries()] == ['weather_station_outdoor_temperature']
    dev = reg.get('ambient').status()['devices'][0]
    assert dev['node'] == 'Weather station' and dev['node_fixed'] and dev['setup']


def test_station_names_are_made_valid_node_names():
    from timeseries.station_source import node_name
    assert node_name('Many Lakes WS-2000') == 'Many Lakes WS-2000'
    assert node_name('Café ☀ (north) #2') == 'Cafe north 2'
    assert node_name('   ') == '' and node_name(None) == '' and node_name('☀☀') == ''
    long = node_name('The quite long name of a weather station by the lake')
    assert len(long) <= 32 and long == 'The quite long name of a weather'
    assert node_name('Abcdefghijklmnopqrstuvwxyz0123456789') == 'Abcdefghijklmnopqrstuvwxyz012345'
    assert node_name('Station - ', 32) == 'Station'


def test_a_station_without_a_name_is_a_weather_station(env, fakes):
    reg, db, client = env
    a, _w = fakes
    a.devices = [device(name=None)]
    client.post('/api/sources', json={'type': 'ambient', 'application_key': APP, 'api_key': API,
                                      'devices': {MAC: {'fields': ['tempf']}}})
    reg.get('ambient').poll_once()
    assert [m['id'] for m in db.list_external_timeseries()] == ['weather_station_outdoor_temperature']
