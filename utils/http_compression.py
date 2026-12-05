"""gzip for everything text the dashboard serves.

Nothing in front of gunicorn compresses, so before this every script,
stylesheet, page and JSON response crossed the network at full size: a cold
dashboard was 520 KB, a cold Monitor/Charts 4 MB, a 7-day chart query 760 KB.
gzip cuts text 4-5x, which is most of a page load on a slow link (LTE over
tailnet), and browsers send ``Accept-Encoding: gzip`` on plain HTTP (they only
offer brotli/zstd over HTTPS, so gzip is the one that matters here).

- Static files (``/static/...``) are compressed once at level 9 and kept in
  memory, keyed by the file's mtime and size, so an edited file is recompressed
  on its next request. Nothing is written to disk.
- Dynamic responses (pages, JSON) are compressed per response at level 6.
  Bodies over ``_OFFLOAD_BYTES`` are compressed in a real OS thread
  (``call_blocking``): 760 KB of chart JSON takes ~20 ms of CPU, too long to
  hold the eventlet hub. zlib releases the GIL while it works.
- Versioned asset URLs (``?v=<mtime>``, from ``versioned_static()``) are also
  marked ``immutable``. Safari otherwise revalidates every asset on reload, one
  round trip per file, though the URL already changes whenever the file does.

A compressed response keeps the file's ETag, weakened: browsers store the
decoded body, so a 304 for either encoding is correct for them, and the weak
form says the bytes differ by encoding.
"""
import gzip
import os
import threading

from flask import current_app, request
from werkzeug.security import safe_join

from utils.subprocess_helper import call_blocking

_STATIC_EXTS = {'.js', '.css', '.svg', '.json', '.webmanifest', '.html', '.txt', '.map'}
_DYNAMIC_MIMETYPES = {
    'text/html', 'text/plain', 'text/css', 'text/csv', 'text/javascript',
    'application/json', 'application/javascript', 'image/svg+xml',
}
_MIN_BYTES = 1024          # smaller bodies gain too little to pay for the header
_OFFLOAD_BYTES = 64 * 1024  # compress bigger bodies off the event loop
_DYNAMIC_LEVEL = 6         # 760 KB chart JSON: level 6 = 142 KB in ~20 ms, level 9 = 139 KB in ~70 ms
_STATIC_LEVEL = 9          # once per file version, so spend the CPU

_static_cache = {}         # absolute path -> (mtime_ns, size, gzip bytes)
_static_lock = threading.Lock()


def accepts_gzip():
    return request.accept_encodings['gzip'] > 0


def _gzip(data, level):
    return gzip.compress(data, compresslevel=level, mtime=0)


def _compress_file(path):
    with open(path, 'rb') as f:
        return _gzip(f.read(), _STATIC_LEVEL)


def static_gzip(path):
    """The gzip bytes of a static file, compressed once per file version."""
    st = os.stat(path)
    hit = _static_cache.get(path)
    if hit and hit[0] == st.st_mtime_ns and hit[1] == st.st_size:
        return hit[2]
    data = call_blocking(_compress_file, path)
    with _static_lock:
        _static_cache[path] = (st.st_mtime_ns, st.st_size, data)
    return data


def _set_gzip_body(resp, data):
    resp.set_data(data)
    resp.headers['Content-Encoding'] = 'gzip'
    resp.headers.pop('Accept-Ranges', None)  # ranges would address the encoded bytes
    etag, weak = resp.get_etag()
    if etag and not weak:
        resp.set_etag(etag, weak=True)


def static_view(filename):
    """Flask's static route, plus gzip and `immutable` for versioned URLs."""
    app = current_app
    resp = app.send_static_file(filename)  # 404s, conditional requests, ranges, ETag, max-age
    if request.args.get('v') and resp.cache_control.max_age:
        resp.cache_control.immutable = True
    if os.path.splitext(filename)[1].lower() not in _STATIC_EXTS:
        return resp
    resp.vary.add('Accept-Encoding')
    if resp.status_code != 200 or request.range is not None or not accepts_gzip():
        return resp
    path = safe_join(app.static_folder, filename)
    if not path:
        return resp
    data = static_gzip(path)
    resp.close()  # the file send_static_file opened
    resp.direct_passthrough = False
    _set_gzip_body(resp, data)
    return resp


def compress_response(resp):
    """after_request: gzip a text response the client accepts gzip for."""
    if (resp.direct_passthrough or resp.is_streamed or not 200 <= resp.status_code < 300
            or resp.status_code == 204 or 'Content-Encoding' in resp.headers
            or resp.mimetype not in _DYNAMIC_MIMETYPES or request.method == 'HEAD'):
        return resp
    resp.vary.add('Accept-Encoding')
    if not accepts_gzip():
        return resp
    data = resp.get_data()
    if len(data) < _MIN_BYTES:
        return resp
    gz = call_blocking(_gzip, data, _DYNAMIC_LEVEL) if len(data) > _OFFLOAD_BYTES else _gzip(data, _DYNAMIC_LEVEL)
    _set_gzip_body(resp, gz)
    return resp


def warm_static_cache(static_folder):
    """Compress every static text file ahead of the first request for it."""
    for root, _dirs, files in os.walk(static_folder):
        for name in files:
            if os.path.splitext(name)[1].lower() in _STATIC_EXTS:
                try:
                    static_gzip(os.path.join(root, name))
                except OSError:
                    pass


def init_app(app):
    """Serve /static with gzip and compress dynamic text responses."""
    if 'static' in app.view_functions:
        app.view_functions['static'] = static_view
    app.after_request(compress_response)
