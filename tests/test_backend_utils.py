"""Utility-level fixes: remote machines, kasa.sh, media_library.sh, Claude usage,
subprocess helper."""
import io
import os
import pathlib
import shutil
import stat
import subprocess
import urllib.error

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent


# --- Remote machine utils ---------------------------------------------------

def test_check_machine_online_closes_socket_when_connect_raises(monkeypatch):
    import utils.remote_machine_utils as rmu
    sockets = []

    class FakeSocket:
        def __init__(self, *a):
            self.closed = False
            sockets.append(self)

        def settimeout(self, t):
            pass

        def connect_ex(self, addr):
            raise OSError('Name or service not known')

        def close(self):
            self.closed = True

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.close()
            return False

    monkeypatch.setattr(rmu.socket, 'socket', FakeSocket)
    assert rmu.check_machine_online('no-such-host.invalid', retries=1, retry_delay=0) is False
    assert len(sockets) == 2 and all(s.closed for s in sockets)


@pytest.mark.parametrize('result,expected', [
    ((True, '68.1\n'), 68.1),
    ((True, 'Discovering device with name matching: pc\nFound device at IP: 10.0.0.9\n25.6\n'), 25.6),
    ((True, ''), None),
    ((True, 'garbage\n'), None),
    ((False, 'Error: could not read wattage\n'), None),
])
def test_read_plug_wattage(monkeypatch, result, expected):
    import utils.remote_machine_utils as rmu
    monkeypatch.setattr(rmu, 'control_kasa_plug', lambda *a, **k: result)
    assert rmu.read_plug_wattage(plug_ip='x') == expected


def test_remote_control_rejects_missing_body(client):
    resp = client.post('/api/remote_machine/control/whatever', data='x', content_type='text/plain')
    assert resp.status_code == 400


# --- Shell script harness ---------------------------------------------------

def _make_exe(path, body):
    path.write_text('#!/bin/bash\n' + body + '\n')
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


@pytest.fixture
def kasa_env(tmp_path):
    """kasa.sh copied into an isolated tree (no .env) with a fake `kasa` on PATH.

    The fake logs one argv element per line to $KASA_LOG, prints $KASA_OUT and
    exits with $KASA_RC.
    """
    scripts = tmp_path / 'repo' / 'automation_scripts'
    scripts.mkdir(parents=True)
    shutil.copy(ROOT / 'automation_scripts' / 'kasa.sh', scripts / 'kasa.sh')
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    _make_exe(bindir / 'kasa', 'printf "%s\\n" "$@" >> "$KASA_LOG"; printf "%b" "$KASA_OUT"; exit "${KASA_RC:-0}"')
    log = tmp_path / 'kasa.log'

    def run(*args, out='', rc=0):
        log.write_text('')
        env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', KASA_LOG=str(log),
                   KASA_OUT=out, KASA_RC=str(rc))
        env.pop('KASA_USERNAME', None)
        env.pop('KASA_PASSWORD', None)
        proc = subprocess.run(['/bin/bash', str(scripts / 'kasa.sh'), *args],
                              capture_output=True, text=True, env=env, timeout=10)
        return proc, log.read_text().splitlines()

    return run


def test_kasa_wattage_success(kasa_env):
    proc, argv = kasa_env('-i', '10.0.0.5', '--wattage',
                          out='Current consumption (current_consumption): 68.1 W\\n')
    assert proc.returncode == 0
    assert proc.stdout == '68.1\n'
    assert argv == ['--host', '10.0.0.5', 'feature', 'current_consumption']


@pytest.mark.parametrize('out,rc', [('', 1), ('Something unexpected\\n', 0)])
def test_kasa_wattage_failure_is_not_zero_watts(kasa_env, out, rc):
    """A failed read used to print '0' and exit 0 - which the shutdown sequence
    reads as 'PC is off, cut the power'."""
    proc, _ = kasa_env('-i', '10.0.0.5', '--wattage', out=out, rc=rc)
    assert proc.returncode != 0
    assert proc.stdout.strip() == ''


@pytest.mark.parametrize('flag', ['--on', '--off'])
def test_kasa_switch_exit_status_reflects_kasa(kasa_env, flag):
    ok, _ = kasa_env('-i', '10.0.0.5', flag)
    assert ok.returncode == 0 and 'Plug turned' in ok.stdout
    failed, _ = kasa_env('-i', '10.0.0.5', flag, rc=2)
    assert failed.returncode != 0 and 'Plug turned' not in failed.stdout


