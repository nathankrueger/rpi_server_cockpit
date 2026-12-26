"""Two small JSON files, both gitignored, both replaced atomically.

  config/iperf.json   what you set: {"logins": {node id: {"ssh_user", "ssh_port"}}}
  iperf_state.json    what happened: {"history": [finished tests, newest first]}
"""
import json
import os
import threading

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MAX_HISTORY = 50


class Store:
    def __init__(self, config_path=None, state_path=None):
        self.config_path = config_path or os.environ.get('COCKPIT_IPERF_CONFIG') or os.path.join(ROOT, 'config', 'iperf.json')
        self.state_path = state_path or os.environ.get('COCKPIT_IPERF_STATE') or os.path.join(ROOT, 'iperf_state.json')
        self._lock = threading.Lock()

    @staticmethod
    def _read(path):
        """The file's object; {} if there's none; None if it isn't valid."""
        try:
            with open(path) as f:
                data = json.load(f)
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:
            print(f'iperf: {path} is unreadable: {e}')
            return None
        return data if isinstance(data, dict) else None

    @staticmethod
    def _write(path, data):
        tmp = path + '.tmp'
        with open(tmp, 'w') as f:
            json.dump(data, f, indent=2)
            f.write('\n')
        os.replace(tmp, path)

    def logins(self):
        logins = (self._read(self.config_path) or {}).get('logins')
        return {k: v for k, v in logins.items() if isinstance(v, dict)} if isinstance(logins, dict) else {}

    def set_login(self, node_id, login):
        """Save a login (None = forget it). A file that isn't valid JSON is never
        written over."""
        with self._lock:
            data = self._read(self.config_path)
            if data is None:
                raise ValueError(f'{os.path.relpath(self.config_path, ROOT)} isn’t valid JSON. Fix it first.')
            logins = data.get('logins') if isinstance(data.get('logins'), dict) else {}
            if login is None:
                logins.pop(node_id, None)
            else:
                logins[node_id] = login
            data['logins'] = logins
            self._write(self.config_path, data)

    def history(self):
        items = (self._read(self.state_path) or {}).get('history')
        return [r for r in items if isinstance(r, dict)] if isinstance(items, list) else []

    def add_history(self, run):
        with self._lock:
            self._write(self.state_path, {'history': [run, *self.history()][:MAX_HISTORY]})

    def clear_history(self):
        with self._lock:
            self._write(self.state_path, {'history': []})
