"""HTTP API for data management (the Charts page's Data dialog).

Plans are always recomputed server-side; the client only names what it
wants. Long operations return a job id to poll (GET /api/data/job/<id>).
"""
import time

from flask import jsonify, request

from timeseries.config import get_timeseries
from timeseries.data_jobs import JobRunner, next_prune_time
from timeseries.maintenance import DataError, Maintenance
from timeseries import gateways
from timeseries import routes as _ts_routes
from timeseries.routes import timeseries_bp
from utils.subprocess_helper import call_blocking

_maintenance = None
_runner = None
_stats_cache = {'at': 0.0, 'stats': None, 'db': None}
STATS_TTL = 60.0


def get_maintenance() -> Maintenance:
    global _maintenance
    db_path = _ts_routes.timeseries_db.db_path  # looked up each time: tests swap the DB
    if _maintenance is None or _maintenance.db_path != db_path:
        _maintenance = Maintenance(db_path, is_builtin=lambda sid: get_timeseries(sid) is not None)
    return _maintenance


def get_runner() -> JobRunner:
    global _runner
    if _runner is None or _runner.m is not get_maintenance():
        _runner = JobRunner(get_maintenance(), on_change=_data_changed)
    return _runner


def _data_changed():
    """After every job: series were renamed, cleared or pruned."""
    from . import analysis_routes   # loaded after this module (timeseries/__init__.py)
    invalidate_stats()
    analysis_routes.invalidate()


def invalidate_stats():
    _stats_cache.update(at=0.0, stats=None)


def _stats(force=False):
    m = get_maintenance()
    stale = _stats_cache['db'] != m.db_path or time.time() - _stats_cache['at'] > STATS_TTL
    if force or stale or _stats_cache['stats'] is None:
        _stats_cache.update(stats=call_blocking(m.series_stats), at=time.time(), db=m.db_path)
    return _stats_cache['stats']


def _err(e, status=400):
    return jsonify({'success': False, 'error': str(e)}), status


def _body():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise DataError('expected a JSON object')
    return data


def _series_ids(data, stats):
    ids = data.get('series_ids')
    if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
        raise DataError('series_ids must be a non-empty list of ids')
    known = set(stats) | set(get_maintenance().external_series())
    unknown = [i for i in ids if i not in known]
    if unknown:
        raise DataError(f'Unknown series: {", ".join(unknown[:5])}')
    return list(dict.fromkeys(ids))


def _time(v, name):
    if v is None:
        return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise DataError(f'{name} must be a unix timestamp')
    return float(v)


@timeseries_bp.route('/api/data/overview')
def data_overview():
    m = get_maintenance()
    runner = get_runner()
    stats = _stats(force=request.args.get('refresh') == '1')
    last_prune = runner.last_prune or next((o for o in m.operations(limit=200) if o.get('kind') == 'prune'), None)
    return jsonify({
        'stats': stats,
        'stats_at': _stats_cache['at'],
        # `gateways`: two or more pushing the same series (gateways.py), normally []
        'nodes': [dict(n, gateways=gateways.shared(n['series'])) for n in m.nodes(stats)],
        'external': m.external_series(),
        'policies': m.get_policies(),
        'disk': m.disk_status(),
        'backup': m.backup_info(),
        'job': runner.snapshot(),
        'schedule': {'next_run': next_prune_time().timestamp(), 'last_run': last_prune},
        'operations': m.operations(limit=40),
    })


@timeseries_bp.route('/api/data/rename/plan', methods=['POST'])
def data_rename_plan():
    try:
        data = _body()
        return jsonify({'success': True, 'plan': call_blocking(get_maintenance().plan_rename, data.get('from'), data.get('to'))})
    except DataError as e:
        return _err(e)


@timeseries_bp.route('/api/data/rename', methods=['POST'])
def data_rename():
    try:
        data = _body()
        # Planning reads the whole node (seconds on a big one): off the event loop.
        # The job itself is started here, on the loop, where spawning is safe.
        plan = call_blocking(get_maintenance().plan_rename, data.get('from'), data.get('to'))
        job = get_runner().rename(plan['from'], plan['to'], backup=data.get('backup', True) is not False, plan=plan)
        return jsonify({'success': True, 'job': job})
    except DataError as e:
        return _err(e, 409 if 'running' in str(e) else 400)


