"""
Flask routes for timeseries API endpoints.

This module contains all REST API endpoints related to timeseries data
and charting functionality.
"""

import math
from datetime import datetime

from flask import Blueprint, jsonify, request

from utils.subprocess_helper import call_blocking
from .config import get_all_timeseries, get_timeseries, get_timeseries_info
from .db import TimeseriesDB
from . import derived
from . import gateways


# Create a Blueprint for timeseries routes
timeseries_bp = Blueprint('timeseries', __name__)

# Initialize database (will be shared across all requests)
timeseries_db = TimeseriesDB('timeseries.db')

# Chart reads are offloaded with call_blocking(): sqlite3 runs in C and can't
# yield to eventlet, so a multi-second range query used to freeze every other
# request and WebSocket broadcast for its duration. The read methods take no
# lock and open their own connection, so they are safe in a tpool thread.
# Writes stay inline: they are quick and serialize on a (green) lock.


def _bad_identity(dp):
    """Optional explicit node identity a gateway sends: `node` (published name)
    and `node_id` (radio id). Returns an error string, or None if fine/absent."""
    for key in ('node', 'node_id'):
        v = dp.get(key)
        if v is not None and not (isinstance(v, str) and 0 < len(v) <= 128):
            return f'{key} must be a non-empty string of at most 128 characters'
    return None


def _parse_timestamp(value):
    """Return value as a finite float timestamp, None if absent, or raise ValueError."""
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError('timestamp must be a number')
    try:
        ts = float(value)
    except (TypeError, ValueError):
        raise ValueError('timestamp must be a number') from None
    if not math.isfinite(ts):
        raise ValueError('timestamp must be finite')
    return ts


def series_meta(sid, with_derived=True):
    """{name, units} of any series: built-in, external, or (unless
    with_derived is False) a formula series. None if there's no such series."""
    ts = get_timeseries(sid)
    if ts:
        return {'name': ts.getName(), 'units': ts.getUnits()}
    if derived.is_derived_id(sid):
        if not with_derived:
            return None
        d = timeseries_db.derived.get(sid)
        return {'name': d['name'], 'units': d['units']} if d else None
    ext = timeseries_db.get_external_timeseries(sid)
    return {'name': ext['name'], 'units': ext['units']} if ext else None


def derived_entries(metas=None):
    """Formula series as /api/timeseries/list entries (with their definition,
    which the formula editor opens)."""
    if metas is None:
        metas = {m['id']: m for m in get_timeseries_info() + timeseries_db.list_external_timeseries()}
    lookup = metas.get
    out = []
    for d in timeseries_db.derived.list():
        names = [lookup(sid)['name'] for sid in d['inputs'].values() if lookup(sid)]
        out.append({
            'id': d['id'], 'name': d['name'], 'units': d['units'], 'category': 'Formulas',
            'tags': ['formula'] + names, 'description': derived.describe(d, lookup),
            'derived': {'expr': d['expr'], 'inputs': d['inputs'],
                        'missing': [sid for sid in d['inputs'].values() if not lookup(sid)]},
        })
    return out


@timeseries_bp.route('/charts')
def charts_page():
    """Serve the timeseries charts page (with its boot data: routes/boot.py)."""
    # Imported here, not at the top: importing the routes package loads every
    # blueprint, and tests import timeseries on its own (tests/conftest.py).
    from routes.boot import render_page
    return render_page('charts.html')


@timeseries_bp.route('/api/timeseries/list')
def list_timeseries():
    """
    Get list of all available timeseries with metadata.
    Includes both local (built-in) and external (registered) timeseries.

    Returns:
        JSON array of timeseries with id, name, units, category, tags, description
    """
    # Get local timeseries
    all_timeseries = get_timeseries_info()

    # Add external timeseries from database
    external = timeseries_db.list_external_timeseries()
    all_timeseries.extend(external)

    # Formula series last (timeseries/derived.py)
    all_timeseries.extend(derived_entries({m['id']: m for m in all_timeseries}))

    return jsonify(all_timeseries)


