"""
Delivery (notify/channels.py, notify/dispatcher.py) against a real local HTTP
server standing in for ntfy: the JSON publish (UTF-8, priority, tags, click,
auth), retriable vs permanent failures, retry with backoff and giving up, the
flood guard, the pause, the kill switch, channel targeting, and the channel
schema/validation the UI and API rely on.
"""
import http.server
import json
import socket
import threading

import pytest

from notify.channels import (ChannelError, ConfigError, NtfyChannel, channel_types, redact,
                             validate_channel)
from notify.dispatcher import GIVE_UP_S, RETRY_DELAYS_S
from notify.model import Notification


class _Ntfy(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
        msg = json.loads(body)
        _Ntfy.requests.append({'path': self.path, 'headers': dict(self.headers), 'body': msg})
        topic = msg.get('topic')
        if topic == 'busy':
            status, reply, extra = 503, {'error': 'overloaded'}, {}
        elif topic == 'denied':
            status, reply, extra = 401, {'code': 40101, 'http': 401, 'error': 'unauthorized'}, {}
        elif topic == 'limited':
            status, reply, extra = 429, {'error': 'limit reached'}, {'Retry-After': '700'}
        else:
            status, reply, extra = 200, {'id': 'abc123', 'event': 'message'}, {}
        data = json.dumps(reply).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope='module')
def ntfy():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Ntfy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _clear():
    _Ntfy.requests.clear()


def _closed_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


N = Notification(title='Garage freezing', message='Garage Temperature is 33.1 °F, below 34 °F.', priority='high',
                 severity='critical', source='alert', key='alert:r:s', click_path='/charts#alerts')


# ------------------------------------------------------------------ ntfy itself
def test_ntfy_publishes_json_with_utf8_priority_tags_and_auth(ntfy):
    ch = NtfyChannel({'server': ntfy, 'topic': 'cockpit-test', 'token': 'tk_secret'})
    assert ch.send(N, 'http://manserv:5000/charts#alerts') == {'id': 'abc123'}
    req, = _Ntfy.requests
    assert req['path'] == '/'
    assert req['headers']['Authorization'] == 'Bearer tk_secret'
    assert req['headers']['Content-Type'] == 'application/json'
    assert req['body'] == {'topic': 'cockpit-test', 'title': 'Garage freezing',
                           'message': 'Garage Temperature is 33.1 °F, below 34 °F.', 'priority': 4,
                           'tags': ['rotating_light'], 'click': 'http://manserv:5000/charts#alerts'}


def test_ntfy_without_token_or_link(ntfy):
    NtfyChannel({'server': ntfy, 'topic': 't'}).send(Notification(title='x', message='y', severity='ok', tags=['boom']))
    req, = _Ntfy.requests
    assert 'Authorization' not in req['headers']
    assert 'click' not in req['body'] and req['body']['priority'] == 3
    assert req['body']['tags'] == ['white_check_mark', 'boom']


def test_ntfy_failures_say_whether_to_retry(ntfy):
    with pytest.raises(ChannelError, match='unauthorized') as e:
        NtfyChannel({'server': ntfy, 'topic': 'denied'}).send(N)
    assert not e.value.retriable
    with pytest.raises(ChannelError, match='503') as e:
        NtfyChannel({'server': ntfy, 'topic': 'busy'}).send(N)
    assert e.value.retriable
    with pytest.raises(ChannelError) as e:
        NtfyChannel({'server': ntfy, 'topic': 'limited'}).send(N)
    assert e.value.retriable and e.value.retry_after == 700
    with pytest.raises(ChannelError, match="Couldn't reach") as e:
        NtfyChannel({'server': f'http://127.0.0.1:{_closed_port()}', 'topic': 't'}).send(N)
    assert e.value.retriable


def test_long_messages_are_trimmed_to_ntfys_limit(ntfy):
    NtfyChannel({'server': ntfy, 'topic': 't'}).send(Notification(title='x', message='é' * 5000))
    assert len(_Ntfy.requests[0]['body']['message'].encode()) <= 4096


