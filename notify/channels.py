"""Delivery channels: the one place that knows how a notification leaves the box.

Every channel type is a Channel subclass registered in CHANNEL_TYPES. A type
declares the settings it needs as a `fields` schema; the Alerts dialog renders
its form from that schema and the API validates against it, so adding a type
(email, a webhook, ...) is one class here and nothing else:

    class EmailChannel(Channel):
        type = 'email'
        label = 'Email'
        fields = [Field('smtp_host', 'SMTP server', 'text', required=True), ...,
                  Field('password', 'Password', 'secret')]
        def send(self, n, link=None): ...   # raise ChannelError on failure
    register(EmailChannel)

Secret fields are stored in config/notifications.json (gitignored) and never
sent back to the browser.

A field can also name an `action` (a button beside it in the form, e.g.
Telegram's "Find my chat"); the type answers it in lookup(), which fills the
field from the service itself instead of making the user hunt for an id.
"""
import html
import json
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from typing import Dict, List, Optional

from .model import PRIORITY_LEVEL, Notification

SEND_TIMEOUT_S = 10
USER_AGENT = 'cockpit-dashboard'

_ID_RE = re.compile(r'^[a-z0-9][a-z0-9_-]{0,63}$')


class ChannelError(Exception):
    """A send failed. `retriable` says whether trying again later can help
    (network down, server busy) or not (bad token, bad topic)."""

    def __init__(self, message: str, retriable: bool = False, retry_after: Optional[float] = None):
        super().__init__(message)
        self.retriable = retriable
        self.retry_after = retry_after


class ConfigError(ValueError):
    """Invalid channel settings (shown to the user as-is)."""


@dataclass
class Field:
    name: str
    label: str
    kind: str = 'text'          # text | url | secret | select
    required: bool = False
    default: Optional[str] = None
    help: str = ''
    placeholder: str = ''
    options: Optional[List[str]] = None   # for kind == 'select'
    max_length: int = 300
    action: Optional[str] = None          # a button beside the field, answered by Channel.lookup()

    def to_dict(self):
        return {k: v for k, v in asdict(self).items() if v is not None}


class Channel:
    type = ''
    label = ''
    description = ''
    setup_help: List[str] = []
    fields: List[Field] = []

    def __init__(self, cfg: dict):
        self.cfg = cfg

    # ------------------------------------------------------------ schema
    @classmethod
    def secret_fields(cls):
        return {f.name for f in cls.fields if f.kind == 'secret'}

    @classmethod
    def schema(cls):
        return {'type': cls.type, 'label': cls.label, 'description': cls.description,
                'setup_help': list(cls.setup_help), 'fields': [f.to_dict() for f in cls.fields]}

    @classmethod
    def validate(cls, raw: dict) -> dict:
        """Clean settings for this type: only known fields, trimmed, required
        ones present. Subclasses add their own checks in check()."""
        out = {}
        for f in cls.fields:
            v = raw.get(f.name)
            if v is None or (isinstance(v, str) and not v.strip()):
                v = f.default
            if v is None or v == '':
                if f.required:
                    raise ConfigError(f'{f.label} is required')
                continue
            if not isinstance(v, str):
                raise ConfigError(f'{f.label} must be text')
            v = v.strip()
            if len(v) > f.max_length:
                raise ConfigError(f'{f.label} is too long')
            if f.kind == 'url':
                parts = urllib.parse.urlsplit(v)
                if parts.scheme not in ('http', 'https') or not parts.netloc or parts.query or parts.fragment:
                    raise ConfigError(f'{f.label} must be an http(s) URL like https://ntfy.sh')
                v = v.rstrip('/')
            if f.kind == 'select' and f.options and v not in f.options:
                raise ConfigError(f'{f.label} must be one of {", ".join(f.options)}')
            out[f.name] = v
        cls.check(out)
        return out

    @classmethod
    def check(cls, cfg: dict):
        """Type-specific validation; raise ConfigError."""

    # ------------------------------------------------------------ use
    def summary(self) -> str:
        """One line naming where this channel delivers to, for the UI."""
        return self.label

    def send(self, n: Notification, link: Optional[str] = None) -> Optional[dict]:
        """Deliver now (blocking, bounded by SEND_TIMEOUT_S). Raise ChannelError on failure."""
        raise NotImplementedError

    @classmethod
    def lookup(cls, field: str, cfg: dict) -> dict:
        """Answer a field's `action` button from the settings typed so far (not
        yet validated: the field being looked up is usually still empty).
        Returns {message, options: [{value, label, detail}], ...}; raises
        ConfigError (bad settings) or ChannelError (the service said no)."""
        raise ConfigError(f'{cls.label} has nothing to look up for {field!r}')