def test_kasa_args_are_not_word_split(kasa_env):
    proc, argv = kasa_env('-i', '10.0.0.5 --evil', '-u', 'me@example.com', '-p', 'pass word', '--on')
    assert argv == ['--host', '10.0.0.5 --evil', '--username', 'me@example.com',
                    '--password', 'pass word', 'on']


@pytest.fixture
def media_env(tmp_path):
    """media_library.sh against a temp minidlna.conf, with sudo/systemctl/service faked."""
    bindir = tmp_path / 'bin'
    bindir.mkdir()
    _make_exe(bindir / 'sudo', 'exec "$@"')
    _make_exe(bindir / 'systemctl', 'exit 3')  # "inactive": skip restarts
    _make_exe(bindir / 'service', 'exit 0')
    conf = tmp_path / 'minidlna.conf'

    def run(*args):
        env = dict(os.environ, PATH=f'{bindir}:{os.environ["PATH"]}', MINIDLNA_CONF=str(conf),
                   COCKPIT_MINIDLNA=str(ROOT / 'scripts' / 'root' / 'cockpit-minidlna'))
        return subprocess.run(['/bin/bash', str(ROOT / 'automation_scripts' / 'media_library.sh'), *args],
                              capture_output=True, text=True, env=env, timeout=10)

    return run, conf


def test_media_library_disable_removes_only_the_exact_line(media_env):
    run, conf = media_env
    conf.write_text('port=8200\nmedia_dir=V,/media/a.b/\nmedia_dir=V,/media/axb/\n'
                    'media_dir=V,/media/a.b/sub/\n')
    assert run('-d', 'media_dir=V,/media/a.b/').returncode == 0
    assert conf.read_text() == 'port=8200\nmedia_dir=V,/media/axb/\nmedia_dir=V,/media/a.b/sub/\n'


def test_media_library_enable_checks_whole_lines(media_env):
    run, conf = media_env
    conf.write_text('media_dir=V,/media/a/b/\n')
    proc = run('-e', 'media_dir=V,/media/a/')
    assert proc.returncode == 0 and 'Added' in proc.stdout
    assert conf.read_text().splitlines() == ['media_dir=V,/media/a/b/', 'media_dir=V,/media/a/']


@pytest.mark.parametrize('line', ['user=root', 'media_dir=V,/x/\nuser=root', 'db_dir=/tmp', '.', 'media_dir='])
def test_media_library_refuses_non_media_dir_lines(media_env, line):
    run, conf = media_env
    original = 'port=8200\nmedia_dir=V,/media/x/\n'
    conf.write_text(original)
    for action in ('-e', '-d'):
        proc = run(action, line)
        assert proc.returncode != 0
    assert conf.read_text() == original


@pytest.mark.parametrize('args', [
    ['add', 'media_dir=V,/x/', '/etc/shadow'],          # extra file argument
    ['remove', 'user=root'],                            # other directive
    ['add', 'media_dir=relative/path'],                 # not absolute
    ['add', 'media_dir=V,/x/\nuser=root'],              # embedded newline
    ['sed', '-i', 's/a/b/', '/etc/passwd'],              # unknown verb
    ['list', 'extra'],
])
def test_root_helper_refuses_anything_but_its_verbs(tmp_path, args):
    conf = tmp_path / 'minidlna.conf'
    original = 'port=8200\nmedia_dir=V,/media/x/\n'
    conf.write_text(original)
    env = dict(os.environ, MINIDLNA_CONF=str(conf))
    proc = subprocess.run(['/bin/bash', str(ROOT / 'scripts' / 'root' / 'cockpit-minidlna'), *args],
                          capture_output=True, text=True, env=env, timeout=10)
    assert proc.returncode != 0
    assert conf.read_text() == original


