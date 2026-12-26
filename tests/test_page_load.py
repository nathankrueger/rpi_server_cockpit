"""Page-load plumbing: gzip (utils/http_compression.py) and boot data (routes/boot.py).

Measured by scripts/bench_page_load.py; these pin the mechanisms it measures:
  * every text response is gzipped for clients that accept it, byte-identical
    once decoded, with conditional requests and ranges still working;
  * versioned asset URLs are immutable;
  * a page embeds its first GETs' answers, exactly what the API returns,
    HTML-safe, never cached, and a failing endpoint only drops out.
"""
import gzip
import json
import os
import pathlib
import re

import pytest
from flask import Flask, jsonify

from utils import http_compression

ROOT = pathlib.Path(__file__).resolve().parent.parent
GZ = {'Accept-Encoding': 'gzip, deflate'}


@pytest.fixture(scope='module')
def page_app():
    """The real blueprints + the two context processors rpi_dashboard.py adds."""
    from routes import register_blueprints
    app = Flask('page_load_test', template_folder=str(ROOT / 'templates'), static_folder=str(ROOT / 'static'))
    app.config['TESTING'] = True
    register_blueprints(app)
    app.context_processor(lambda: {'versioned_static': lambda f: f'/static/{f}?v=1',
                                   'server_hostname': 'testhost', 'server_started': 1.0})
    return app


@pytest.fixture
def pclient(page_app):
    return page_app.test_client()


@pytest.fixture
def store(tmp_path):
    from utils import ui_state
    ui_state._reset_for_tests(str(tmp_path / 'ui_state.json'))
    yield ui_state
    ui_state._reset_for_tests(ui_state.STATE_FILE)


def boot_of(page_html):
    m = re.search(r'<script type="application/json" id="cockpit-boot">(.*?)</script>', page_html, re.S)
    assert m, 'page has no boot data'
    return json.loads(m.group(1))


# ------------------------------------------------------------------ static gzip

def test_static_text_is_gzipped_and_decodes_to_the_file(pclient):
    r = pclient.get('/static/app.js', headers=GZ)
    assert r.status_code == 200
    assert r.headers['Content-Encoding'] == 'gzip'
    assert 'Accept-Encoding' in r.headers['Vary']
    assert gzip.decompress(r.data) == (ROOT / 'static' / 'app.js').read_bytes()
    assert int(r.headers['Content-Length']) == len(r.data) < (ROOT / 'static' / 'app.js').stat().st_size / 2
    assert r.headers['ETag'].startswith('W/')
    assert 'Accept-Ranges' not in r.headers


def test_static_without_gzip_is_untouched(pclient):
    r = pclient.get('/static/app.js')
    assert 'Content-Encoding' not in r.headers
    assert r.data == (ROOT / 'static' / 'app.js').read_bytes()
    assert not r.headers['ETag'].startswith('W/')
    assert 'Accept-Encoding' in r.headers['Vary']  # a shared cache must not hand it to a gzip client


def test_static_conditional_request_gets_304(pclient):
    etag = pclient.get('/static/app.css', headers=GZ).headers['ETag']
    r = pclient.get('/static/app.css', headers={**GZ, 'If-None-Match': etag})
    assert r.status_code == 304 and not r.data


def test_range_request_is_served_from_the_identity_bytes(pclient):
    r = pclient.get('/static/app.js', headers={**GZ, 'Range': 'bytes=0-99'})
    assert r.status_code == 206 and 'Content-Encoding' not in r.headers
    assert r.data == (ROOT / 'static' / 'app.js').read_bytes()[:100]


def test_binary_assets_are_not_recompressed(pclient):
    r = pclient.get('/static/vendor/fonts/InterVariable-latin.woff2', headers=GZ)
    assert r.status_code == 200 and 'Content-Encoding' not in r.headers


def test_versioned_urls_are_immutable(page_app):
    page_app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 3600  # as rpi_dashboard.py sets it (30 days)
    try:
        c = page_app.test_client()
        assert 'immutable' in c.get('/static/app.js?v=123', headers=GZ).headers['Cache-Control']
        assert 'immutable' in c.get('/static/app.js?v=123').headers['Cache-Control']
        assert 'immutable' not in c.get('/static/app.js', headers=GZ).headers['Cache-Control']
    finally:
        page_app.config['SEND_FILE_MAX_AGE_DEFAULT'] = None


def test_uncacheable_files_are_never_immutable(pclient):
    assert 'immutable' not in pclient.get('/static/app.js?v=123', headers=GZ).headers['Cache-Control']


def test_missing_and_escaping_paths_404(pclient):
    assert pclient.get('/static/nope.js', headers=GZ).status_code == 404
    assert pclient.get('/static/../rpi_dashboard.py', headers=GZ).status_code == 404


def test_an_edited_static_file_is_recompressed(tmp_path):
    static = tmp_path / 'static'
    static.mkdir()
    f = static / 'a.js'
    f.write_text('let a = 1;\n' * 500)
    app = Flask('gz_edit', static_folder=str(static))
    http_compression.init_app(app)
    c = app.test_client()
    assert gzip.decompress(c.get('/static/a.js', headers=GZ).data) == f.read_bytes()
    f.write_text('let b = 2;\n' * 700)
    os.utime(f, ns=(f.stat().st_mtime_ns + 10**9,) * 2)
    assert gzip.decompress(c.get('/static/a.js', headers=GZ).data) == f.read_bytes()


