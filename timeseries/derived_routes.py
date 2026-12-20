"""
/api/timeseries/derived: create, edit, delete and preview formula series
(timeseries/derived.py). Registered on timeseries_bp.

Formula series are listed with every other series by /api/timeseries/list
(category "Formulas", with their definition under `derived`) and read by id
through the usual data routes.
"""
import time

from flask import jsonify, request

from utils.subprocess_helper import call_blocking
from timeseries import routes as _ts
from timeseries.routes import timeseries_bp
from timeseries import derived

PREVIEW_POINTS = 240
PREVIEW_MAX_HOURS = 24 * 31


def _db():
    return _ts.timeseries_db  # looked up each time: tests swap the DB


def _stored_meta(sid):
    return _ts.series_meta(sid, with_derived=False)


def _error(e, status=400):
    field = getattr(e, 'field', None)
    return jsonify({'success': False, 'error': str(e), 'field': field}), status


def _entry(sid):
    for e in _ts.derived_entries():
        if e['id'] == sid:
            return e
    return None


@timeseries_bp.route('/api/timeseries/derived', methods=['POST'])
def derived_create():
    try:
        clean = derived.clean_definition(request.get_json(silent=True), _stored_meta)
    except derived.FormulaError as e:
        return _error(e)
    db = _db()
    with db.write_lock:
        made = call_blocking(db.derived.create, clean)
    return jsonify({'success': True, 'series': _entry(made['id'])}), 201


@timeseries_bp.route('/api/timeseries/derived/<sid>', methods=['PUT'])
def derived_update(sid):
    if not derived.is_derived_id(sid) or not _db().derived.get(sid):
        return jsonify({'success': False, 'error': 'No such formula series'}), 404
    try:
        clean = derived.clean_definition(request.get_json(silent=True), _stored_meta)
    except derived.FormulaError as e:
        return _error(e)
    db = _db()
    with db.write_lock:
        call_blocking(db.derived.update, sid, clean)
    return jsonify({'success': True, 'series': _entry(sid)})


@timeseries_bp.route('/api/timeseries/derived/<sid>', methods=['DELETE'])
def derived_delete(sid):
    db = _db()
    if not derived.is_derived_id(sid):
        return jsonify({'success': False, 'error': 'No such formula series'}), 404
    with db.write_lock:
        gone = call_blocking(db.derived.delete, sid)
    if not gone:
        return jsonify({'success': False, 'error': 'No such formula series'}), 404
    return jsonify({'success': True})


@timeseries_bp.route('/api/timeseries/derived/preview', methods=['POST'])
def derived_preview():
    """A draft formula over the last `hours` (default 24): its points (for a
    sparkline), latest value, range, and the units its inputs suggest. Checks
    the inputs and formula like a save would, but not the name. Never writes."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return jsonify({'success': False, 'error': 'Expected a JSON object'}), 400
    draft = dict(body, name=body.get('name') or 'Preview', units=body.get('units') or '')
    try:
        clean = derived.clean_definition(draft, _stored_meta)
    except derived.FormulaError as e:
        return _error(e)
    hours = body.get('hours', 24)
    if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not (0 < hours <= PREVIEW_MAX_HOURS):
        return jsonify({'success': False, 'error': f'hours must be between 0 and {PREVIEW_MAX_HOURS}'}), 400
    end = time.time()
    start = end - hours * 3600
    db = _db()
    points = call_blocking(db.evaluate_formula, clean, start, end, PREVIEW_POINTS)
    values = [p['value'] for p in points]
    if len(points) > PREVIEW_POINTS:
        points = db._downsample_lttb(points, PREVIEW_POINTS)
    input_units = {}
    for var, sid in clean['inputs'].items():
        meta = _stored_meta(sid)
        input_units[var] = meta['units'] if meta else ''
    return jsonify({
        'success': True,
        'points': [{'timestamp': round(p['timestamp'], 3), 'value': p['value']} for p in points],
        'latest': ({'timestamp': points[-1]['timestamp'], 'value': points[-1]['value']} if points else None),
        'min': min(values) if values else None,
        'max': max(values) if values else None,
        'count': len(values),
        'hours': hours,
        'units_hint': derived.units_hint(clean['expr'], input_units),
    })
