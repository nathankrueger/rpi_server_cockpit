"""
/api/notify/* (routes/notify_api.py) over HTTP: channel and rule CRUD with
validation errors, secrets never leaving the server (and kept when the UI
sends a blank), test sends, preview never writing, system/settings/pause,
the cross-site guard, a hand-broken config file never being overwritten,
and the Charts page embedding the rules as boot data.
"""
import json

import pytest

CH = {'type': 'ntfy', 'name': 'Phone', 'topic': 'cockpit-manserv-x1', 'token': 'tk_supersecret'}
RULE = {'name': 'Garage freezing', 'series': ['cpu_temp'], 'condition': {'op': 'below', 'value': 34},
        'smooth': {'reduce': 'avg', 'window': '5m'}, 'hold': '10m', 'repeat': '1h', 'priority': 'high'}


@pytest.fixture
def api(client, notify_env):
    return client, notify_env


def on_disk(env):
    return json.loads((env.path / 'notifications.json').read_text())


def test_channel_crud_keeps_secrets_server_side(api):
    client, env = api
    r = client.post('/api/notify/channels', json=CH)
    assert r.status_code == 200
    ch = r.get_json()['channel']
    assert ch['token_set'] is True and 'token' not in ch and ch['server'] == 'https://ntfy.sh'
    assert ch['summary'] == 'ntfy.sh/cockpit-manserv-x1' and ch['id'].startswith('phone-')
    assert on_disk(env)['channels'][0]['token'] == 'tk_supersecret'

    # The UI sends the token field blank: the saved one stays
    r = client.put(f"/api/notify/channels/{ch['id']}", json={**CH, 'token': '', 'name': 'My phone', 'enabled': False})
    assert r.status_code == 200 and r.get_json()['channel']['name'] == 'My phone'
    saved = on_disk(env)['channels'][0]
    assert saved['token'] == 'tk_supersecret' and saved['enabled'] is False

    for url in ('/api/notify/overview', '/api/notify/rules'):
        assert 'tk_supersecret' not in client.get(url).get_data(as_text=True)

    assert client.put('/api/notify/channels/nope', json=CH).status_code == 404
    assert client.delete(f"/api/notify/channels/{ch['id']}").status_code == 200
    assert client.delete(f"/api/notify/channels/{ch['id']}").status_code == 404
    assert on_disk(env)['channels'] == []


def test_switches_echo_the_view_back(api):
    """The dialog's enable switches PUT the object they were rendered from,
    view-only keys and all (status, state, summary, token_set, no token)."""
    client, env = api
    client.post('/api/notify/channels', json=CH)
    client.post('/api/notify/rules', json=RULE)
    ch = client.get('/api/notify/overview').get_json()['channels'][0]
    assert client.put(f"/api/notify/channels/{ch['id']}", json={**ch, 'enabled': False}).status_code == 200
    saved = on_disk(env)['channels'][0]
    assert saved['token'] == 'tk_supersecret' and saved['enabled'] is False
    assert not {'summary', 'token_set', 'error'} & set(saved)

    rule = client.get('/api/notify/rules').get_json()['rules'][0]
    assert 'status' in rule and 'state' in rule
    assert client.put(f"/api/notify/rules/{rule['id']}", json={**rule, 'enabled': False}).status_code == 200
    saved = on_disk(env)['rules'][0]
    assert saved['enabled'] is False and saved['hold'] == '10m'
    assert not {'status', 'state', 'error'} & set(saved)


@pytest.mark.parametrize('body,message', [
    ({**CH, 'topic': 'no spaces please'}, 'Topic'),
    ({**CH, 'server': 'ntfy.sh'}, 'Server'),
    ({**CH, 'type': 'carrier-pigeon'}, 'unknown channel type'),
    ([], 'expected a JSON object'),
])
def test_bad_channels_are_400s(api, body, message):
    client, env = api
    r = client.post('/api/notify/channels', json=body)
    assert r.status_code == 400 and message in r.get_json()['error']
    assert not (env.path / 'notifications.json').exists()