# ---------------------------------------------------------------- ntfy
_NTFY_TOPIC = re.compile(r'^[-_A-Za-z0-9]{1,64}$')
_NTFY_TAGS = {'critical': 'rotating_light', 'warning': 'warning', 'ok': 'white_check_mark', 'info': 'information_source'}
_NTFY_MAX_BYTES = 4000   # ntfy's limit is 4096 bytes of message (bytes, not characters)


def _trim_utf8(text: str, max_bytes: int) -> str:
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    return raw[:max_bytes - 3].decode('utf-8', 'ignore') + '…'   # '…' is 3 bytes


class NtfyChannel(Channel):
    """ntfy (https://ntfy.sh, or a self-hosted server): push to the ntfy app on
    iOS / Android. Published as JSON to the server root, so titles and
    messages can carry any UTF-8 (headers can't, and "°F" is everywhere here)."""
    type = 'ntfy'
    label = 'ntfy'
    description = 'Push notifications to the ntfy app on iOS and Android.'
    setup_help = [
        'Install the ntfy app (App Store or Google Play).',
        'In the app, tap + and subscribe to the topic below. For a server other than ntfy.sh, turn on "Use another server" and enter it.',
        'On ntfy.sh anyone who knows a topic can read it, so keep the topic unguessable (or protect it with an access token).',
        'Android: open the topic, tap ⋮ → "Enable instant delivery", and let ntfy run without battery optimization '
        '(the app offers "Fix now"). Without that, Android holds Normal and Low messages until the phone is next '
        'used; only High and Urgent wake a locked phone.',
    ]
    fields = [
        Field('server', 'Server', 'url', required=True, default='https://ntfy.sh',
              help='ntfy.sh, or your own ntfy server.'),
        Field('topic', 'Topic', 'text', required=True, max_length=64, placeholder='cockpit-…',
              help='Letters, digits, - and _. Acts like a password on a public server.'),
        Field('token', 'Access token', 'secret', placeholder='tk_… (optional)',
              help='Only for a protected topic. Stored on the server, never shown again.'),
    ]

    @classmethod
    def check(cls, cfg):
        if not _NTFY_TOPIC.match(cfg.get('topic', '')):
            raise ConfigError('Topic may only use letters, digits, - and _ (at most 64)')

    def summary(self):
        host = urllib.parse.urlsplit(self.cfg.get('server', '')).netloc
        return f"{host}/{self.cfg.get('topic', '')}"

    def payload(self, n: Notification, link: Optional[str] = None) -> dict:
        message = _trim_utf8(n.message, _NTFY_MAX_BYTES)
        body = {
            'topic': self.cfg['topic'],
            'title': n.title,
            'message': message,
            'priority': PRIORITY_LEVEL.get(n.priority, 3),
            'tags': [_NTFY_TAGS[n.severity]] + [t for t in n.tags if isinstance(t, str)][:4],
        }
        if link:
            body['click'] = link
        return body

    def send(self, n, link=None):
        url = self.cfg['server'].rstrip('/') + '/'
        data = json.dumps(self.payload(n, link)).encode('utf-8')
        headers = {'Content-Type': 'application/json', 'User-Agent': USER_AGENT}
        if self.cfg.get('token'):
            headers['Authorization'] = f"Bearer {self.cfg['token']}"
        req = urllib.request.Request(url, data=data, headers=headers, method='POST')
        try:
            with urllib.request.urlopen(req, timeout=SEND_TIMEOUT_S) as resp:
                raw = resp.read(65536)
        except urllib.error.HTTPError as e:
            detail = _ntfy_error(e)
            retry_after = _retry_after(e.headers.get('Retry-After') if e.headers else None)
            if e.code == 429 or e.code >= 500:
                raise ChannelError(f'ntfy answered {e.code}: {detail}', retriable=True, retry_after=retry_after) from None
            raise ChannelError(f'ntfy refused it ({e.code}): {detail}') from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, 'reason', e)
            raise ChannelError(f"Couldn't reach {urllib.parse.urlsplit(url).netloc}: {reason}", retriable=True) from None
        try:
            return {'id': json.loads(raw).get('id')}
        except (ValueError, AttributeError):
            return {}