@timeseries_bp.route('/api/data/delete_node/plan', methods=['POST'])
def data_delete_node_plan():
    try:
        return jsonify({'success': True, 'plan': call_blocking(get_maintenance().plan_delete_node, _body().get('name'))})
    except DataError as e:
        return _err(e)


@timeseries_bp.route('/api/data/delete_node', methods=['POST'])
def data_delete_node():
    try:
        data = _body()
        plan = call_blocking(get_maintenance().plan_delete_node, data.get('name'))
        job = get_runner().delete_node(plan['name'], backup=data.get('backup', True) is not False, plan=plan)
        return jsonify({'success': True, 'job': job})
    except DataError as e:
        return _err(e, 409 if 'running' in str(e) else 400)


@timeseries_bp.route('/api/data/clear/plan', methods=['POST'])
def data_clear_plan():
    try:
        data = _body()
        ids = _series_ids(data, _stats())
        start, end = _time(data.get('start'), 'start'), _time(data.get('end'), 'end')
        return jsonify({'success': True, 'samples': call_blocking(get_maintenance().count_range, ids, start, end)})
    except DataError as e:
        return _err(e)


@timeseries_bp.route('/api/data/clear', methods=['POST'])
def data_clear():
    try:
        data = _body()
        ids = _series_ids(data, _stats())
        start, end = _time(data.get('start'), 'start'), _time(data.get('end'), 'end')
        if start is not None and end is not None and start > end:
            raise DataError('The start must be before the end')
        job = get_runner().clear(ids, start, end, backup=data.get('backup', True) is not False)
        return jsonify({'success': True, 'job': job})
    except DataError as e:
        return _err(e, 409 if 'running' in str(e) else 400)


@timeseries_bp.route('/api/data/delete_series', methods=['POST'])
def data_delete_series():
    try:
        data = _body()
        ids = _series_ids(data, _stats())
        builtin = [i for i in ids if get_timeseries(i) is not None]
        if builtin:
            raise DataError(f'Built-in series can’t be deleted (clear their data instead): {", ".join(builtin)}')
        job = get_runner().delete_series(ids, backup=data.get('backup', True) is not False)
        return jsonify({'success': True, 'job': job})
    except DataError as e:
        return _err(e, 409 if 'running' in str(e) else 400)


@timeseries_bp.route('/api/data/retention', methods=['GET'])
def data_retention_get():
    return jsonify({'policies': get_maintenance().get_policies()})


@timeseries_bp.route('/api/data/retention', methods=['PUT'])
def data_retention_put():
    try:
        data = _body()
        policies = data.get('policies')
        if not isinstance(policies, dict):
            raise DataError('policies must be an object of scope -> days | null')
        get_maintenance().set_policies(policies)
        return jsonify({'success': True, 'policies': get_maintenance().get_policies()})
    except DataError as e:
        return _err(e)


@timeseries_bp.route('/api/data/retention/preview', methods=['POST'])
def data_retention_preview():
    """What the given (unsaved) policies would delete right now."""
    try:
        data = _body()
        policies = data.get('policies')
        if policies is not None and not isinstance(policies, dict):
            raise DataError('policies must be an object')
        plan = call_blocking(get_maintenance().plan_prune, None, policies)
        return jsonify({'success': True, 'plan': plan, 'samples': sum(p['samples'] for p in plan)})
    except DataError as e:
        return _err(e)


@timeseries_bp.route('/api/data/retention/run', methods=['POST'])
def data_retention_run():
    try:
        data = _body()
        job = get_runner().prune(backup=data.get('backup', True) is not False, reason='Applying retention now')
        return jsonify({'success': True, 'job': job})
    except DataError as e:
        return _err(e, 409 if 'running' in str(e) else 400)


@timeseries_bp.route('/api/data/backup', methods=['POST'])
def data_backup():
    try:
        return jsonify({'success': True, 'job': get_runner().backup_now()})
    except DataError as e:
        return _err(e, 409)


@timeseries_bp.route('/api/data/job/<job_id>')
def data_job(job_id):
    job = get_runner().get(job_id)
    if not job:
        return _err('No such job', 404)
    return jsonify({'success': True, 'job': job})


@timeseries_bp.route('/api/timeseries/renames')
def data_renames():
    """Series id renames after `since` (a seq), for clients to remap saved charts/sensor picks."""
    try:
        since = int(request.args.get('since', 0))
    except ValueError:
        return _err('since must be an integer')
    return jsonify({'renames': get_maintenance().renames_since(since)})