# ------------------------------------------------------------------ validation / schema
def test_ntfy_validation_and_defaults():
    cfg = validate_channel({'type': 'ntfy', 'name': ' Phone ', 'topic': 'cockpit-manserv-x1'})
    assert cfg == {'type': 'ntfy', 'name': 'Phone', 'enabled': True, 'server': 'https://ntfy.sh', 'topic': 'cockpit-manserv-x1'}
    for bad, msg in [({'topic': 'has space'}, 'Topic'), ({'topic': ''}, 'Topic is required'),
                     ({'topic': 't', 'server': 'ftp://x'}, 'Server'), ({'topic': 't', 'server': 'https://x/?a=1'}, 'Server'),
                     ({'topic': 't', 'name': ''}, 'Name'), ({'topic': 't', 'enabled': 'yes'}, 'enabled'),
                     ({'topic': 't', 'token': 5}, 'Access token')]:
        with pytest.raises(ConfigError, match=msg):
            validate_channel({'type': 'ntfy', 'name': 'P', **bad})
    with pytest.raises(ConfigError, match='unknown channel type'):
        validate_channel({'type': 'pigeon'})


def test_secrets_are_kept_on_update_and_never_shown():
    saved = {'id': 'p', 'type': 'ntfy', 'name': 'P', 'enabled': True, 'server': 'https://ntfy.sh', 'topic': 't', 'token': 'tk_1'}
    assert validate_channel({'type': 'ntfy', 'name': 'P', 'topic': 't2', 'token': ''}, saved)['token'] == 'tk_1'
    assert validate_channel({'type': 'ntfy', 'name': 'P', 'topic': 't2', 'token': 'tk_2'}, saved)['token'] == 'tk_2'
    shown = redact(saved)
    assert 'token' not in shown and shown['token_set'] is True and shown['summary'] == 'ntfy.sh/t'
    assert 'tk_1' not in json.dumps(redact({**saved, 'type': 'typo'}))


def test_channel_types_describe_their_forms():
    ntfy, = [t for t in channel_types() if t['type'] == 'ntfy']
    assert [f['name'] for f in ntfy['fields']] == ['server', 'topic', 'token']
    assert [f['kind'] for f in ntfy['fields']] == ['url', 'text', 'secret']
    assert ntfy['setup_help']


# ------------------------------------------------------------------ the dispatcher
class Clock:
    def __init__(self, t):
        self.t = t

    def __call__(self):
        return self.t


def _setup(env, ntfy, topic='cockpit-test', **settings):
    channels = [{'id': 'phone', 'type': 'ntfy', 'name': 'Phone', 'server': ntfy, 'topic': topic}]
    env.svc.config.update(lambda raw: raw.update({'channels': channels, 'settings': settings}))
    clock = Clock(1_800_000_000.0)
    env.svc.dispatcher.clock = clock
    return env.svc, clock


def test_submit_never_sends_inline_then_delivers(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy, link_base='http://manserv:5000')
    entry = svc.notify(N)
    assert entry['status'] == 'sending' and entry['results'] == {'phone': {'status': 'queued', 'attempts': 0}}
    assert _Ntfy.requests == []
    svc.dispatcher.process_due()
    assert _Ntfy.requests[0]['body']['click'] == 'http://manserv:5000/charts#alerts'
    last = svc.state.history()[-1]
    assert last['status'] == 'delivered' and last['results']['phone']['status'] == 'delivered'


def test_transient_failures_retry_with_backoff_then_give_up(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy, topic='busy')
    svc.notify(N)
    svc.dispatcher.process_due()
    r = svc.state.history()[-1]['results']['phone']
    assert r['status'] == 'retrying' and '503' in r['error'] and r['next_at'] == clock.t + RETRY_DELAYS_S[0]
    assert svc.dispatcher.process_due() == pytest.approx(RETRY_DELAYS_S[0])   # not due yet
    assert len(_Ntfy.requests) == 1
    while clock.t < 1_800_000_000.0 + GIVE_UP_S + 600 and svc.dispatcher.pending():
        clock.t += 60
        svc.dispatcher.process_due()
    last = svc.state.history()[-1]
    assert last['status'] == 'failed' and 'gave up after 30 min' in last['results']['phone']['error']
    assert 5 <= len(_Ntfy.requests) <= 12


def test_rate_limit_retry_after_is_respected(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy, topic='limited')
    svc.notify(N)
    svc.dispatcher.process_due()
    assert svc.state.history()[-1]['results']['phone']['next_at'] == clock.t + 700