def _ntfy_error(e) -> str:
    try:
        body = e.read(4096)
        msg = json.loads(body).get('error')
        if msg:
            return str(msg)[:200]
    except Exception:
        pass
    return e.reason if isinstance(e.reason, str) else 'error'


def _retry_after(value) -> Optional[float]:
    try:
        return max(1.0, min(3600.0, float(value)))
    except (TypeError, ValueError):
        return None


# ---------------------------------------------------------------- Telegram
_TG_TOKEN = re.compile(r'^[0-9]{3,20}:[A-Za-z0-9_-]{20,100}$')
_TG_CHAT = re.compile(r'^(-?[0-9]{1,20}|@[A-Za-z][A-Za-z0-9_]{3,31})$')
_TG_EMOJI = {'critical': '🚨', 'warning': '⚠️', 'ok': '✅', 'info': 'ℹ️'}
_TG_MAX_CHARS = 3800   # Telegram's limit is 4096 characters (UTF-16 units) after parsing; leave room
_TG_QUIET = ('min', 'low')


class TelegramChannel(Channel):
    """A Telegram bot of your own: alerts arrive as messages from it, on any
    phone (or computer) with Telegram, through Telegram's own push service.
    Free. Telegram has no priority levels, only sound or silent: Min and Low
    are sent silently, everything else as a normal message."""
    type = 'telegram'
    label = 'Telegram'
    description = 'Messages from your own Telegram bot, on any phone with the Telegram app. Free.'
    setup_help = [
        'In Telegram, open @BotFather, send /newbot and pick a name. Paste the token it gives you below.',
        'Send your new bot any message (it can\'t message you first). For several people, make a group with '
        'everyone and add the bot to it instead.',
        'Press "Find my chat" and pick the chat, then Send test.',
        'Telegram has no priority levels: Low arrives silently, everything else as a normal message.',
    ]
    fields = [
        Field('bot_token', 'Bot token', 'secret', required=True, placeholder='123456789:AA…',
              help='From @BotFather. Stored on the server, never shown again.'),
        Field('chat_id', 'Chat', 'text', required=True, max_length=40, placeholder='Press Find my chat',
              help='Who gets the messages: you, or a group the bot is in.', action='Find my chat'),
    ]
    api_base = 'https://api.telegram.org'   # tests point this at a local server

    @classmethod
    def check(cls, cfg):
        _tg_token(cfg.get('bot_token'))
        if not _TG_CHAT.match(cfg.get('chat_id', '')):
            raise ConfigError('Chat must be a chat ID (a number; groups are negative). Press Find my chat.')

    def summary(self):
        return f"chat {self.cfg.get('chat_id', '')}"

    def payload(self, n: Notification, link: Optional[str] = None) -> dict:
        message = n.message if len(n.message) <= _TG_MAX_CHARS else n.message[:_TG_MAX_CHARS - 1] + '…'
        text = f"{_TG_EMOJI.get(n.severity, '')} <b>{html.escape(n.title, quote=False)}</b>\n{html.escape(message, quote=False)}"
        if link:
            # As plain text, which Telegram makes tappable; a text link or a button
            # would be validated, and a LAN address could get the message refused
            text += f"\n{html.escape(link, quote=False)}"
        chat = self.cfg['chat_id']
        return {
            'chat_id': int(chat) if chat.lstrip('-').isdigit() else chat,
            'text': text,
            'parse_mode': 'HTML',
            'disable_notification': n.priority in _TG_QUIET,
            'link_preview_options': {'is_disabled': True},
        }

    def send(self, n, link=None):
        result = _tg_call(self.api_base, self.cfg['bot_token'], 'sendMessage', self.payload(n, link))
        return {'id': result.get('message_id')} if isinstance(result, dict) else {}

    @classmethod
    def lookup(cls, field, cfg):
        """Find my chat: the chats that messaged the bot (or added it to a group)
        in the last 24 hours, newest first, from getUpdates. Read-only: no
        offset is sent, so Telegram keeps the updates and a second press sees
        the same ones."""
        if field != 'chat_id':
            return super().lookup(field, cfg)
        token = _tg_token(cfg.get('bot_token'))
        bot = (_tg_call(cls.api_base, token, 'getMe') or {}).get('username') or ''
        updates = _tg_call(cls.api_base, token, 'getUpdates',
                           {'timeout': 0, 'allowed_updates': ['message', 'channel_post', 'my_chat_member']}) or []
        chats = {}
        for u in updates:
            for key in ('message', 'edited_message', 'channel_post', 'my_chat_member'):
                chat = (u.get(key) or {}).get('chat') if isinstance(u, dict) else None
                if isinstance(chat, dict) and isinstance(chat.get('id'), int):
                    chats[chat['id']] = (u.get('update_id', 0), chat)
        options = []
        for _, chat in sorted(chats.values(), key=lambda x: -x[0]):
            ctype = chat.get('type', '')
            if ctype == 'private':
                label = ' '.join(x for x in (chat.get('first_name'), chat.get('last_name')) if x) or 'Private chat'
                detail = f"@{chat['username']}" if chat.get('username') else 'Private chat'
            else:
                label = chat.get('title') or ctype.title()
                detail = {'group': 'Group', 'supergroup': 'Group', 'channel': 'Channel'}.get(ctype, ctype.title())
            options.append({'value': str(chat['id']), 'label': label, 'detail': detail})
        handle = f'@{bot}' if bot else 'your bot'
        if options:
            message = f'Chats that messaged {handle} in the last 24 hours:'
        else:
            message = f'No messages yet. Send {handle} any message in Telegram (or add it to a group), then press Find my chat again.'
        return {'message': message, 'options': options, 'bot': bot,
                'open_url': f'https://t.me/{bot}' if bot else None,
                'open_label': f'Open @{bot} in Telegram' if bot else None}


