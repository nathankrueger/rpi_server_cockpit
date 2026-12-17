"""Notifications & alerts API (the Charts page's Alerts dialog, static/alerts.js).

Secrets (channel tokens) are write-only: responses carry `<field>_set` instead,
and an empty secret on update keeps the saved one. Everything is stored in
config/notifications.json (see notify/store.py), so the same rules can also be
written by hand.
"""
import re
import secrets
import socket
import time

from flask import Blueprint, jsonify, request

from notify import Notification, service
from notify.alerts import RuleError, compile_rule
from notify.channels import ChannelError, ConfigError, lookup_channel_field, validate_channel
from notify.store import StoreError, validate_services, validate_settings, validate_system
from utils.subprocess_helper import call_blocking

notify_bp = Blueprint('notify', __name__)


def _err(e, status=400):
    return jsonify({'success': False, 'error': str(e)}), status


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise StoreError('expected a JSON object')
    return data


def _new_id(name, taken):
    base = re.sub(r'[^a-z0-9]+', '-', (name or '').lower()).strip('-')[:40] or 'item'
    while True:
        cand = f'{base}-{secrets.token_hex(2)}'
        if cand not in taken:
            return cand


def _find(items, item_id):
    for i, it in enumerate(items):
        if isinstance(it, dict) and it.get('id') == item_id:
            return i
    return None


# ------------------------------------------------------------------ read
@notify_bp.route('/api/notify/overview', methods=['GET'])
def notify_overview():
    return jsonify(service().overview())


@notify_bp.route('/api/notify/rules', methods=['GET'])
def notify_rules():
    """Rules with live status: cheap (memory + config), part of the Charts boot data."""
    return jsonify(service().rules_summary())


# ------------------------------------------------------------------ rules
def _rule_view(rule_id):
    return next((r for r in service().rules_view() if r['id'] == rule_id), None)


@notify_bp.route('/api/notify/rules', methods=['POST'])
def create_rule():
    try:
        body = _body()
        svc = service()
        taken = {r['id'] for r in svc.config.get()['rules']}
        name, series = body.get('name'), body.get('series')
        if not (isinstance(name, str) and name.strip()):
            name = series[0] if isinstance(series, list) and series and isinstance(series[0], str) else \
                series if isinstance(series, str) else 'alert'
        rid = _new_id(name, taken)
        clean, _ = compile_rule({**body, 'id': rid})
        svc.config.update(lambda raw: raw.setdefault('rules', []).append(clean))
    except (RuleError, StoreError) as e:
        return _err(e)
    return jsonify({'success': True, 'rule': _rule_view(rid)})


@notify_bp.route('/api/notify/rules/<rule_id>', methods=['PUT'])
def update_rule(rule_id):
    try:
        body = _body()
        svc = service()
        clean, _ = compile_rule({**body, 'id': rule_id})
        missing = []

        def put(raw):
            rules = raw.setdefault('rules', [])
            i = _find(rules, rule_id)
            if i is None:
                missing.append(rule_id)
                return False
            rules[i] = clean
        svc.config.update(put)
        if missing:
            return _err('no such rule', 404)
    except (RuleError, StoreError) as e:
        return _err(e)
    return jsonify({'success': True, 'rule': _rule_view(rule_id)})


@notify_bp.route('/api/notify/rules/<rule_id>', methods=['DELETE'])
def delete_rule(rule_id):
    svc = service()
    gone = []

    def drop(raw):
        rules = raw.get('rules') or []
        i = _find(rules, rule_id)
        if i is None:
            return False
        gone.append(rules.pop(i))
    try:
        svc.config.update(drop)
    except StoreError as e:
        return _err(e)
    if not gone:
        return _err('no such rule', 404)
    svc.state.reset_rule(rule_id)
    return jsonify({'success': True})


@notify_bp.route('/api/notify/rules/preview', methods=['POST'])
def preview_rule():
    """Validate a draft, read its current value and replay its last `days` days. Never writes."""
    try:
        body = _body()
    except StoreError as e:
        return _err(e)
    days = body.get('days', 7)
    if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= 30:
        return _err('days must be a whole number from 1 to 30')
    rule = body.get('rule')
    if not isinstance(rule, dict):
        return _err('rule must be an object')
    try:
        return jsonify(call_blocking(service().preview, rule, days))
    except Exception as e:
        return _err(e, 500)


# ------------------------------------------------------------------ channels
@notify_bp.route('/api/notify/channels', methods=['POST'])
def create_channel():
    try:
        body = _body()
        svc = service()
        cfg = validate_channel(body)
        cid = _new_id(cfg['name'], {c['id'] for c in svc.config.get()['channels']})
        svc.config.update(lambda raw: raw.setdefault('channels', []).append({'id': cid, **cfg}))
    except (ConfigError, StoreError) as e:
        return _err(e)
    return jsonify({'success': True, 'channel': next(c for c in svc.channels_view() if c['id'] == cid)})


def _saved_channel(cid):
    raw = service().config.raw()
    i = _find(raw.get('channels') or [], cid)
    return None if i is None else raw['channels'][i]