def test_test_send_draft_or_saved(api):
    client, env = api
    r = client.post('/api/notify/channels/test', json={'channel': {'type': 'fake', 'name': 'F', 'target': 'x'}})
    assert r.get_json() == {'success': True, 'ok': True}
    (cfg, n, link), = env.fake.sent
    assert n.source == 'test' and n.title.startswith('Test from ') and '“F” works' in n.message
    # High: ntfy.sh only wakes a locked Android phone for priority >= 4
    assert n.priority == 'high'
    # a saved channel's secret is used when the draft leaves it blank
    saved = client.post('/api/notify/channels', json={'type': 'fake', 'name': 'G', 'target': 'y', 'secret': 's3'}).get_json()['channel']
    client.post('/api/notify/channels/test', json={'channel': {'id': saved['id'], 'type': 'fake', 'name': 'G', 'target': 'z', 'secret': ''}})
    assert env.fake.sent[-1][0]['secret'] == 's3' and env.fake.sent[-1][0]['target'] == 'z'
    assert client.post('/api/notify/channels/test', json={'id': saved['id']}).get_json()['ok'] is True
    from notify.channels import ChannelError
    env.fake.fail = ChannelError('ntfy refused it (401): unauthorized')
    try:
        r = client.post('/api/notify/channels/test', json={'id': saved['id']}).get_json()
    finally:
        env.fake.fail = None
    assert r == {'success': False, 'ok': False, 'error': 'ntfy refused it (401): unauthorized', 'retriable': False}
    assert client.post('/api/notify/channels/test', json={}).status_code == 400
    assert [e['status'] for e in env.svc.state.history()] == ['delivered', 'delivered', 'delivered', 'failed']


def test_rule_crud(api):
    client, env = api
    r = client.post('/api/notify/rules', json=RULE)
    assert r.status_code == 200
    rule = r.get_json()['rule']
    rid = rule['id']
    assert rid.startswith('garage-freezing-') and rule['hold'] == '10m' and rule['state'] in ('ok', 'no_data')
    # the view's extra fields (state, status, error) may be sent back as-is
    rule['condition'] = {'op': 'below', 'value': 30}
    r = client.put(f'/api/notify/rules/{rid}', json=rule)
    assert r.status_code == 200 and r.get_json()['rule']['condition']['value'] == 30
    assert on_disk(env)['rules'][0] == {**{k: v for k, v in RULE.items()}, 'id': rid, 'enabled': True,
                                        'condition': {'op': 'below', 'value': 30}, 'notify_resolved': True,
                                        'hysteresis': 0, 'clear_hold': '0', 'channels': []}
    listed = client.get('/api/notify/rules').get_json()
    assert [x['id'] for x in listed['rules']] == [rid] and listed['channels'] == 0
    assert client.put('/api/notify/rules/nope', json=RULE).status_code == 404
    assert client.delete(f'/api/notify/rules/{rid}').status_code == 200
    assert client.delete(f'/api/notify/rules/{rid}').status_code == 404


@pytest.mark.parametrize('patch,message', [
    ({'hold': 'a while'}, 'hold'),
    ({'condition': {'op': 'above'}}, 'condition.value is required'),
    ({'series': []}, 'series'),
    ({'repeat': '10s'}, 'repeat must be at least 1m'),
])
def test_bad_rules_are_400s_naming_the_field(api, patch, message):
    client, _ = api
    r = client.post('/api/notify/rules', json={**RULE, **patch})
    assert r.status_code == 400 and message in r.get_json()['error']


def test_preview_never_writes(api):
    client, env = api
    import time
    now = time.time()
    env.db.insert_datapoints_batch([{'timeseries_id': 'cpu_temp', 'timestamp': now - 3600 + i * 60, 'value': 30.0} for i in range(60)])
    r = client.post('/api/notify/rules/preview', json={'rule': RULE, 'days': 1}).get_json()
    assert r['valid'] and r['current']['cpu_temp']['breached'] is True
    assert r['backtest']['counts']['firing'] == 1
    assert client.post('/api/notify/rules/preview', json={'rule': {**RULE, 'hold': 'x'}}).get_json()['valid'] is False
    assert client.post('/api/notify/rules/preview', json={'rule': RULE, 'days': 90}).status_code == 400
    assert not (env.path / 'notifications.json').exists() and not (env.path / 'notify_state.json').exists()


def test_system_settings_and_pause(api):
    client, env = api
    r = client.put('/api/notify/system', json={'notify_dashboard_reboot': True})
    assert r.get_json()['system'] == {'reboot_alert': True, 'notify_dashboard_reboot': True,
                                      'crash_priority': 'high', 'reboot_priority': 'default'}
    assert client.put('/api/notify/system', json={'crash_priority': 'deafening'}).status_code == 400
    r = client.put('/api/notify/settings', json={'link_base': 'http://manserv:5000/', 'max_per_hour': 12})
    assert r.get_json()['settings'] == {'link_base': 'http://manserv:5000', 'max_per_hour': 12, 'eval_interval': '30s'}
    for bad in ({'link_base': 'manserv'}, {'max_per_hour': 0}, {'eval_interval': '1s'}):
        assert client.put('/api/notify/settings', json=bad).status_code == 400
    r = client.post('/api/notify/mute', json={'minutes': 60}).get_json()
    assert r['muted_until'] > time_now() + 3500
    assert client.get('/api/notify/overview').get_json()['muted_until'] == r['muted_until']
    assert client.post('/api/notify/mute', json={'minutes': 0}).get_json()['muted_until'] is None
    assert client.post('/api/notify/mute', json={'minutes': -5}).status_code == 400


