"""Automation run/cancel lifecycle (real subprocesses, threading mode)."""
import time

import pytest


def _wait_for(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def automation(tmp_path, monkeypatch):
    """Register a throwaway automation named 'test_auto' running a temp script."""
    import app_state
    import routes.automations_api as automations_api

    script = tmp_path / 'auto.sh'
    config = {'name': 'test_auto', 'script_path': str(script)}
    monkeypatch.setattr(automations_api, 'get_automation_config',
                        lambda name: config if name == 'test_auto' else None)
    monkeypatch.setitem(app_state.automation_state, 'test_auto',
                        {'job_id': None, 'running': False, 'output': '', 'return_code': None,
                         'process': None, 'started_at': None})

    def state():
        with app_state.automation_lock:
            return dict(app_state.automation_state['test_auto'])

    def write(body):
        script.write_text('#!/bin/bash\n' + body + '\n')

    yield write, state

    # Never leave a script running past the test.
    proc = app_state.automation_state['test_auto'].get('process')
    if proc and proc.poll() is None:
        proc.kill()


def test_run_reports_started_at_and_completes(client, automation):
    write, state = automation
    write('echo "args: $*"')
    before = time.time()
    resp = client.post('/api/automation/test_auto', json={'args': "one 'two words'"})
    assert resp.status_code == 200 and resp.get_json()['success'] is True

    assert _wait_for(lambda: not state()['running'])
    s = state()
    assert before <= s['started_at'] <= time.time()
    assert s['return_code'] == 0
    assert 'args: one two words' in s['output']
    assert s['completed_at']

    status = client.get('/api/automation/test_auto/status').get_json()
    assert status['started_at'] == s['started_at']
    assert 'process' not in status


def test_run_requires_json_body(client, automation):
    write, state = automation
    write('true')
    resp = client.post('/api/automation/test_auto', data='args=x',
                       content_type='application/x-www-form-urlencoded')
    assert resp.status_code == 415
    assert state()['running'] is False


@pytest.mark.parametrize('body', [{'args': ['-x']}, {'args': 5}, ['-x']])
def test_run_rejects_non_string_args(client, automation, body):
    write, state = automation
    write('true')
    assert client.post('/api/automation/test_auto', json=body).status_code == 400
    assert state()['job_id'] is None


def test_cancel_keeps_cancelled_state(client, automation):
    write, state = automation
    write('echo started; sleep 30')
    client.post('/api/automation/test_auto', json={})
    assert _wait_for(lambda: state()['process'] is not None and 'started' in state()['output'])

    resp = client.post('/api/automation/test_auto/cancel', json={})
    assert resp.get_json() == {'success': True, 'message': 'Automation cancelled'}

    # Give run_script() time to see EOF and wind down; it must not overwrite the
    # cancellation with the SIGTERM exit code.
    time.sleep(0.5)
    s = state()
    assert s['running'] is False
    assert s['return_code'] == -999
    assert s['output'].count('CANCELLED BY USER') == 1


def test_cancel_after_completion_is_a_noop(client, automation):
    write, state = automation
    write('exit 3')
    client.post('/api/automation/test_auto', json={})
    assert _wait_for(lambda: not state()['running'])
    resp = client.post('/api/automation/test_auto/cancel', json={})
    assert resp.get_json()['message'] == 'Automation already completed'
    assert state()['return_code'] == 3


def test_output_is_capped(monkeypatch):
    import routes.automations_api as automations_api
    monkeypatch.setattr(automations_api, 'MAX_OUTPUT_CHARS', 100)
    state = {'output': ''}
    for i in range(50):
        automations_api._append_output(state, f'line {i:03d}\n')
    assert len(state['output']) <= 100
    assert state['output'].startswith(automations_api._TRUNCATION_NOTICE)
    assert state['output'].endswith('line 049\n')


def test_socket_request_state_tolerates_missing_payload():
    """request_automation_state with no data must not raise."""
    from flask import Flask
    from flask_socketio import SocketIO
    from socketio_handlers import register_socketio_handlers

    app = Flask('sio_test')
    sio = SocketIO(app, async_mode='threading')
    register_socketio_handlers(sio)
    sio_client = sio.test_client(app)
    sio_client.get_received()  # drain the on-connect state dump
    sio_client.emit('request_automation_state')  # no payload at all
    assert sio_client.is_connected()
    sio_client.disconnect()
