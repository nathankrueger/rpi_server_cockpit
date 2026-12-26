"""iPerf cockpit: the page, its machines, and running a test (iperf/)."""
from flask import Blueprint, jsonify, request

from iperf.nodes import NodeError
from iperf.runner import RunError
from iperf.service import service

from .boot import render_page

iperf_bp = Blueprint('iperf', __name__)


def _body():
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


@iperf_bp.route('/iperf')
def iperf_page():
    return render_page('iperf.html')


@iperf_bp.route('/api/iperf')
def iperf_state():
    """Everything known right now. Asks no machine anything."""
    return jsonify(service().state())


@iperf_bp.route('/api/iperf/look', methods=['POST'])
def iperf_look():
    """Look at the machines again, in the background (`iperf_nodes` events)."""
    service().nodes.refresh(force=_body().get('force') is True)
    return jsonify(service().nodes_state()), 202


@iperf_bp.route('/api/iperf/nodes/<node_id>/login', methods=['PUT'])
def iperf_login(node_id):
    body = _body()
    try:
        service().nodes.set_login(node_id, body.get('user') if isinstance(body.get('user'), str) else '', body.get('port'))
    except ValueError as e:         # NodeError, or a config file that isn't JSON
        return jsonify({'error': str(e)}), 400 if isinstance(e, NodeError) else 409
    return jsonify(service().nodes_state()), 202


@iperf_bp.route('/api/iperf/run', methods=['POST'])
def iperf_run():
    try:
        return jsonify(service().runner.start(_body())), 202
    except RunError as e:
        return jsonify({'error': str(e)}), e.status


@iperf_bp.route('/api/iperf/cancel', methods=['POST'])
def iperf_cancel():
    return jsonify({'cancelled': service().runner.cancel()})


@iperf_bp.route('/api/iperf/history', methods=['DELETE'])
def iperf_clear_history():
    service().store.clear_history()
    return jsonify({'history': []})
