"""Automation API routes."""
import os
import shlex
import subprocess
import threading
import time
import uuid
from datetime import datetime

from flask import Blueprint, jsonify, request

from config_loader import get_all_automations, get_automation_config
from app_state import (
    automation_state,
    automation_lock,
    DEBUG_MODE,
    get_socketio,
)
from process_mgmt import kill_proc_tree

# Import eventlet only if not in debug mode
if not DEBUG_MODE:
    import eventlet

automations_bp = Blueprint('automations', __name__)

# Cap on the output kept in automation_state (and replayed to every client that
# connects). A long-running automation that streams forever would otherwise grow
# it without bound; past the cap the oldest output is dropped.
MAX_OUTPUT_CHARS = 1_000_000
_TRUNCATION_NOTICE = '[... earlier output truncated ...]\n'


def _append_output(state, text):
    """Append to state['output'], keeping it within MAX_OUTPUT_CHARS. Caller holds automation_lock."""
    output = state['output'] + text
    if len(output) > MAX_OUTPUT_CHARS:
        keep = MAX_OUTPUT_CHARS - len(_TRUNCATION_NOTICE)
        output = _TRUNCATION_NOTICE + output[-keep:]
    state['output'] = output


def broadcast_automation_state(automation_name, incremental_output=None):
    """Broadcast automation state to all connected clients.
    Note: This should be called WITHOUT holding automation_lock.

    Args:
        automation_name: Name of the automation
        incremental_output: If provided, only send this new output (not full output)
    """
    with automation_lock:
        state = automation_state[automation_name].copy()
        # Don't send the process object to clients
        state.pop('process', None)

        # If incremental output is provided, replace full output with just the increment
        # But don't broadcast incremental updates if the automation was cancelled
        if incremental_output is not None:
            if not state['running']:
                # Automation was cancelled, don't broadcast incremental output
                return
            state['output'] = incremental_output
            state['incremental'] = True
        else:
            state['incremental'] = False

    # Emit outside the lock to avoid blocking
    try:
        socketio = get_socketio()
        if socketio:
            socketio.emit('automation_update', {
                'automation': automation_name,
                'state': state
            }, namespace='/')
    except Exception as e:
        print(f"Error broadcasting state for {automation_name}: {e}")


@automations_bp.route('/api/automations')
def get_automations():
    """Get all automation configurations."""
    return jsonify({'automations': get_all_automations()})


