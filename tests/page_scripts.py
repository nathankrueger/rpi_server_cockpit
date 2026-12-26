"""Helpers for asserting which scripts a page loads, and in what order.

Pages extend templates/base.html, so the <script> tags are spread across the
base and the page template; render through Jinja (like Flask does) and read
the result instead of grepping a single template file.
"""
import pathlib
import re

import jinja2

ROOT = pathlib.Path(__file__).resolve().parent.parent

PAGES = ['index.html', 'monitor.html', 'charts.html', 'iperf.html']


def render_page(template):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    return env.get_template(template).render(
        versioned_static=lambda f: f'/static/{f}?v=0',
        url_for=lambda *a, **k: '/static/' + k.get('filename', ''),
        server_hostname='testhost',
    )


def page_scripts(template):
    """Script filenames (relative to static/) in document order."""
    html = render_page(template)
    return re.findall(r'<script[^>]*\ssrc="/static/([^"?]+\.js)', html)
