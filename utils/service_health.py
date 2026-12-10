"""Application-level health for services that expose it.

systemd only knows whether a unit's process is running. A running process can
still be useless: on 2026-12-06 manserv's USB controller died, the gateway's
LoRa adapter vanished, and the gateway sat in radio-recovery mode for 3.7 days
while its tile said "Running". A service can opt in to a deeper check with a
`health_url` in its config; the dashboard polls it (background/service_broadcaster.py)
and shows a running-but-unhealthy service as degraded.

Contract (GET health_url -> JSON object):
  ok       true (working) | false (needs attention) | null (unknown, e.g. starting)
  summary  short human phrase, e.g. "Radio disconnected"
  since    optional epoch seconds the current problem started
  detail   optional longer text (e.g. the error message), shown in the tooltip

A 404/405/501 means the service doesn't offer health (e.g. an older build), so
nothing is shown. Any other failure while the unit has been up for more than
HEALTH_GRACE_S is itself reported as "Not answering its health check".
"""
import json
import urllib.error
import urllib.request

HEALTH_TIMEOUT_S = 3
HEALTH_POLL_INTERVAL_S = 10
# A unit that just (re)started may not be listening yet: don't flag it.
HEALTH_GRACE_S = 60
MAX_SUMMARY = 120
MAX_DETAIL = 300
MAX_BODY = 64 * 1024
UNREACHABLE_SUMMARY = 'Not answering its health check'


def normalize(payload, now):
    """Validate a health response into {ok, summary, since, checked[, detail]}, or None
    if it doesn't follow the contract."""
    if not isinstance(payload, dict):
        return None
    ok = payload.get('ok')
    # Identity, not `in`: 1 == True and 0 == False, and a number isn't the contract
    if not (ok is True or ok is False or ok is None):
        return None
    summary = payload.get('summary')
    summary = ' '.join(summary.split())[:MAX_SUMMARY] if isinstance(summary, str) else ''
    detail = payload.get('detail')
    detail = ' '.join(detail.split())[:MAX_DETAIL] if isinstance(detail, str) else ''
    since = payload.get('since')
    # Reject nonsense (bools, strings, the future beyond clock skew)
    if isinstance(since, bool) or not isinstance(since, (int, float)) or not (0 < since <= now + 300):
        since = None
    health = {
        'ok': ok,
        'summary': summary,
        'since': round(min(since, now), 1) if since else None,
        'checked': round(now, 1),
    }
    if detail:
        health['detail'] = detail
    return health


def fetch_health(url, timeout=HEALTH_TIMEOUT_S):
    """GET a health URL. Returns (kind, value):
      ('ok', payload)          a JSON body (not yet validated)
      ('unsupported', None)    404 / 405 / 501: no health endpoint
      ('unreachable', reason)  anything else (refused, timeout, bad JSON, 5xx)
    """
    try:
        req = urllib.request.Request(url, headers={'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = resp.read(MAX_BODY + 1)
        if len(body) > MAX_BODY:
            return 'unreachable', 'response too large'
        return 'ok', json.loads(body)
    except urllib.error.HTTPError as e:
        if e.code in (404, 405, 501):
            return 'unsupported', None
        return 'unreachable', f'HTTP {e.code}'
    except (urllib.error.URLError, OSError, ValueError) as e:
        return 'unreachable', str(getattr(e, 'reason', e))


def evaluate(services, unit_status, now, first_failure, fetch=fetch_health):
    """One polling pass. Returns {service_id: health} for every service with a
    `health_url` that is running and has something to show.

    unit_status   {service_id: status entry} from the broadcaster (running, since)
    first_failure {service_id: epoch}, kept across passes by the caller: when a
                  run of unreachable checks began, which becomes `since`.
    """
    results = {}
    for service in services:
        sid, url = service.get('id'), service.get('health_url')
        if not sid or not url:
            continue
        st = unit_status.get(sid)
        if not isinstance(st, dict) or not st.get('running'):
            first_failure.pop(sid, None)  # a stopped unit shows as stopped, not degraded
            continue
        kind, value = fetch(url)
        health = normalize(value, now) if kind == 'ok' else None
        if kind == 'ok' and health is None:
            kind, value = 'unreachable', 'invalid health response'
        if kind == 'ok':
            first_failure.pop(sid, None)
            results[sid] = health
        elif kind == 'unsupported':
            first_failure.pop(sid, None)
        else:
            started = st.get('since')
            if isinstance(started, (int, float)) and now - started < HEALTH_GRACE_S:
                continue
            began = first_failure.setdefault(sid, now)
            results[sid] = {'ok': False, 'summary': UNREACHABLE_SUMMARY, 'since': round(began, 1),
                            'checked': round(now, 1), 'detail': str(value)[:MAX_DETAIL]}
    return results