def test_warm_static_cache_compresses_text_files_only(tmp_path):
    (tmp_path / 'x.js').write_text('x' * 2000)
    (tmp_path / 'y.png').write_bytes(b'\x89PNG' + b'\0' * 2000)
    http_compression.warm_static_cache(str(tmp_path))
    assert str(tmp_path / 'x.js') in http_compression._static_cache
    assert str(tmp_path / 'y.png') not in http_compression._static_cache


# ----------------------------------------------------------------- dynamic gzip

@pytest.fixture
def dyn():
    app = Flask('gz_dyn')
    http_compression.init_app(app)

    @app.route('/big')
    def big():
        return jsonify({'values': list(range(5000))})

    @app.route('/huge')
    def huge():  # past _OFFLOAD_BYTES: compressed off the event loop
        return jsonify({'values': list(range(40000))})

    @app.route('/small')
    def small():
        return jsonify({'ok': True})

    @app.route('/missing')
    def missing():
        return jsonify({'error': 'x' * 5000}), 404

    @app.route('/bytes')
    def raw_bytes():
        return app.response_class(b'\0' * 5000, mimetype='application/octet-stream')

    return app.test_client()


@pytest.mark.parametrize('path', ['/big', '/huge'])
def test_json_is_gzipped(dyn, path):
    r = dyn.get(path, headers=GZ)
    assert r.headers['Content-Encoding'] == 'gzip' and 'Accept-Encoding' in r.headers['Vary']
    assert json.loads(gzip.decompress(r.data))['values'][-1] > 0


def test_json_without_gzip_is_plain(dyn):
    r = dyn.get('/big')
    assert 'Content-Encoding' not in r.headers and r.get_json()['values'][-1] == 4999


@pytest.mark.parametrize('path', ['/small', '/missing', '/bytes'])
def test_not_worth_or_not_safe_to_compress(dyn, path):
    assert 'Content-Encoding' not in dyn.get(path, headers=GZ).headers


def test_head_is_not_compressed(dyn):
    assert 'Content-Encoding' not in dyn.head('/big', headers=GZ).headers


# ---------------------------------------------------------------------- boot data

@pytest.mark.parametrize('path,template', [('/', 'index.html'), ('/monitor', 'monitor.html'), ('/iperf', 'iperf.html')])
def test_page_embeds_exactly_what_the_api_returns(pclient, store, path, template):
    from routes.boot import COMMON, PAGES
    r = pclient.get(path)
    assert r.status_code == 200
    boot = boot_of(r.get_data(as_text=True))
    # the timeseries blueprint isn't on this app: its URLs 404, so they're simply left out
    expected = [u for u in COMMON + PAGES[template] if not u.startswith('/api/timeseries/')]
    assert sorted(boot) == sorted(expected)
    for url, body in boot.items():
        assert body == pclient.get(url).get_json(), url


def test_charts_page_embeds_the_series_list_and_renames(timeseries_env, store):
    client, db = timeseries_env
    app = client.application
    from routes.ui_state_api import ui_state_bp
    app.register_blueprint(ui_state_bp)
    app.template_folder = str(ROOT / 'templates')
    app.context_processor(lambda: {'versioned_static': lambda f: f'/static/{f}?v=1', 'server_hostname': 'h'})
    db.register_external_timeseries('shop_temp', 'Shop temperature', '°F', 'Sensors', [], '')
    r = client.get('/charts')
    assert r.status_code == 200
    boot = boot_of(r.get_data(as_text=True))
    assert sorted(boot) == ['/api/timeseries/analyses', '/api/timeseries/list', '/api/timeseries/renames', '/api/ui_state']
    assert any(s['id'] == 'shop_temp' for s in boot['/api/timeseries/list'])
    assert boot['/api/timeseries/renames'] == client.get('/api/timeseries/renames').get_json()


def test_page_is_never_reused_from_the_http_cache(pclient, store):
    assert pclient.get('/').headers['Cache-Control'] == 'no-cache'


def test_page_is_gzipped(pclient, store):
    r = pclient.get('/', headers=GZ)
    assert r.headers['Content-Encoding'] == 'gzip'
    boot_of(gzip.decompress(r.data).decode())


def test_boot_data_cannot_break_out_of_its_script_tag(pclient, store):
    nasty = '</script><script>window.pwned=1</script><!--'
    store.apply_changes({'weatherLocation': nasty})
    page = pclient.get('/').get_data(as_text=True)
    assert '<script>window.pwned' not in page
    assert boot_of(page)['/api/ui_state']['values']['weatherLocation'] == nasty


def test_a_failing_endpoint_is_left_out_not_fatal(pclient, store, monkeypatch):
    from routes import services_api

    def boom():
        raise RuntimeError('config unreadable')
    monkeypatch.setattr(services_api, 'get_all_services', boom)
    r = pclient.get('/')
    assert r.status_code == 200
    boot = boot_of(r.get_data(as_text=True))
    assert '/api/services' not in boot and '/api/status' in boot


def test_templates_load_plotly_on_demand_only():
    """No page blocks its scripts on plotly; charts preloads it, base names it."""
    for name in ('index.html', 'monitor.html', 'charts.html', 'iperf.html'):
        src = (ROOT / 'templates' / name).read_text()
        assert not re.search(r'<script[^>]*plotly', src), name
    assert 'rel="preload" as="script" fetchpriority="low"' in (ROOT / 'templates' / 'charts.html').read_text()
    assert "vendor/plotly-basic.min.js" in (ROOT / 'templates' / 'base.html').read_text()
    assert (ROOT / 'static' / 'vendor' / 'plotly-basic.min.js').exists()
