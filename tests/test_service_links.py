"""Service LINK-button URL resolution (static/service-links.js).

Runs the Node unit tests (tests/js/service_links.test.js) and checks every
page that loads dashboard.js loads service-links.js before it, since
dashboard.js calls ServiceLinks.resolve() when building/updating LINK buttons.
"""
import pathlib
import re
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
NODE = shutil.which('node')


@pytest.mark.skipif(NODE is None, reason='node not installed')
def test_service_links_unit():
    proc = subprocess.run([NODE, '--test', str(ROOT / 'tests' / 'js' / 'service_links.test.js')],
                          capture_output=True, text=True, timeout=60, cwd=ROOT)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert re.search(r'^# fail 0$', proc.stdout, re.M), proc.stdout


@pytest.mark.parametrize('template', ['index.html', 'monitor.html', 'charts.html'])
def test_pages_load_service_links_before_dashboard(template):
    html = (ROOT / 'templates' / template).read_text()
    links = html.find("versioned_static('service-links.js')")
    dash = html.find("versioned_static('dashboard.js')")
    assert dash != -1
    assert links != -1 and links < dash, f'{template} must load service-links.js before dashboard.js'
