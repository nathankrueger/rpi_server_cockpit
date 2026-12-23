"""
/api/timeseries/analyses (what can be asked) and /api/timeseries/analyze (ask
it of some series). See timeseries/analysis.py. Registered on timeseries_bp.

Neither writes anything: which analyses a chart carries is part of its config
(chartConfigs), like its series and colors.
"""
import time

from flask import jsonify, request

from utils.subprocess_helper import call_blocking
from timeseries import analysis, predict_help
from timeseries import routes as _ts
from timeseries.config import get_timeseries_info
from timeseries.maintenance import slug
from timeseries.routes import timeseries_bp

MAX_ITEMS = 32
MAX_OTHERS = 200
# An answer changes over hours, and each one reads a series' whole history:
# every open tab and Live tick within this time gets the same one.
RESULT_TTL_S = 300
SHARED_TTL_S = 3600         # what analyses keep in Context.cache (recorded discharges)

_results: dict = {}         # (type, series, params) -> (time, result)
_shared: dict = {}
_shared_at = 0.0
_for_db = None


def invalidate():
    """Forget every answer (the data changed under them: a rename, a clear)."""
    global _shared
    _results.clear()
    _shared = {}


def _caches():
    global _shared, _shared_at, _for_db
    now = time.time()
    if _for_db is not _ts.timeseries_db:    # tests swap the DB
        _for_db = _ts.timeseries_db
        invalidate()
    if now - _shared_at > SHARED_TTL_S:
        _shared, _shared_at = {}, now
    for key in [k for k, (at, _) in _results.items() if now - at > RESULT_TTL_S]:
        del _results[key]
    return _results, _shared


def _kind(meta):
    """What a node's series measures, whichever node it is: its id without the
    node's name (batteryvoltage_voltage). None for a series of no node."""
    prefix = slug(meta['node']) + '_' if meta.get('node') else None
    return meta['id'][len(prefix):] or None if prefix and meta['id'].startswith(prefix) else None


def _stored_series():
    return [{'id': m['id'], 'name': m['name'], 'units': m.get('units') or '', 'kind': _kind(m),
             'gateway': m.get('gateway'), 'node_id': m.get('node_id')}
            for m in get_timeseries_info() + _ts.timeseries_db.list_external_timeseries()]


def _alerts(sid):
    """The series' enabled above/below alert rules, as an analysis reads them
    (ctx.alerts). None configured, or notifications unavailable: none."""
    try:
        import notify
        rules = notify.service().config.get()['rules']
    except Exception:
        return []
    out = []
    for entry in rules:
        r = entry.get('rule')
        if r and r.enabled and r.op in ('above', 'below') and sid in r.series:
            out.append({'op': r.op, 'value': r.value, 'name': r.name})
    return sorted(out, key=lambda a: (a['op'], a['value'], a['name']))


def _others(item):
    """The item's `others` (the kind's analyses on the charts), as far as they make sense."""
    others = item.get('others')
    return [{'series_id': o['series_id'], 'params': o['params']}
            for o in (others if isinstance(others, list) else [])[:MAX_OTHERS]
            if isinstance(o, dict) and isinstance(o.get('series_id'), str) and isinstance(o.get('params'), dict)]


def _run(item, listing):
    if not isinstance(item, dict):
        return {'error': 'Expected {type, series_id, params}'}
    kind, sid, params = str(item.get('type')), item.get('series_id'), item.get('params')
    meta = _ts.series_meta(sid) if isinstance(sid, str) else None
    if not meta:
        return {'error': 'Series not found'}
    results, shared = _caches()
    alerts = _alerts(sid)
    others = _others(item) if kind in analysis.REGISTRY and analysis.REGISTRY[kind].suggests else []
    # an alert added, moved or turned off is another question, and so is newer outside data
    key = (kind, sid, repr(sorted(params.items(), key=str)) if isinstance(params, dict) else repr(params), repr(alerts),
           analysis.REGISTRY[kind].version() if kind in analysis.REGISTRY else None, repr(others))
    try:
        if key in results:
            return results[key][1]
        ctx = analysis.Context(_ts.timeseries_db, sid, meta, all_series=lambda: listing, cache=shared, alerts=alerts,
                               others=others)
        result = call_blocking(analysis.analyze, ctx, kind, params)
    except analysis.AnalysisError as e:
        return {'error': str(e), 'field': e.field, 'fields': e.fields}
    results[key] = (time.time(), result)
    return result


@timeseries_bp.route('/help/predictions')
def help_predictions_page():
    """How "Predict from weather" works: the words are in the template, its
    numbers and charts come from the code itself (predict_help.py)."""
    from routes.boot import render_page         # here, as in routes.charts_page()
    return render_page('help_predictions.html', c=predict_help.constants(),
                       ex=call_blocking(predict_help.examples))


@timeseries_bp.route('/api/timeseries/analyses')
def analysis_types():
    return jsonify({'analyses': [cls.info() for cls in analysis.REGISTRY.values()]})


@timeseries_bp.route('/api/timeseries/analyze', methods=['POST'])
def analyze_series():
    """{items: [{type, series_id, params, others?}]} -> {results: [...]}, in
    order; one that can't be answered is {error, field, fields} and doesn't hold
    up the rest. `others`, for a kind that `suggests`: its analyses on the
    charts, [{series_id, params}], which a new one's defaults take after."""
    body = request.get_json(silent=True)
    items = body.get('items') if isinstance(body, dict) else None
    if not isinstance(items, list) or not items:
        return jsonify({'error': 'Expected {items: [{type, series_id, params}]}'}), 400
    if len(items) > MAX_ITEMS:
        return jsonify({'error': f'At most {MAX_ITEMS} at a time'}), 400
    listing = _stored_series()
    return jsonify({'results': [_run(item, listing) for item in items]})