def time_now():
    import time
    return time.time()


def test_overview_shape(api):
    client, env = api
    client.post('/api/notify/channels', json=CH)
    ov = client.get('/api/notify/overview').get_json()
    assert set(ov) >= {'rules', 'channels', 'channel_types', 'system', 'services', 'settings', 'errors', 'muted_until',
                       'sending_enabled', 'history', 'host', 'evaluated_at'}
    assert ov['services']['services'][0]['id'] == '_dashboard' and ov['services']['settings']['dashboard'] is True
    assert 'eval_interval_s' not in ov['settings']
    assert {t['type'] for t in ov['channel_types']} >= {'ntfy'}


def test_services_watch_and_settings(api):
    client, env = api
    env.watch.services = [{'id': 'gateway', 'service_name': 'gateway', 'display_name': 'Gateway'}]
    env.watch.status = {'gateway': {'running': True, 'state': 'active', 'substate': 'running', 'restarts': 0}}
    r = client.put('/api/notify/services', json={'watch': ['gateway'], 'hold': '2m'})
    assert r.status_code == 200
    v = r.get_json()['services']
    assert v['settings'] == {'watch': ['gateway'], 'dashboard': True, 'hold': '2m', 'repeat': '0',
                             'notify_recovered': True, 'priority': 'high', 'crash_priority': 'default'}
    gw = v['services'][1]
    assert (gw['id'], gw['watched'], gw['running']) == ('gateway', True, True)
    # keys left out are kept; seconds never reach the file
    assert client.put('/api/notify/services', json={'dashboard': False}).status_code == 200
    saved = on_disk(env)['services']
    assert saved['watch'] == ['gateway'] and saved['hold'] == '2m' and saved['dashboard'] is False
    assert not {'hold_s', 'repeat_s'} & set(saved)
    for body, msg in (({'watch': 'gateway'}, 'list of service ids'), ({'repeat': '1m'}, 'at least 5m'),
                      ({'priority': 'loud'}, 'one of'), ([], 'JSON object')):
        r = client.put('/api/notify/services', json=body)
        assert r.status_code == 400 and msg in r.get_json()['error']


def test_service_control_marks_the_request_first(api, monkeypatch):
    import routes.services_api as services_api
    client, env = api
    order = []
    monkeypatch.setattr(services_api, 'get_service_config',
                        lambda sid: {'id': sid, 'service_name': 'gateway'} if sid == 'gateway' else None)

    def control(name, action, **kw):
        order.append(('control', env.svc.services._requests.get('gateway', (None,))[0]))
        return True, ''
    monkeypatch.setattr(services_api, 'control_service', control)
    assert client.post('/api/control/gateway', json={'action': 'stop'}).status_code == 200
    assert order == [('control', 'stop')]


def test_cross_site_writes_are_refused(api):
    client, _ = api
    r = client.post('/api/notify/channels', json=CH, headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403


def test_a_broken_config_file_is_reported_and_never_overwritten(api):
    client, env = api
    path = env.path / 'notifications.json'
    path.write_text('{"channels": [}')
    assert 'not valid JSON' in client.get('/api/notify/overview').get_json()['errors'][0]
    r = client.post('/api/notify/rules', json=RULE)
    assert r.status_code == 400 and 'Fix or remove the file first' in r.get_json()['error']
    assert path.read_text() == '{"channels": [}'


def test_charts_page_embeds_the_alert_rules(timeseries_env, notify_env, monkeypatch):
    from tests.test_page_load import ROOT, boot_of
    from routes.notify_api import notify_bp
    client, db = timeseries_env
    app = client.application
    app.register_blueprint(notify_bp)
    app.template_folder = str(ROOT / 'templates')
    app.context_processor(lambda: {'versioned_static': lambda f: f'/static/{f}?v=1', 'server_hostname': 'h'})
    notify_env.svc.config.update(lambda raw: raw.update(rules=[{**RULE, 'id': 'freeze'}]))
    boot = boot_of(client.get('/charts').get_data(as_text=True))
    assert [r['id'] for r in boot['/api/notify/rules']['rules']] == ['freeze']