@automations_bp.route('/api/automation/<automation_name>', methods=['POST'])
def run_automation(automation_name):
    """Run an automation script in the background."""
    print(f"Received request to run automation: {automation_name}")

    # Get automation config
    automation_config = get_automation_config(automation_name)

    if not automation_config:
        print(f"Invalid automation name: {automation_name}")
        return jsonify({'success': False, 'error': 'Invalid automation'}), 400

    # Insist on a JSON body. Besides being what the frontend sends, it means a
    # cross-site "simple" POST (text/plain / form) can never start an automation,
    # even from a browser too old to send the Sec-Fetch-Site header checked in
    # routes/__init__.py.
    if not request.is_json:
        return jsonify({'success': False, 'error': 'Expected a JSON body'}), 415
    data = request.get_json(silent=True)
    if data is None:
        data = {}
    if not isinstance(data, dict):
        return jsonify({'success': False, 'error': 'Body must be a JSON object'}), 400
    args = data.get('args') or ''
    if not isinstance(args, str):
        return jsonify({'success': False, 'error': 'args must be a string'}), 400
    args = args.strip()

    script_path = automation_config['script_path']
    job_id = str(uuid.uuid4())

    # Atomically check if running AND set running=True to prevent race conditions
    with automation_lock:
        if automation_state[automation_name]['running']:
            print(f"Automation {automation_name} is already running")
            return jsonify({
                'success': False,
                'error': 'Automation already running'
            }), 400

        # Set running=True immediately while holding the lock
        automation_state[automation_name] = {
            'job_id': job_id,
            'running': True,
            'output': 'Starting...\n',
            'return_code': None,
            'process': None,
            'started_at': time.time(),  # epoch seconds, for elapsed-time display
        }
        # The run's own state dict. run_script() writes only to this, so a
        # cancelled run that is still winding down can never touch the state of
        # a newer run that replaced it in automation_state.
        run_state = automation_state[automation_name]

    print(f"Starting automation {automation_name} with job_id {job_id}" + (f" and args: {args}" if args else ""))

    # Broadcast initial state (outside lock)
    broadcast_automation_state(automation_name)

    def run_script():
        try:
            # Build command with arguments if provided
            if args:
                # Use shlex to safely split arguments
                try:
                    arg_list = shlex.split(args)
                    cmd = ['/bin/bash', script_path] + arg_list
                except ValueError as e:
                    # If argument parsing fails, add error to output
                    with automation_lock:
                        _append_output(run_state, f"ERROR: Invalid arguments: {str(e)}\n")
                        run_state['running'] = False
                        run_state['return_code'] = -1
                        run_state['completed_at'] = datetime.now().strftime('%H:%M:%S %m/%d/%y')
                    broadcast_automation_state(automation_name)
                    return
            else:
                cmd = ['/bin/bash', script_path]

            # Build environment with optional custom env vars from config
            proc_env = os.environ.copy()
            if 'env' in automation_config and isinstance(automation_config['env'], dict):
                proc_env.update(automation_config['env'])

            process = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1,
                universal_newlines=True,
                env=proc_env
            )

            with automation_lock:
                run_state['process'] = process

            # Read output line by line and broadcast updates
            for line in process.stdout:
                with automation_lock:
                    # Check if cancelled - if so, stop processing output
                    if not run_state['running']:
                        break
                    _append_output(run_state, line)
                # Broadcast incremental update outside the lock
                broadcast_automation_state(automation_name, incremental_output=line)

            process.wait()
            process.stdout.close()

            # Only update final state if not already cancelled
            with automation_lock:
                if run_state['running']:
                    # Normal completion - wasn't cancelled
                    run_state['running'] = False
                    run_state['return_code'] = process.returncode
                    run_state['process'] = None
                    run_state['completed_at'] = datetime.now().strftime('%H:%M:%S %m/%d/%y')
                    should_broadcast = True
                else:
                    # Was cancelled - don't overwrite the cancellation state
                    should_broadcast = False

            if should_broadcast:
                broadcast_automation_state(automation_name)

        except Exception as e:
            with automation_lock:
                _append_output(run_state, f"\n\nERROR: {str(e)}\n")
                run_state['running'] = False
                run_state['return_code'] = -1
                run_state['process'] = None
                run_state['completed_at'] = datetime.now().strftime('%H:%M:%S %m/%d/%y')
            broadcast_automation_state(automation_name)

    # Start the script in a background thread/greenthread
    if DEBUG_MODE:
        # Use regular threading in debug mode
        thread = threading.Thread(target=run_script, daemon=True)
        thread.start()
    else:
        # Use eventlet greenthreads in production
        eventlet.spawn(run_script)

    response = jsonify({
        'success': True,
        'job_id': job_id,
        'message': f'{automation_name} started'
    })
    print(f"Returning success response for {automation_name}")
    return response


@automations_bp.route('/api/automation/<automation_name>/status')
def get_automation_status(automation_name):
    """Get the current status and output of an automation."""
    if automation_name not in automation_state:
        return jsonify({
            'success': False,
            'error': 'Invalid automation'
        }), 404

    with automation_lock:
        state = automation_state[automation_name].copy()
        # Don't send the process object
        state.pop('process', None)

        return jsonify({
            'success': True,
            **state
        })


@automations_bp.route('/api/automation/<automation_name>/cancel', methods=['POST'])
def cancel_automation(automation_name):
    """Cancel a running automation."""
    if automation_name not in automation_state:
        return jsonify({
            'success': False,
            'error': 'Invalid automation'
        }), 404

    with automation_lock:
        state = automation_state[automation_name]

        if not state['running']:
            # Return success - automation is already not running, which is the desired state
            # This handles race conditions where the automation finishes before cancel is processed
            return jsonify({
                'success': True,
                'message': 'Automation already completed'
            })

        # Get the process reference
        process: subprocess.Popen = state.get('process')
        if not process:
            return jsonify({
                'success': False,
                'error': 'Process not found'
            })

        # Mark the run cancelled *before* killing it, while still holding the
        # lock. The kill makes run_script() see EOF and finish within moments;
        # had we marked it afterwards (as this used to), run_script could record
        # the SIGTERM exit code first, and a run that happened to finish on its
        # own in that window would have been relabelled CANCELLED. Now whichever
        # side takes the lock first wins, and run_script() never overwrites a
        # run that is no longer 'running'.
        _append_output(state, "\n\n=== CANCELLED BY USER ===\n")
        state['running'] = False
        state['return_code'] = -999  # Special code for cancelled
        state['process'] = None
        state['completed_at'] = datetime.now().strftime('%H:%M:%S %m/%d/%y')

    # Broadcast and kill outside the lock to avoid blocking
    broadcast_automation_state(automation_name)
    try:
        kill_proc_tree(process.pid)
    except Exception as e:
        with automation_lock:
            _append_output(state, f"ERROR: failed to stop process {process.pid}: {e}\n")
        broadcast_automation_state(automation_name)
        return jsonify({
            'success': False,
            'error': str(e)
        })

    return jsonify({
        'success': True,
        'message': 'Automation cancelled'
    })
