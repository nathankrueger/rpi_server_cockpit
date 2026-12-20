"""
/api/sources/<name>: weather-station sources for Charts → Data → Sources,
`ambient` (Ambient Weather Network, timeseries/ambient.py) and `wunderground`
(Weather Underground, timeseries/wunderground.py). Registered on timeseries_bp.

GET  /api/sources/<name>           status: keys set (never the keys), stations, their readings, history job
PUT  /api/sources/<name>           a change: keys, enabled, forget, stations / devices and their readings
POST /api/sources/<name>/test      what some keys (+ a station id) read; saves nothing
POST /api/sources/<name>/backfill  {days}: fetch that much history in the background

Calls to the services run in the request's own (green) thread, like the
notification channels' Test: under eventlet the socket is cooperative, and a
green socket must not be used from a tpool OS thread.
"""
from flask import abort, jsonify, request

from timeseries.routes import timeseries_bp
from timeseries import ambient, wunderground
from timeseries.station_source import SourceError

SOURCES = {'ambient': ambient, 'wunderground': wunderground}


def _source(name):
    module = SOURCES.get(name)
    if module is None:
        abort(404)
    return module.get_source()


def _err(e):
    return jsonify({'success': False, 'error': str(e)}), getattr(e, 'status', 400)


def _body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise SourceError('Expected a JSON object')
    return body


@timeseries_bp.route('/api/sources/<name>', methods=['GET'])
def source_status(name):
    return jsonify(_source(name).status())


@timeseries_bp.route('/api/sources/<name>', methods=['PUT'])
def source_update(name):
    src = _source(name)
    try:
        return jsonify(src.update(_body()))
    except SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/<name>/test', methods=['POST'])
def source_test(name):
    src = _source(name)
    try:
        return jsonify(dict(src.test_from(_body()), success=True))
    except SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/<name>/backfill', methods=['POST'])
def source_backfill(name):
    src = _source(name)
    try:
        return jsonify({'success': True, 'backfill': src.start_backfill(_body().get('days'))})
    except SourceError as e:
        return _err(e)