@timeseries_bp.route('/api/timeseries/data/<timeseries_id>')
def get_timeseries_data(timeseries_id):
    """
    Get timeseries data for a specific timeseries within a time range.
    Works with both local (built-in) and external (registered) timeseries.

    Query parameters:
        start: Start timestamp (Unix seconds) - optional
        end: End timestamp (Unix seconds) - optional
        limit: Max number of points if no range specified - optional (default 1000)

    Returns:
        JSON object with:
            - id: timeseries ID
            - name: timeseries name
            - units: timeseries units
            - data: array of {timestamp, value} objects
    """
    meta = series_meta(timeseries_id)
    if not meta:
        return jsonify({'error': 'Timeseries not found'}), 404
    name, units = meta['name'], meta['units']

    start_time = request.args.get('start', type=float)
    end_time = request.args.get('end', type=float)
    limit = request.args.get('limit', default=1000, type=int)

    # Query data based on parameters
    if start_time is not None and end_time is not None:
        data = call_blocking(timeseries_db.query_range, timeseries_id, start_time, end_time)
    else:
        data = call_blocking(timeseries_db.query_latest, timeseries_id, limit)

    return jsonify({
        'id': timeseries_id,
        'name': name,
        'units': units,
        'data': data
    })


@timeseries_bp.route('/api/timeseries/data/batch', methods=['POST'])
def get_timeseries_data_batch():
    """
    Get data for multiple timeseries at once.
    Works with both local (built-in) and external (registered) timeseries.

    Request body:
        {
            "timeseries_ids": ["cpu_temperature", "gpu_temperature"],
            "start": 1234567890.0,  // optional
            "end": 1234567900.0,    // optional
            "limit": 1000,          // optional (for latest query)
            "max_datapoints": 10000, // optional (for downsampling)
            "downsample_algorithm": "lttb" // optional: "lttb" (default), "lttb_time" (points spread evenly over time) or "average"
        }

    Returns:
        JSON array of timeseries data objects
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON body'}), 400

    timeseries_ids = data.get('timeseries_ids', [])
    start_time = data.get('start')
    end_time = data.get('end')
    limit = data.get('limit', 1000)
    max_datapoints = data.get('max_datapoints')
    algorithm = data.get('downsample_algorithm', 'lttb')

    try:
        results = []
        for ts_id in timeseries_ids:
            # Built-in, external, or a formula series (computed from its inputs)
            meta = series_meta(ts_id)
            if not meta:
                continue  # Skip unknown timeseries
            name, units = meta['name'], meta['units']

            # Query data
            if start_time is not None and end_time is not None:
                ts_data = call_blocking(timeseries_db.query_range, ts_id, start_time, end_time,
                                        max_points=max_datapoints, algorithm=algorithm)
            else:
                ts_data = call_blocking(timeseries_db.query_latest, ts_id, limit)

            # Stored timestamps are time.time() floats, 17 digits of which the
            # last 4 are sub-millisecond noise no chart or CSV can show. Sent
            # to the millisecond, a 7-day, 9-series chart payload is 111 KB
            # gzipped instead of 146 KB (random digits don't compress).
            for point in ts_data:
                point['timestamp'] = round(point['timestamp'], 3)

            results.append({
                'id': ts_id,
                'name': name,
                'units': units,
                'data': ts_data
            })

        return jsonify(results)
    except Exception as e:
        return jsonify({'error': str(e)}), 500


@timeseries_bp.route('/api/timeseries/current')
def get_current_values():
    """
    Get current values for all timeseries (live data, not from database).

    Returns:
        JSON array of current values
    """
    results = []
    for ts in get_all_timeseries():
        value = ts.getCurrentValue()
        results.append({
            'id': ts.getId(),
            'name': ts.getName(),
            'units': ts.getUnits(),
            'value': value,
            'timestamp': datetime.now().timestamp()
        })

    return jsonify(results)


@timeseries_bp.route('/api/timeseries/ingest', methods=['POST'])
def ingest_timeseries_data():
    """
    Ingest external timeseries data (e.g., from remote IoT sensors).
    Auto-registers the timeseries if it doesn't exist.

    Request body (single datapoint):
        {
            "id": "garage_temp",           // required: unique identifier
            "name": "Garage Temperature",  // required: display name
            "units": "°F",                 // required: unit of measurement
            "value": 72.5,                 // required: the value to record
            "timestamp": 1234567890.0,     // optional: defaults to server time
            "category": "External",        // optional: category for grouping
            "tags": ["garage", "temp"],    // optional: searchable tags
            "description": "...",          // optional: human-readable description
            "gateway": "patio_gateway"     // optional: gateway ID that provides this data
        }

    Request body (batch):
        {
            "gateway": "patio_gateway",    // optional: applies to all datapoints
            "datapoints": [
                {"id": "garage_temp", "name": "Garage Temperature", "units": "°F", "value": 72.5},
                {"id": "garage_humidity", "name": "Garage Humidity", "units": "%", "value": 45.2}
            ]
        }

    Returns:
        JSON object with success status and count of ingested points
    """
    data = request.get_json()
    if not data:
        return jsonify({'success': False, 'error': 'No JSON data provided'}), 400
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Body must be a JSON object'}), 400

    # Handle batch ingestion
    if 'datapoints' in data:
        datapoints = data['datapoints']
        if not isinstance(datapoints, list):
            return jsonify({'success': False, 'error': 'datapoints must be an array'}), 400

        # Gateway can be specified at batch level or per-datapoint
        batch_gateway = data.get('gateway')

        # Validate every datapoint before registering anything, so a bad point
        # late in the batch can't leave earlier ones half-registered.
        timestamps = []
        for i, dp in enumerate(datapoints):
            # (A string datapoint used to slip through: `'id' in "...id..."` is a
            # substring test, and the dp['id'] below then raised a 500.)
            if not isinstance(dp, dict):
                return jsonify({'success': False, 'error': f'Datapoint {i} must be an object'}), 400
            if 'id' not in dp:
                return jsonify({'success': False, 'error': f'Missing id in datapoint {i}'}), 400
            if 'value' not in dp:
                return jsonify({'success': False, 'error': f'Missing value in datapoint {i}'}), 400
            if 'name' not in dp:
                return jsonify({'success': False, 'error': f'Missing name in datapoint {i}'}), 400
            if 'units' not in dp:
                return jsonify({'success': False, 'error': f'Missing units in datapoint {i}'}), 400
            bad = _bad_identity(dp)
            if bad:
                return jsonify({'success': False, 'error': f'Datapoint {i}: {bad}'}), 400

            if derived.is_derived_id(dp['id']):
                return jsonify({'success': False, 'error': f'IDs starting with "{derived.PREFIX}" are reserved for formula series (datapoint {i})'}), 400
            # Check for conflict with built-in timeseries
            if get_timeseries(dp['id']):
                return jsonify({'success': False, 'error': f'ID "{dp["id"]}" in datapoint {i} conflicts with a built-in timeseries'}), 400
            try:
                timestamps.append(_parse_timestamp(dp.get('timestamp')))
            except ValueError as e:
                return jsonify({'success': False, 'error': f'Datapoint {i}: {e}'}), 400

        for dp in datapoints:
            # Per-datapoint gateway overrides batch gateway
            gateway = dp.get('gateway', batch_gateway)

            # Auto-register/update the external timeseries
            timeseries_db.register_external_timeseries(
                timeseries_id=dp['id'],
                name=dp['name'],
                units=dp['units'],
                category=dp.get('category', 'External'),
                tags=dp.get('tags', []),
                description=dp.get('description', ''),
                gateway=gateway,
                node=dp.get('node'),
                node_id=dp.get('node_id'),
            )
            gateways.note(dp['id'], gateway)

        # Insert batch (remap 'id' to 'timeseries_id' for the DB method)
        db_datapoints = [
            {'timeseries_id': dp['id'], 'value': dp['value'], 'timestamp': ts}
            for dp, ts in zip(datapoints, timestamps)
        ]
        timeseries_db.insert_datapoints_batch(db_datapoints)
        return jsonify({'success': True, 'count': len(datapoints)})

    # Handle single datapoint
    timeseries_id = data.get('id')
    name = data.get('name')
    units = data.get('units')
    value = data.get('value')
    timestamp = data.get('timestamp')
    gateway = data.get('gateway')

    if not timeseries_id:
        return jsonify({'success': False, 'error': 'Missing id'}), 400
    if not name:
        return jsonify({'success': False, 'error': 'Missing name'}), 400
    if units is None:
        return jsonify({'success': False, 'error': 'Missing units'}), 400
    if value is None:
        return jsonify({'success': False, 'error': 'Missing value'}), 400
    bad = _bad_identity(data)
    if bad:
        return jsonify({'success': False, 'error': bad}), 400

    if derived.is_derived_id(timeseries_id):
        return jsonify({'success': False, 'error': f'IDs starting with "{derived.PREFIX}" are reserved for formula series'}), 400
    # Check for conflict with built-in timeseries
    if get_timeseries(timeseries_id):
        return jsonify({'success': False, 'error': f'ID "{timeseries_id}" conflicts with a built-in timeseries'}), 400
    try:
        timestamp = _parse_timestamp(timestamp)
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 400

    # Auto-register/update the external timeseries
    timeseries_db.register_external_timeseries(
        timeseries_id=timeseries_id,
        name=name,
        units=units,
        category=data.get('category', 'External'),
        tags=data.get('tags', []),
        description=data.get('description', ''),
        gateway=gateway,
        node=data.get('node'),
        node_id=data.get('node_id'),
    )
    gateways.note(timeseries_id, gateway)

    timeseries_db.insert_datapoint(timeseries_id, value, timestamp)
    return jsonify({'success': True, 'count': 1})


@timeseries_bp.route('/api/timeseries/minmax/batch', methods=['POST'])
def get_timeseries_minmax_batch():
    """
    Get min/max values for multiple timeseries within a time range.
    Works with both local (built-in) and external (registered) timeseries.

    Request body:
        {
            "timeseries_ids": ["cpu_temperature", "gpu_temperature"],
            "start": 1234567890.0,  // required
            "end": 1234567900.0     // required
        }

    Returns:
        JSON object mapping timeseries_id to {min, max} values
    """
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid JSON body'}), 400
    timeseries_ids = data.get('timeseries_ids', [])
    start_time = data.get('start')
    end_time = data.get('end')

    if start_time is None or end_time is None:
        return jsonify({'error': 'start and end timestamps are required'}), 400

    results = call_blocking(timeseries_db.query_minmax_batch, timeseries_ids, start_time, end_time)
    return jsonify(results)


@timeseries_bp.route('/api/timeseries/collect', methods=['POST'])
def collect_data_now():
    """
    Immediately collect and store current values for all timeseries.
    This is independent of the automatic sampling interval.

    Returns:
        JSON object with success status and timestamp
    """
    timestamp = datetime.now().timestamp()
    datapoints = []

    for ts in get_all_timeseries():
        try:
            value = ts.getCurrentValue()
            if value is not None:
                datapoints.append({
                    'timeseries_id': ts.getId(),
                    'value': value,
                    'timestamp': timestamp
                })
        except Exception as e:
            print(f"Error collecting data for {ts.getId()}: {e}")

    # Insert all datapoints
    if datapoints:
        timeseries_db.insert_datapoints_batch(datapoints)

    return jsonify({
        'success': True,
        'timestamp': timestamp,
        'count': len(datapoints)
    })


def get_timeseries_db():
    """Get the timeseries database instance (for use by background threads)."""
    return timeseries_db