def test_permanent_failures_fail_at_once(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy, topic='denied')
    svc.notify(N)
    svc.dispatcher.process_due()
    last = svc.state.history()[-1]
    assert last['status'] == 'failed' and 'unauthorized' in last['results']['phone']['error']
    assert svc.dispatcher.pending() == 0


def test_flood_guard_holds_the_rest_and_warns_once(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy, max_per_hour=3)
    statuses = [svc.notify(Notification(title=f'n{i}', message='m')).get('status') for i in range(6)]
    assert statuses[:3] == ['sending'] * 3 and statuses[3:] == ['rate_limited'] * 3
    titles = [e['title'] for e in svc.state.history()]
    assert titles.count('Too many notifications') == 1
    clock.t += 3601
    assert svc.notify(Notification(title='later', message='m'))['status'] == 'sending'


def test_pause_mutes_everything_but_tests(notify_env, ntfy):
    svc, clock = _setup(notify_env, ntfy)
    svc.state.set_muted_until(clock.t + 3600)
    assert svc.notify(N)['status'] == 'muted'
    assert svc.notify(Notification(title='t', message='m', source='test'))['status'] == 'sending'
    clock.t += 3601
    assert svc.notify(N)['status'] == 'sending'


def test_kill_switch_sends_nothing(notify_env, ntfy, monkeypatch):
    from notify.dispatcher import Dispatcher, sending_enabled
    monkeypatch.setenv('COCKPIT_NOTIFICATIONS', '0')
    assert not sending_enabled()
    svc, _ = _setup(notify_env, ntfy)
    svc.dispatcher = Dispatcher(svc)
    assert svc.notify(N)['status'] == 'disabled'
    assert svc.dispatcher.send_now({'id': 'phone', 'type': 'ntfy', 'name': 'P', 'server': ntfy, 'topic': 't'}, N)['ok'] is False
    svc.dispatcher.process_due()
    assert _Ntfy.requests == []


def test_targets_named_channels_falling_back_to_all(notify_env):
    svc = notify_env.svc
    svc.config.update(lambda raw: raw.update(channels=[
        {'id': 'a', 'type': 'fake', 'name': 'A', 'target': '1'},
        {'id': 'b', 'type': 'fake', 'name': 'B', 'target': '2'},
        {'id': 'c', 'type': 'fake', 'name': 'C', 'target': '3', 'enabled': False}]))
    assert set(svc.notify(Notification(title='x', message='y', channels=['b']))['results']) == {'b'}
    assert set(svc.notify(Notification(title='x', message='y', channels=['gone', 'c']))['results']) == {'a', 'b'}
    assert set(svc.notify(Notification(title='x', message='y'))['results']) == {'a', 'b'}
    svc.dispatcher.process_due()
    assert len(notify_env.fake.sent) == 5


def test_no_channels_is_recorded(notify_env):
    assert notify_env.svc.notify(N)['status'] == 'no_channels'


def test_a_channel_deleted_while_queued_fails_cleanly(notify_env):
    svc = notify_env.svc
    svc.config.update(lambda raw: raw.update(channels=[{'id': 'a', 'type': 'fake', 'name': 'A', 'target': '1'}]))
    svc.notify(N)
    svc.config.update(lambda raw: raw.update(channels=[]))
    svc.dispatcher.process_due()
    assert 'removed' in svc.state.history()[-1]['results']['a']['error']


def test_a_buggy_channel_cannot_kill_the_worker(notify_env):
    svc = notify_env.svc
    svc.config.update(lambda raw: raw.update(channels=[{'id': 'a', 'type': 'fake', 'name': 'A', 'target': '1'}]))
    notify_env.fake.fail = ChannelError('nope')
    try:
        svc.notify(N)
        svc.dispatcher.process_due()
    finally:
        notify_env.fake.fail = None
    assert svc.state.history()[-1]['status'] == 'failed'


def test_history_is_capped(notify_env):
    from notify.store import HISTORY_MAX
    svc = notify_env.svc
    svc.config.update(lambda raw: raw.update(settings={'max_per_hour': 1000}))
    for i in range(HISTORY_MAX + 15):
        svc.notify(Notification(title=f'n{i}', message='m'))
    hist = svc.state.history()
    assert len(hist) == HISTORY_MAX and hist[-1]['title'] == f'n{HISTORY_MAX + 14}'
