"""
/api/sources/ambient: the Ambient Weather Network source (timeseries/ambient.py)
for Charts → Data → Sources. Registered on timeseries_bp.

GET  /api/sources/ambient           status: keys set (never the keys), stations, their readings, history job
PUT  /api/sources/ambient           {enabled?, application_key?, api_key?, forget?, devices?: {mac: {fields}}}
POST /api/sources/ambient/test      {application_key?, api_key?}: the stations those keys see (saves nothing)
POST /api/sources/ambient/backfill  {days}: fetch that much history in the background

Calls to Ambient Weather run in the request's own (green) thread, like the
notification channels' Test: under eventlet the socket is cooperative, and a
green socket must not be used from a tpool OS thread.
"""
from flask import jsonify, request

from timeseries.routes import timeseries_bp
from timeseries import ambient


def _err(e):
    return jsonify({'success': False, 'error': str(e)}), getattr(e, 'status', 400)


@timeseries_bp.route('/api/sources/ambient', methods=['GET'])
def ambient_status():
    return jsonify(ambient.get_source().status())


@timeseries_bp.route('/api/sources/ambient', methods=['PUT'])
def ambient_update():
    try:
        return jsonify(ambient.get_source().update(request.get_json(silent=True)))
    except ambient.SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/ambient/test', methods=['POST'])
def ambient_test():
    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({'success': False, 'error': 'Expected a JSON object'}), 400
    try:
        devices = ambient.get_source().test(body.get('application_key'), body.get('api_key'))
    except ambient.SourceError as e:
        return _err(e)
    return jsonify({'success': True, 'devices': devices})


@timeseries_bp.route('/api/sources/ambient/backfill', methods=['POST'])
def ambient_backfill():
    body = request.get_json(silent=True) or {}
    try:
        job = ambient.get_source().start_backfill(body.get('days') if isinstance(body, dict) else None)
    except ambient.SourceError as e:
        return _err(e)
    return jsonify({'success': True, 'backfill': job})
