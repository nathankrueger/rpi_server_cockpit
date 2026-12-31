"""Cross-device UI state store (utils/ui_state.py, /api/ui_state), the
batched service status (get_services_info) and the service log route."""
import json
import subprocess

import pytest


@pytest.fixture
def store(tmp_path):
    from utils import ui_state
    path = tmp_path / 'ui_state.json'
    ui_state._reset_for_tests(str(path))
    yield ui_state, path
    ui_state._reset_for_tests(ui_state.STATE_FILE)


def test_empty_store(client, store):
    resp = client.get('/api/ui_state')
    assert resp.status_code == 200
    assert resp.get_json() == {'revision': 0, 'values': {}, 'updated': {}}


def test_set_remove_and_revision(client, store):
    _, path = store
    r = client.post('/api/ui_state', json={'set': {'chartConfigs': '[]', 'cockpit.layout.dashboard.services': '{"order":["a"]}'}})
    assert r.status_code == 200 and r.get_json()['revision'] == 1
    assert sorted(r.get_json()['changed']) == ['chartConfigs', 'cockpit.layout.dashboard.services']
    # unchanged values don't bump the revision
    r = client.post('/api/ui_state', json={'set': {'chartConfigs': '[]'}})
    assert r.get_json() == {'success': True, 'revision': 1, 'changed': []}
    r = client.post('/api/ui_state', json={'remove': ['chartConfigs', 'never-set']})
    assert r.get_json()['revision'] == 2 and r.get_json()['changed'] == ['chartConfigs']
    state = client.get('/api/ui_state').get_json()
    assert state['values'] == {'cockpit.layout.dashboard.services': '{"order":["a"]}'}
    assert set(state['updated']) == {'cockpit.layout.dashboard.services'}
    # persisted to disk atomically (no stray temp file)
    on_disk = json.loads(path.read_text())
    assert on_disk['revision'] == 2 and on_disk['values'] == state['values']
    assert not (path.parent / (path.name + '.tmp')).exists()


def test_survives_reload_from_disk(client, store):
    ui_state, path = store
    client.post('/api/ui_state', json={'set': {'selectedSensors': '["a","b"]'}})
    ui_state._reset_for_tests(str(path))  # drop the in-memory copy
    assert client.get('/api/ui_state').get_json()['values'] == {'selectedSensors': '["a","b"]'}


@pytest.mark.parametrize('body', [
    {'set': {'bad key!': 'x'}},
    {'set': {'k': 5}},
    {'set': ['k']},
    {'remove': 'k'},
    {'set': {'k' * 201: 'x'}},
    [],
    None,
])
def test_rejects_bad_requests_without_partial_writes(client, store, body):
    client.post('/api/ui_state', json={'set': {'keep': 'me'}})
    if body is None:
        resp = client.post('/api/ui_state', data='not json', content_type='text/plain')
    else:
        resp = client.post('/api/ui_state', json=body)
    assert resp.status_code == 400
    assert client.get('/api/ui_state').get_json()['values'] == {'keep': 'me'}


def test_size_limits(client, store):
    ui_state, _ = store
    big = 'x' * (ui_state.MAX_VALUE_CHARS + 1)
    assert client.post('/api/ui_state', json={'set': {'k': big}}).status_code == 400


def test_unreadable_file_starts_empty(client, store):
    ui_state, path = store
    path.write_text('{not json')
    ui_state._reset_for_tests(str(path))
    assert client.get('/api/ui_state').get_json()['values'] == {}


def test_ui_state_writes_are_cross_site_guarded(client, store):
    resp = client.post('/api/ui_state', json={'set': {'k': 'v'}}, headers={'Sec-Fetch-Site': 'cross-site'})
    assert resp.status_code == 403


# --- batched service status ---------------------------------------------------

SHOW_OUTPUT = """Id=a.service
LoadState=loaded
ActiveState=active
SubState=running
MainPID=0
NRestarts=2
ActiveEnterTimestampMonotonic=5000000
Result=success

Id=b.service
LoadState=loaded
ActiveState=inactive
SubState=dead
MainPID=0
NRestarts=0
ActiveEnterTimestampMonotonic=0
Result=exit-code
"""


def test_get_services_info_parses_one_call(monkeypatch):
    from utils import service_utils
    calls = []

    def fake_run(cmd, **kw):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, stdout=SHOW_OUTPUT, stderr='')

    monkeypatch.setattr(service_utils, '_run', fake_run)
    monkeypatch.setattr(service_utils.psutil, 'boot_time', lambda: 1000.0)
    info = service_utils.get_services_info(['a', 'b'])
    assert len(calls) == 1 and calls[0][:2] == ['systemctl', 'show'] and calls[0][-2:] == ['a', 'b']
    assert info['a'] == {'running': True, 'memory_bytes': None, 'state': 'active', 'substate': 'running',
                         'restarts': 2, 'since': 1005.0, 'result': 'success'}
    assert info['b']['running'] is False and info['b']['since'] is None and info['b']['result'] == 'exit-code'


def test_get_services_info_raises_on_block_mismatch(monkeypatch):
    from utils import service_utils
    monkeypatch.setattr(service_utils, '_run', lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, stdout='Id=a\n', stderr=''))
    with pytest.raises(RuntimeError):
        service_utils.get_services_info(['a', 'b'])


def test_get_service_logs_clamps_and_whitelists(monkeypatch):
    from utils import service_utils
    calls = []
    monkeypatch.setattr(service_utils, '_run', lambda cmd, **kw: calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, stdout='line\n', stderr=''))
    service_utils.get_service_logs('x.service', lines=999999, priority='err')
    service_utils.get_service_logs('x.service', lines=1, priority='; rm -rf /')
    assert calls[0][calls[0].index('-n') + 1] == '2000' and calls[0][-2:] == ['-p', 'err']
    assert calls[1][calls[1].index('-n') + 1] == '10' and '-p' not in calls[1]


def test_logs_route_uses_configured_unit(client, monkeypatch):
    import routes.services_api as api
    monkeypatch.setattr(api, 'get_service_config', lambda sid: {'service_name': 'real.service'} if sid == 'svc' else None)
    seen = {}

    def fake_logs(unit, lines=200, priority=None, user=False):
        seen.update(unit=unit, lines=lines, priority=priority)
        return 'hello\n'

    monkeypatch.setattr(api, 'get_service_logs', fake_logs)
    r = client.get('/api/service/svc/logs?lines=50&priority=warning')
    assert r.status_code == 200 and r.get_json()['output'] == 'hello\n'
    assert seen == {'unit': 'real.service', 'lines': 50, 'priority': 'warning'}
    assert client.get('/api/service/nope/logs').status_code == 404
    assert client.get('/api/service/svc/logs?lines=abc').status_code == 400