def _tg_token(value) -> str:
    if not isinstance(value, str) or not _TG_TOKEN.match(value.strip()):
        raise ConfigError('Bot token should look like 123456789:AA… (copy it from @BotFather)')
    return value.strip()


def _tg_call(api_base: str, token: str, method: str, params: Optional[dict] = None):
    """One Bot API call; returns its `result`. Errors never carry the URL: it
    holds the token."""
    url = f'{api_base.rstrip("/")}/bot{token}/{method}'
    data = json.dumps(params or {}).encode('utf-8')
    req = urllib.request.Request(url, data=data, method='POST',
                                 headers={'Content-Type': 'application/json', 'User-Agent': USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=SEND_TIMEOUT_S) as resp:
            body = json.loads(resp.read(1 << 20))
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read(65536))
        except Exception:
            body = {}
        desc = str(body.get('description') or (e.reason if isinstance(e.reason, str) else 'error'))[:200]
        params = body.get('parameters') if isinstance(body.get('parameters'), dict) else {}
        if e.code == 429 or e.code >= 500:
            raise ChannelError(f'Telegram answered {e.code}: {desc}', retriable=True,
                               retry_after=_retry_after(params.get('retry_after'))) from None
        if e.code == 401 or e.code == 404:
            # 404 is what Telegram answers for a token it doesn't know at all
            raise ChannelError(f'Telegram rejected the bot token ({e.code}: {desc}). Copy it again from @BotFather.') from None
        if params.get('migrate_to_chat_id'):
            raise ChannelError(f"The group became a supergroup; its chat is now {params['migrate_to_chat_id']}. "
                               'Press Find my chat (or enter that number) and save.') from None
        if 'chat not found' in desc.lower():
            raise ChannelError(f'Telegram can\'t find that chat ({e.code}: {desc}). Send the bot a message first, '
                               'then press Find my chat.') from None
        if e.code == 409:
            raise ChannelError(f'Telegram refused it ({e.code}: {desc}). Something else is reading this bot\'s '
                               'updates (a webhook); use a bot of its own for the dashboard.') from None
        raise ChannelError(f'Telegram refused it ({e.code}): {desc}') from None
    except (urllib.error.URLError, OSError, ValueError) as e:
        reason = getattr(e, 'reason', e)
        raise ChannelError(f"Couldn't reach {urllib.parse.urlsplit(url).hostname}: {reason}", retriable=True) from None
    if not isinstance(body, dict) or not body.get('ok'):
        desc = str((body or {}).get('description') or 'unexpected answer')[:200] if isinstance(body, dict) else 'unexpected answer'
        raise ChannelError(f'Telegram refused it: {desc}')
    return body.get('result')


