"""
The Telegram channel (notify/channels.py TelegramChannel) against a real local
HTTP server standing in for the Bot API: the sendMessage payload (HTML, escaping,
the link, silent for Low), failures and whether they retry (the token never in
an error), "Find my chat" (getMe + getUpdates, read-only), validation, delivery
through the dispatcher and the /api/notify/channels/lookup route.
"""
import http.server
import json
import re
import socket
import threading

import pytest

from notify.channels import (ChannelError, ConfigError, TelegramChannel, channel_types,
                             lookup_channel_field, redact, validate_channel)
from notify.model import Notification

TOKEN = '123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw'
BAD_TOKEN = '987654321:ZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZZ'
QUIET_TOKEN = '555555555:QQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQQ'   # a bot nobody has messaged yet

ME = {'id': 1, 'is_bot': True, 'first_name': 'Cockpit', 'username': 'cockpit_test_bot'}
UPDATES = [
    {'update_id': 10, 'message': {'message_id': 1, 'text': 'hi', 'date': 1,
                                  'chat': {'id': 5550001, 'type': 'private', 'first_name': 'Nate', 'last_name': 'K', 'username': 'natek'}}},
    {'update_id': 12, 'my_chat_member': {'date': 2, 'chat': {'id': -4001, 'type': 'group', 'title': 'Family'}}},
    {'update_id': 13, 'message': {'message_id': 2, 'text': 'again', 'date': 3,
                                  'chat': {'id': 5550001, 'type': 'private', 'first_name': 'Nate', 'last_name': 'K', 'username': 'natek'}}},
    {'update_id': 14, 'message': {'message_id': 3, 'text': 'yo', 'date': 4,
                                  'chat': {'id': 5550002, 'type': 'private', 'first_name': 'Dad'}}},
]


class _BotApi(http.server.BaseHTTPRequestHandler):
    requests = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or b'{}')
        m = re.match(r'^/bot([^/]+)/(\w+)$', self.path)
        token, method = m.group(1), m.group(2)
        _BotApi.requests.append({'token': token, 'method': method, 'body': body, 'headers': dict(self.headers)})
        if token == BAD_TOKEN:
            return self._reply(401, {'ok': False, 'error_code': 401, 'description': 'Unauthorized'})
        if method == 'getMe':
            return self._reply(200, {'ok': True, 'result': ME})
        if method == 'getUpdates':
            return self._reply(200, {'ok': True, 'result': [] if token == QUIET_TOKEN else UPDATES})
        chat = body.get('chat_id')
        if chat == 404:
            return self._reply(400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: chat not found'})
        if chat == 429:
            return self._reply(429, {'ok': False, 'error_code': 429, 'description': 'Too Many Requests: retry after 7',
                                     'parameters': {'retry_after': 7}})
        if chat == 502:
            return self._reply(502, {'ok': False, 'error_code': 502, 'description': 'Bad Gateway'})
        if chat == -4001:
            return self._reply(400, {'ok': False, 'error_code': 400, 'description': 'Bad Request: group chat was upgraded to a supergroup chat',
                                     'parameters': {'migrate_to_chat_id': -1001234567890}})
        if chat == 403:
            return self._reply(403, {'ok': False, 'error_code': 403, 'description': 'Forbidden: bot was blocked by the user'})
        return self._reply(200, {'ok': True, 'result': {'message_id': 42, 'chat': {'id': chat}}})

    def _reply(self, status, obj):
        data = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture(scope='module')
def bot_api():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _BotApi)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{httpd.server_address[1]}'
    httpd.shutdown()


@pytest.fixture(autouse=True)
def _api(bot_api, monkeypatch):
    monkeypatch.setattr(TelegramChannel, 'api_base', bot_api)
    _BotApi.requests.clear()


def _closed_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def tg(chat='5550001', token=TOKEN):
    return TelegramChannel({'bot_token': token, 'chat_id': chat})


N = Notification(title='Garage <freezing>', message='Garage Temperature is 33.1 °F & falling.', priority='high',
                 severity='critical', source='alert', key='alert:r:s', click_path='/charts#alerts')


# ------------------------------------------------------------------ sending
def test_sends_html_with_the_link_as_plain_text():
    assert tg().send(N, 'http://192.168.1.45:5000/charts#alerts') == {'id': 42}
    req, = _BotApi.requests
    assert req['token'] == TOKEN and req['method'] == 'sendMessage'
    assert req['headers']['User-Agent'] == 'cockpit-dashboard'
    assert req['body'] == {
        'chat_id': 5550001, 'parse_mode': 'HTML', 'disable_notification': False, 'link_preview_options': {'is_disabled': True},
        'text': '🚨 <b>Garage &lt;freezing&gt;</b>\nGarage Temperature is 33.1 °F &amp; falling.\nhttp://192.168.1.45:5000/charts#alerts',
    }


