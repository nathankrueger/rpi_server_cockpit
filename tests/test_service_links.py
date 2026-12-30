"""Service LINK-button URL resolution (static/service-links.js).

Runs the Node unit tests (tests/js/service_links.test.js) and checks every
page loads service-links.js before its page script, since dashboard.js calls
ServiceLinks.resolve() when building/updating LINK buttons (and app.js uses
its Tailscale-host check).
"""
import pathlib
import re
import shutil
import subprocess

import pytest

from tests.page_scripts import page_scripts

ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE = shutil.which('node')


@pytest.mark.skipif(NODE is None, reason='node not installed')
def test_service_links_unit():
    proc = subprocess.run([NODE, '--test', str(ROOT / 'tests' / 'js' / 'service_links.test.js')],
                          capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.search(r'^# fail 0$', proc.stdout, re.M), proc.stdout


@pytest.mark.parametrize('template, page_script', [
    ('index.html', 'dashboard.js'), ('monitor.html', 'monitor.js'), ('charts.html', 'charts.js')])
def test_pages_load_service_links_before_page_script(template, page_script):
    scripts = page_scripts(template)
    assert page_script in scripts, scripts
    assert 'service-links.js' in scripts and scripts.index('service-links.js') < scripts.index(page_script), \
        f'{template} must load service-links.js before {page_script}: {scripts}'


def test_the_dashboard_loads_machines_js_before_it_is_needed():
    scripts = page_scripts('index.html')
    assert scripts.index('service-links.js') < scripts.index('machines.js') < scripts.index('dashboard.js')
