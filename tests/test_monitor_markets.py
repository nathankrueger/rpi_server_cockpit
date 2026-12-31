"""
The Monitor page's Markets tile: what it asks for and what it does with the
answer (how the % is worked out is tests/test_backend_routes.py).

Real monitor.html in headless Chromium with the fixtures of
test_monitor_no_jump.py; the quotes are answered here, one symbol failing.
"""
import json

import jinja2
import pytest

from tests.test_monitor_no_jump import CHROMIUM, ROOT, STATIC, STUB, _fixtures
from tests.test_sortable import HELPERS, _assert_all, _run

QUOTES = r"""
<script>
(function () {
  const rest = window.fetch;
  window.__asked = [];
  localStorage.setItem('stockSymbols', JSON.stringify(['INTC', 'GONE', '^GSPC']));
  localStorage.setItem('stockNames', JSON.stringify({INTC: 'INTC', GONE: 'Gone', '^GSPC': 'S&P 500'}));
  localStorage.setItem('stockDateRange', '6m');
  const line = (last) => ({indices: [0, 1, 2], date_labels: ['Jun 30', 'Jul 01', 'Dec 30'],
    cumulative_return: [0, last / 2, last], interval: '1d', base_price: 100, base_date: '2026-06-30'});
  window.fetch = function (url, opts) {
    if (!String(url).includes('/api/stocks/daily-change')) return rest.apply(this, arguments);
    __asked.push(JSON.parse(opts.body));
    const body = {success: true, data: {INTC: line(-59.4858), '^GSPC': line(2.5),
      GONE: {dates: [], cumulative_return: [], error: 'HTTP Error 404: Not Found'}}};
    return Promise.resolve({ok: true, status: 200, json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))});
  };
})();
</script>
"""

TEST = r"""
for (let i = 0; i < 80 && !document.querySelector('#stock-chart .main-svg'); i++) await wait(100);
const legend = () => Array.from(document.querySelectorAll('#stock-legend .legend-item')).map(e => e.textContent.replace(/\s+/g, ' ').trim());
check('asks for the calendar range, not a number of days', __asked.length > 0 && __asked.every(b => b.range === '6m' && !('days' in b)), __asked);
check('the change since the start date', /INTC\s*-59\.49%/.test(legend()[0]) && /S&P 500\s*\+2\.50%/.test(legend()[2]), legend());
check('a symbol without quotes says so', /Gone\s*n\/a/.test(legend()[1]), legend());
check('and the others are still drawn', (document.getElementById('stock-chart').data || []).length === 2);
for (const b of document.querySelectorAll('#stock-range button')) {
  b.click(); await wait(50);
  check('asks for ' + b.dataset.range, __asked[__asked.length - 1].range === b.dataset.range, __asked[__asked.length - 1]);
}
"""


def _render(tmp_path):
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('monitor.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='pi5server')
    html = html.replace('<head>', '<head>' + STUB.replace('__FIX__', json.dumps(_fixtures())) + QUOTES + HELPERS, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {TEST} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 100));</script></body>', 1)
    page = tmp_path / 'monitor.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_markets_tile(tmp_path):
    _assert_all(_run(_render(tmp_path), 1280, 900))