def test_low_priority_is_silent_and_groups_and_channels_work():
    tg('-1001234567890').send(Notification(title='Resolved', message='ok', priority='low', severity='ok'))
    tg('@cockpit_alerts').send(Notification(title='x', message='y', priority='min'))
    tg().send(Notification(title='x', message='y', priority='urgent', severity='warning'))
    a, b, c = (r['body'] for r in _BotApi.requests)
    assert a['chat_id'] == -1001234567890 and a['disable_notification'] is True and a['text'].startswith('✅ <b>Resolved</b>')
    assert b['chat_id'] == '@cockpit_alerts' and b['disable_notification'] is True
    assert c['disable_notification'] is False and c['text'] == '⚠️ <b>x</b>\ny'


def test_long_messages_fit_telegrams_limit():
    tg().send(Notification(title='x', message='é' * 9000))
    assert len(_BotApi.requests[0]['body']['text']) < 4096


def test_failures_say_whether_to_retry_and_never_show_the_token():
    errors = []

    def fails(ch):
        with pytest.raises(ChannelError) as e:
            ch.send(N)
        errors.append(str(e.value))
        return e.value

    e = fails(tg(token=BAD_TOKEN))
    assert not e.retriable and 'bot token' in str(e) and '@BotFather' in str(e)
    e = fails(tg('404'))
    assert not e.retriable and 'chat not found' in str(e) and 'Find my chat' in str(e)
    e = fails(tg('429'))
    assert e.retriable and e.retry_after == 7
    e = fails(tg('502'))
    assert e.retriable and '502' in str(e)
    e = fails(tg('-4001'))
    assert not e.retriable and '-1001234567890' in str(e)
    e = fails(tg('403'))
    assert not e.retriable and 'blocked by the user' in str(e)
    TelegramChannel.api_base = f'http://127.0.0.1:{_closed_port()}'
    e = fails(tg())
    assert e.retriable and "Couldn't reach 127.0.0.1" in str(e)
    for msg in errors:
        assert TOKEN not in msg and BAD_TOKEN not in msg and 'bot1' not in msg


# ------------------------------------------------------------------ Find my chat
def test_find_my_chat_lists_who_messaged_the_bot_newest_first():
    res = lookup_channel_field({'type': 'telegram', 'bot_token': TOKEN, 'chat_id': ''}, 'chat_id')
    assert res['options'] == [
        {'value': '5550002', 'label': 'Dad', 'detail': 'Private chat'},
        {'value': '5550001', 'label': 'Nate K', 'detail': '@natek'},
        {'value': '-4001', 'label': 'Family', 'detail': 'Group'},
    ]
    assert res['bot'] == 'cockpit_test_bot' and '@cockpit_test_bot' in res['message']
    # read-only: no offset, so Telegram keeps the updates for the next press
    gm, gu = _BotApi.requests
    assert (gm['method'], gu['method']) == ('getMe', 'getUpdates') and 'offset' not in gu['body']


def test_find_my_chat_with_no_messages_says_what_to_do():
    res = lookup_channel_field({'type': 'telegram', 'bot_token': QUIET_TOKEN}, 'chat_id')
    assert res['options'] == [] and res['message'].startswith('No messages yet. Send @cockpit_test_bot')
    assert res['open_url'] == 'https://t.me/cockpit_test_bot' and res['open_label'] == 'Open @cockpit_test_bot in Telegram'


def test_find_my_chat_uses_the_saved_token_and_checks_it():
    saved = {'id': 'tg', 'type': 'telegram', 'name': 'Me', 'enabled': True, 'bot_token': TOKEN, 'chat_id': '1'}
    lookup_channel_field({'type': 'telegram', 'bot_token': ''}, 'chat_id', saved)
    assert _BotApi.requests[0]['token'] == TOKEN
    with pytest.raises(ConfigError, match='Bot token'):
        lookup_channel_field({'type': 'telegram', 'bot_token': 'nope'}, 'chat_id')
    with pytest.raises(ChannelError, match='bot token'):
        lookup_channel_field({'type': 'telegram', 'bot_token': BAD_TOKEN}, 'chat_id')
    with pytest.raises(ConfigError, match='nothing to look up'):
        lookup_channel_field({'type': 'telegram', 'bot_token': TOKEN}, 'bot_token')
    with pytest.raises(ConfigError, match='nothing to look up'):
        lookup_channel_field({'type': 'ntfy', 'topic': 't'}, 'topic')


