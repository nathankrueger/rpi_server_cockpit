"""
/api/sources: the weather-station sources for Charts → Data → Sources, any
number of each type (timeseries/sources.py keeps the list; the types are
timeseries/ambient.py and timeseries/wunderground.py). Registered on
timeseries_bp.

GET    /api/sources                  {types, sources: [status…]}
POST   /api/sources                  {type, keys…, stations?, name?}: connect a new one (201; nothing saved if refused)
GET    /api/sources/<id>             one source's status: keys set (never the keys), stations, their readings, history job
PUT    /api/sources/<id>             a change: name, keys, enabled, stations / devices: their readings and names
DELETE /api/sources/<id>             remove it: stops polling, deletes its keys (what it recorded stays)
POST   /api/sources/<id>/test        what some keys (+ a station id) read; saves nothing
POST   /api/sources/<id>/backfill    {days}: fetch that much history in the background
GET    /api/forecast                 the weather forecast's status (timeseries/forecast.py; also in GET /api/sources)
PUT    /api/forecast                 {latitude, longitude} | {from_station: true}, series, enabled
DELETE /api/forecast                 forget the location (the forecast stops); → the status

Calls to the services run in the request's own (green) thread, like the
notification channels' Test: under eventlet the socket is cooperative, and a
green socket must not be used from a tpool OS thread.
"""
from flask import jsonify, request

from timeseries.forecast import get_forecast
from timeseries.routes import timeseries_bp
from timeseries.sources import TYPES, get_registry
from timeseries.station_source import SourceError


def _missing():
    return jsonify({'success': False, 'error': 'No such source (it may have been removed).'}), 404


def _err(e):
    return jsonify({'success': False, 'error': str(e)}), getattr(e, 'status', 400)


def _body():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        raise SourceError('Expected a JSON object')
    return body


def _types():
    return [{'type': kind, 'label': cls.LABEL} for kind, cls in TYPES.items()]


@timeseries_bp.route('/api/sources', methods=['GET'])
def sources_list():
    return jsonify({'types': _types(), 'sources': [src.status() for src in get_registry().list()],
                    'forecast': get_forecast().status()})


@timeseries_bp.route('/api/sources', methods=['POST'])
def sources_create():
    try:
        body = _body()
        src = get_registry().create(body.get('type'), body)
        return jsonify(src.status()), 201
    except SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/<source_id>', methods=['GET'])
def source_status(source_id):
    src = get_registry().get(source_id)
    return jsonify(src.status()) if src else _missing()


@timeseries_bp.route('/api/sources/<source_id>', methods=['PUT'])
def source_update(source_id):
    src = get_registry().get(source_id)
    if not src:
        return _missing()
    try:
        return jsonify(src.update(_body()))
    except SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/<source_id>', methods=['DELETE'])
def source_remove(source_id):
    if not get_registry().remove(source_id):
        return _missing()
    return jsonify({'success': True})


@timeseries_bp.route('/api/sources/<source_id>/test', methods=['POST'])
def source_test(source_id):
    src = get_registry().get(source_id)
    if not src:
        return _missing()
    try:
        return jsonify(dict(src.test_from(_body()), success=True))
    except SourceError as e:
        return _err(e)


@timeseries_bp.route('/api/sources/<source_id>/backfill', methods=['POST'])
def source_backfill(source_id):
    src = get_registry().get(source_id)
    if not src:
        return _missing()
    try:
        return jsonify({'success': True, 'backfill': src.start_backfill(_body().get('days'))})
    except SourceError as e:
        return _err(e)


def _forecast_changed():
    from timeseries import analysis_routes     # answers made with the old forecast
    analysis_routes.invalidate()


@timeseries_bp.route('/api/forecast', methods=['GET'])
def forecast_status():
    return jsonify(get_forecast().status())


@timeseries_bp.route('/api/forecast', methods=['PUT'])
def forecast_update():
    try:
        status = get_forecast().update(_body())
    except SourceError as e:
        return _err(e)
    _forecast_changed()
    return jsonify(status)


@timeseries_bp.route('/api/forecast', methods=['DELETE'])
def forecast_remove():
    get_forecast().remove()
    _forecast_changed()
    return jsonify(get_forecast().status())