@notify_bp.route('/api/notify/channels/<cid>', methods=['PUT'])
def update_channel(cid):
    try:
        body = _body()
        svc = service()
        existing = _saved_channel(cid)
        if existing is None:
            return _err('no such channel', 404)
        cfg = {'id': cid, **validate_channel(body, existing)}

        def put(raw):
            raw['channels'][_find(raw['channels'], cid)] = cfg
        svc.config.update(put)
    except (ConfigError, StoreError) as e:
        return _err(e)
    return jsonify({'success': True, 'channel': next(c for c in svc.channels_view() if c['id'] == cid)})


@notify_bp.route('/api/notify/channels/<cid>', methods=['DELETE'])
def delete_channel(cid):
    gone = []

    def drop(raw):
        chans = raw.get('channels') or []
        i = _find(chans, cid)
        if i is None:
            return False
        gone.append(chans.pop(i))
    try:
        service().config.update(drop)
    except StoreError as e:
        return _err(e)
    if not gone:
        return _err('no such channel', 404)
    return jsonify({'success': True})


@notify_bp.route('/api/notify/channels/test', methods=['POST'])
def test_channel():
    """Send a test right now through a saved channel ({"id"}) or a draft
    ({"channel": {...}}; an empty secret uses the saved channel's). Synchronous,
    so the dialog can show "Delivered" or the exact error."""
    try:
        body = _body()
        draft = body.get('channel')
        cid = body.get('id') or (draft or {}).get('id')
        existing = _saved_channel(cid) if isinstance(cid, str) else None
        if draft is not None:
            cfg = {'id': cid or 'draft', **validate_channel(draft, existing)}
        elif existing is not None:
            cfg = {'id': cid, **validate_channel(existing)}
        else:
            return _err('name a saved channel ("id") or send a draft ("channel")')
    except (ConfigError, StoreError) as e:
        return _err(e)
    host = socket.gethostname()
    # High, not default: ntfy.sh asks Firebase to wake an Android phone only for
    # priority >= 4, and holds anything lower until the phone is next used. A
    # test at default "worked" on iOS and in the Android app but never reached a
    # locked Android phone, which is the case a test is for.
    n = Notification(title=f'Test from {host}',
                     message=f'If you can read this, “{cfg["name"]}” works. Alerts from {host} will arrive here.',
                     priority='high', severity='info', source='test', key='test', click_path='/charts#alerts')
    result = service().dispatcher.send_now(cfg, n)
    return jsonify({'success': result['ok'], **result})


@notify_bp.route('/api/notify/channels/lookup', methods=['POST'])
def lookup_channel():
    """A form field's action button (Telegram's "Find my chat"): {channel:
    draft (an empty secret uses the saved channel's, named by its id), field}.
    Asks the service and returns {message, options: [{value, label, detail}]}.
    Reads only; nothing is saved or sent."""
    try:
        body = _body()
        draft = body.get('channel')
        field = body.get('field')
        if not isinstance(draft, dict) or not isinstance(field, str):
            return _err('send the draft ("channel") and the field to look up ("field")')
        cid = draft.get('id')
        existing = _saved_channel(cid) if isinstance(cid, str) else None
        return jsonify({'success': True, **lookup_channel_field(draft, field, existing)})
    except (ConfigError, StoreError) as e:
        return _err(e)
    except ChannelError as e:
        return _err(e, 502)


# ------------------------------------------------------------------ system / settings / pause
@notify_bp.route('/api/notify/system', methods=['PUT'])
def put_system():
    try:
        body = _body()
        svc = service()
        merged = validate_system({**svc.config.get()['system'], **body})
        svc.config.update(lambda raw: raw.__setitem__('system', merged))
    except StoreError as e:
        return _err(e)
    return jsonify({'success': True, 'system': service().config.get()['system']})


@notify_bp.route('/api/notify/services', methods=['PUT'])
def put_services():
    """Which services are watched and how ({watch, dashboard, hold, repeat,
    notify_recovered, priority, crash_priority}); keys left out are kept."""
    try:
        body = _body()
        svc = service()
        current = {k: v for k, v in svc.config.get()['services'].items() if not k.endswith('_s')}
        merged = validate_services({**current, **body})
        clean = {k: v for k, v in merged.items() if not k.endswith('_s')}
        svc.config.update(lambda raw: raw.__setitem__('services', clean))
    except StoreError as e:
        return _err(e)
    return jsonify({'success': True, 'services': svc.services.view()})


@notify_bp.route('/api/notify/settings', methods=['PUT'])
def put_settings():
    try:
        body = _body()
        svc = service()
        current = {k: v for k, v in svc.config.get()['settings'].items() if k != 'eval_interval_s'}
        merged = validate_settings({**current, **body})
        svc.config.update(lambda raw: raw.__setitem__('settings', merged))
    except StoreError as e:
        return _err(e)
    return jsonify({'success': True, 'settings': merged})


@notify_bp.route('/api/notify/mute', methods=['POST'])
def mute():
    """Pause every notification for `minutes` (0 = resume now). Rules keep evaluating."""
    try:
        body = _body()
    except StoreError as e:
        return _err(e)
    minutes = body.get('minutes')
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 0 <= minutes <= 7 * 24 * 60:
        return _err('minutes must be a whole number from 0 to 10080')
    until = time.time() + minutes * 60 if minutes else None
    service().state.set_muted_until(until)
    return jsonify({'success': True, 'muted_until': until})