def test_root_helper_add_remove_list(tmp_path):
    conf = tmp_path / 'minidlna.conf'
    conf.write_text('port=8200\nmedia_dir=V,/media/x/')  # no trailing newline
    helper = ['/bin/bash', str(ROOT / 'scripts' / 'root' / 'cockpit-minidlna')]
    env = dict(os.environ, MINIDLNA_CONF=str(conf))
    run = lambda *a: subprocess.run([*helper, *a], capture_output=True, text=True, env=env, timeout=10)
    assert run('add', 'media_dir=A,/music/').returncode == 0
    assert run('add', 'media_dir=A,/music/').returncode == 0  # idempotent
    assert conf.read_text() == 'port=8200\nmedia_dir=V,/media/x/\nmedia_dir=A,/music/\n'
    assert run('has', 'media_dir=A,/music/').returncode == 0
    assert run('has', 'media_dir=A,/mus/').returncode != 0
    assert run('list').stdout.splitlines() == ['media_dir=V,/media/x/', 'media_dir=A,/music/']
    assert run('remove', 'media_dir=V,/media/x/').returncode == 0
    assert conf.read_text() == 'port=8200\nmedia_dir=A,/music/\n'


def test_media_library_explains_missing_helper(tmp_path):
    env = dict(os.environ, COCKPIT_MINIDLNA=str(tmp_path / 'missing'))
    proc = subprocess.run(['/bin/bash', str(ROOT / 'automation_scripts' / 'media_library.sh'), '-q'],
                          capture_output=True, text=True, env=env, timeout=10)
    assert proc.returncode == 1 and 'not installed' in proc.stdout


# --- Claude usage -----------------------------------------------------------

@pytest.mark.parametrize('header,expected', [('220', 220), ('inf', 120), ('nan', 120), (None, 120), ('0', 1)])
def test_parse_retry_after(header, expected):
    from utils.claude_usage_utils import _parse_retry_after
    assert _parse_retry_after(header) == expected


@pytest.mark.parametrize('payload', [b'[1, 2]', b'{"limits": [{"percent": "lots"}]}', b'{"limits": 5}'])
def test_claude_fetch_unexpected_shape_reads_as_unreachable(monkeypatch, payload):
    from utils import claude_usage_utils as cu

    class Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    monkeypatch.setattr(cu.urllib.request, 'urlopen', lambda req, timeout: Resp(payload))
    assert cu._fetch('token', 1) == {'available': False, 'error': 'unreachable'}


def test_claude_fetch_429_with_infinite_retry_after(monkeypatch):
    from utils import claude_usage_utils as cu

    def raise_429(req, timeout):
        raise urllib.error.HTTPError(cu.USAGE_URL, 429, 'Too Many', {'Retry-After': 'inf'}, None)

    monkeypatch.setattr(cu.urllib.request, 'urlopen', raise_429)
    assert cu._fetch('token', 1) == {'available': False, 'error': 'rate_limited', 'retry_after': 120}


# --- subprocess helper --------------------------------------------------------

def test_call_blocking_runs_inline_without_eventlet():
    from utils import subprocess_helper
    assert subprocess_helper._eventlet_active() is False
    assert subprocess_helper.call_blocking(lambda a, b=0: a + b, 2, b=3) == 5
    assert subprocess_helper.run(['true']).returncode == 0


def test_call_blocking_checks_patch_state_per_call(monkeypatch):
    """Importing the helper before eventlet.monkey_patch() must not lock in the
    un-offloaded path."""
    from utils import subprocess_helper
    offloaded = []
    monkeypatch.setattr(subprocess_helper._patcher, 'is_monkey_patched', lambda mod: True)
    monkeypatch.setattr(subprocess_helper, '_tpool',
                        lambda fn, *a, **k: offloaded.append(fn) or fn(*a, **k))
    assert subprocess_helper.call_blocking(max, 1, 2) == 2
    assert offloaded == [max]


def test_entry_point_monkey_patches_before_other_imports():
    """eventlet.monkey_patch() has to precede every project import in
    rpi_dashboard.py, or locks/tpool decisions made at import time stay unpatched."""
    import ast
    tree = ast.parse((ROOT / 'rpi_dashboard.py').read_text())
    patch_line = None
    first_project_import = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, 'attr', '') == 'monkey_patch':
            patch_line = node.lineno
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split('.')[0] in {
                'app_state', 'utils', 'routes', 'socketio_handlers', 'background', 'timeseries', 'flask',
                'flask_socketio'}:
            first_project_import = min(first_project_import or node.lineno, node.lineno)
    assert patch_line is not None and patch_line < first_project_import
