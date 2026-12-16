"""
gunicorn.conf.py refuses a TLS handshake on the plain-HTTP port at once.

Safari tries https:// first for an http:// address and falls back to http://
only when that fails. gunicorn read the ClientHello as the start of a request
line and waited out `keepalive` (2 s) before closing, so each launch of the
iPhone home-screen app spent 2 s there. A real gunicorn (eventlet worker, the
repo's config) on a free port, serving a one-line WSGI app: the handshake must
fail in well under a second, while plain HTTP, keep-alive and the idle timeout
behave exactly as before.
"""
import os
import pathlib
import socket
import ssl
import subprocess
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
GUNICORN = pathlib.Path(sys.executable).with_name('gunicorn')

APP = '''
def app(environ, start_response):
    body = environ['PATH_INFO'].encode()
    start_response('200 OK', [('Content-Type', 'text/plain'), ('Content-Length', str(len(body)))])
    return [body]
'''


def _free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


@pytest.fixture(scope='module')
def server(tmp_path_factory):
    tmp = tmp_path_factory.mktemp('gunicorn')
    (tmp / 'hello.py').write_text(APP)
    port = _free_port()
    log = tmp / 'log.txt'
    env = dict(os.environ, PYTHONPATH=str(ROOT), COCKPIT_HOST_STATE=str(tmp / 'host_state.json'))
    env.pop('DEBUG_MODE', None)
    with open(log, 'w') as out:
        proc = subprocess.Popen([str(GUNICORN), '-c', str(ROOT / 'gunicorn.conf.py'), '--worker-class', 'eventlet',
                                 '--workers', '1', '--bind', f'127.0.0.1:{port}', 'hello:app'],
                                cwd=tmp, env=env, stdout=out, stderr=subprocess.STDOUT)
    try:
        for _ in range(100):
            try:
                socket.create_connection(('127.0.0.1', port), timeout=0.2).close()
                break
            except OSError:
                time.sleep(0.1)
        else:
            pytest.fail('gunicorn did not start:\n' + log.read_text())
        yield port, log
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _get(sock, path):
    sock.sendall(f'GET {path} HTTP/1.1\r\nHost: x\r\n\r\n'.encode())
    data = b''
    while not data.endswith(path.encode()):
        chunk = sock.recv(4096)
        assert chunk, data
        data += chunk
    return data


@pytest.mark.skipif(not GUNICORN.exists(), reason='gunicorn not installed')
def test_tls_handshake_is_refused_at_once(server):
    port, log = server
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    sock = socket.create_connection(('127.0.0.1', port), timeout=10)
    t = time.perf_counter()
    with pytest.raises((ssl.SSLError, OSError)):
        ctx.wrap_socket(sock, server_hostname='pi5server.example.ts.net')
    assert time.perf_counter() - t < 0.5  # was 2.0 s: gunicorn's keepalive
    sock.close()
    time.sleep(0.3)
    assert 'Refused a TLS handshake' in log.read_text()


@pytest.mark.skipif(not GUNICORN.exists(), reason='gunicorn not installed')
def test_plain_http_and_keepalive_are_unchanged(server):
    port, _ = server
    with socket.create_connection(('127.0.0.1', port), timeout=5) as sock:
        assert _get(sock, '/one').startswith(b'HTTP/1.1 200')
        assert _get(sock, '/two').startswith(b'HTTP/1.1 200')  # same connection


@pytest.mark.skipif(not GUNICORN.exists(), reason='gunicorn not installed')
def test_an_idle_connection_still_closes_after_keepalive(server):
    port, _ = server
    with socket.create_connection(('127.0.0.1', port), timeout=10) as sock:
        t = time.perf_counter()
        assert sock.recv(10) == b''
        assert 1.5 < time.perf_counter() - t < 3.5