# ---------------------------------------------------------------- registry
CHANNEL_TYPES: Dict[str, type] = {}


def register(cls):
    CHANNEL_TYPES[cls.type] = cls
    return cls


register(NtfyChannel)
register(TelegramChannel)


def channel_types():
    return [cls.schema() for cls in CHANNEL_TYPES.values()]


def validate_channel(raw: dict, existing: Optional[dict] = None) -> dict:
    """A stored channel: {id, type, name, enabled, ...type settings}.

    An empty secret on update keeps the saved one (the UI never sees it)."""
    if not isinstance(raw, dict):
        raise ConfigError('expected a JSON object')
    ctype = raw.get('type') or (existing or {}).get('type')
    cls = CHANNEL_TYPES.get(ctype)
    if cls is None:
        raise ConfigError(f'unknown channel type {ctype!r}')
    merged = dict(raw)
    if existing:
        for name in cls.secret_fields():
            if not (isinstance(merged.get(name), str) and merged[name].strip()) and existing.get(name):
                merged[name] = existing[name]
    name = raw.get('name')
    if name is None:
        name = (existing or {}).get('name') or cls.label
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 60:
        raise ConfigError('Name must be 1-60 characters')
    enabled = raw.get('enabled', (existing or {}).get('enabled', True))
    if not isinstance(enabled, bool):
        raise ConfigError('enabled must be true or false')
    out = {'type': ctype, 'name': name.strip(), 'enabled': enabled}
    out.update(cls.validate(merged))
    return out


def lookup_channel_field(raw: dict, field: str, existing: Optional[dict] = None) -> dict:
    """Run a field's action (Channel.lookup) on a draft whose saved secrets are
    filled in from `existing`, the way validate_channel does it."""
    if not isinstance(raw, dict):
        raise ConfigError('expected a JSON object')
    ctype = raw.get('type') or (existing or {}).get('type')
    cls = CHANNEL_TYPES.get(ctype)
    if cls is None:
        raise ConfigError(f'unknown channel type {ctype!r}')
    if not any(f.name == field and f.action for f in cls.fields):
        raise ConfigError(f'{cls.label} has nothing to look up for {field!r}')
    merged = {f.name: raw.get(f.name) for f in cls.fields}
    if existing and existing.get('type') == ctype:
        for name in cls.secret_fields():
            if not (isinstance(merged.get(name), str) and merged[name].strip()) and existing.get(name):
                merged[name] = existing[name]
    return cls.lookup(field, merged)


def valid_id(value) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def make_channel(cfg: dict) -> Channel:
    cls = CHANNEL_TYPES.get(cfg.get('type'))
    if cls is None:
        raise ChannelError(f"unknown channel type {cfg.get('type')!r}")
    return cls(cfg)


def redact(cfg: dict) -> dict:
    """A channel as the browser may see it: secrets replaced by `<name>_set`."""
    cls = CHANNEL_TYPES.get(cfg.get('type'))
    if cls is None:
        # Unknown type (a typo in the file?): its fields could be anything, secrets included
        out = {k: cfg[k] for k in ('id', 'type', 'name', 'enabled') if k in cfg}
        out['summary'] = f"Unknown channel type {cfg.get('type')!r}"
        return out
    out = dict(cfg)
    for name in cls.secret_fields():
        out[f'{name}_set'] = bool(out.pop(name, None))
    try:
        out['summary'] = cls(cfg).summary()
    except Exception:
        out['summary'] = cls.label
    return out