# ------------------------------------------------------------------ validation / schema
def test_validation_and_redaction():
    cfg = validate_channel({'type': 'telegram', 'name': 'Me', 'bot_token': f' {TOKEN} ', 'chat_id': '-4001'})
    assert cfg == {'type': 'telegram', 'name': 'Me', 'enabled': True, 'bot_token': TOKEN, 'chat_id': '-4001'}
    assert validate_channel({'type': 'telegram', 'name': 'C', 'bot_token': TOKEN, 'chat_id': '@cockpit_alerts'})['chat_id'] == '@cockpit_alerts'
    for bad, msg in [({'bot_token': ''}, 'Bot token is required'), ({'bot_token': 'abc'}, 'Bot token'),
                     ({'chat_id': ''}, 'Chat is required'), ({'chat_id': 'Nate'}, 'Chat must be'),
                     ({'chat_id': '12 34'}, 'Chat must be')]:
        with pytest.raises(ConfigError, match=msg):
            validate_channel({'type': 'telegram', 'name': 'T', 'bot_token': TOKEN, 'chat_id': '1', **bad})
    shown = redact({'id': 't', **cfg})
    assert 'bot_token' not in shown and shown['bot_token_set'] is True and shown['summary'] == 'chat -4001'
    # a blank token on update keeps the saved one
    assert validate_channel({'type': 'telegram', 'name': 'Me', 'bot_token': '', 'chat_id': '7'}, cfg)['bot_token'] == TOKEN


def test_schema_offers_find_my_chat():
    t, = [t for t in channel_types() if t['type'] == 'telegram']
    assert [(f['name'], f['kind'], f.get('action')) for f in t['fields']] == [
        ('bot_token', 'secret', None), ('chat_id', 'text', 'Find my chat')]
    assert any('@BotFather' in s for s in t['setup_help'])
    assert [x['type'] for x in channel_types()][0] == 'ntfy'   # still the default in the form


# ------------------------------------------------------------------ through the dispatcher / API
def test_delivered_through_the_dispatcher(notify_env):
    svc = notify_env.svc
    svc.config.update(lambda raw: raw.update({
        'channels': [{'id': 'tg', 'type': 'telegram', 'name': 'Me', 'bot_token': TOKEN, 'chat_id': '5550001'}],
        'settings': {'link_base': 'http://manserv:5000'}}))
    svc.notify(N)
    svc.dispatcher.process_due()
    req, = _BotApi.requests
    assert req['body']['text'].endswith('\nhttp://manserv:5000/charts#alerts')
    assert svc.state.history()[-1]['results']['tg']['status'] == 'delivered'


def test_lookup_route(client, notify_env):
    r = client.post('/api/notify/channels/lookup', json={'channel': {'type': 'telegram', 'bot_token': TOKEN}, 'field': 'chat_id'})
    assert r.status_code == 200 and r.get_json()['success'] is True and len(r.get_json()['options']) == 3
    # a saved channel's token, named by its id, when the form leaves it blank
    saved = client.post('/api/notify/channels', json={'type': 'telegram', 'name': 'Me', 'bot_token': TOKEN, 'chat_id': '1'}).get_json()['channel']
    assert 'bot_token' not in saved
    _BotApi.requests.clear()
    r = client.post('/api/notify/channels/lookup', json={'channel': {'id': saved['id'], 'type': 'telegram', 'bot_token': ''}, 'field': 'chat_id'})
    assert r.status_code == 200 and _BotApi.requests[0]['token'] == TOKEN
    r = client.post('/api/notify/channels/lookup', json={'channel': {'type': 'telegram', 'bot_token': BAD_TOKEN}, 'field': 'chat_id'})
    assert r.status_code == 502 and 'bot token' in r.get_json()['error'] and BAD_TOKEN not in r.get_data(as_text=True)
    r = client.post('/api/notify/channels/lookup', json={'channel': {'type': 'telegram', 'bot_token': 'x'}, 'field': 'chat_id'})
    assert r.status_code == 400
    assert client.post('/api/notify/channels/lookup', json={'field': 'chat_id'}).status_code == 400
    r = client.post('/api/notify/channels/lookup', json={'channel': {'type': 'telegram', 'bot_token': TOKEN}, 'field': 'chat_id'},
                    headers={'Sec-Fetch-Site': 'cross-site'})
    assert r.status_code == 403
