"""
The help page about temperature predictions (/help/predictions): what it says
is what the code does.

Its charts are the real filter, search and chances on made-up readings
(timeseries/predict_help.py), so their captions are checked against those; its
numbers are the code's own constants; and the accuracy figures, which are
written by hand, must be the ones recorded in timeseries/weather.py. Then the
real page in headless Chromium at desktop and phone widths: every chart drawn,
the sliders, the crosshair, and no diagram text outside its box.
"""
import json
import re
import shutil

import pytest

from tests.page_scripts import ROOT
from tests.test_safe_area import _run_realtime
from tests.test_sortable import _assert_all

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')
needs_chromium = pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')


@pytest.fixture
def ex(timeseries_pkg):
    from timeseries import predict_help
    return predict_help.examples()


@pytest.fixture
def html(timeseries_env):
    client, _ = timeseries_env
    app = client.application
    app.template_folder = str(ROOT / 'templates')
    app.context_processor(lambda: {'versioned_static': lambda f: f'/static/{f}', 'server_hostname': 'testhost'})

    def get():
        r = client.get('/help/predictions')
        assert r.status_code == 200
        return r.get_data(as_text=True)
    return get


# ------------------------------------------------------------- what it claims

def test_the_filter_keeps_the_weather_and_drops_the_door(ex):
    f = ex['filter']
    assert f['left_out'] == list(range(*f['door']))             # those hours, all of them, and only those
    assert f['snap_swing'] > f['door_miss'] > f['limit']        # the bigger change is the one kept
    assert f['snap_miss'] < f['limit'] and f['worst_kept'] < f['limit']
    assert f['limit'] == pytest.approx(4 * f['sigma'], abs=0.03)
    # "built with 14 hours and 14 days, 0.30 and 0.32"
    assert f['taus'][0] == pytest.approx(14, abs=1.5) and f['taus'][1] == 336
    assert f['weights'] == [pytest.approx(0.30, abs=0.04), pytest.approx(0.32, abs=0.06)]


def test_a_lasting_change_is_where_learning_starts_over(ex):
    c = ex['change']
    assert 0 < c['cut'] - c['turned'] <= 24
    before = [m - r for r, m in zip(c['read'][:c['turned']], c['model'][:c['turned']])]
    assert sum(before) / len(before) > c['limit']               # "several degrees below what it would be now"
    after = [abs(m - r) for r, m in zip(c['read'][c['cut']:], c['model'][c['cut']:])]
    assert sum(after) / len(after) < 1


def test_the_chance_counts_the_runs(ex):
    s = ex['sure']
    assert len(s['runs']) == 51
    assert s['low'] > s['alert'] and 0 < s['runs_below'] < 51   # the line stays above, some runs don't
    assert s['chance'] == pytest.approx(100 * s['runs_below'] / 51, abs=8)
    assert all(lo <= hi for _, lo, hi in s['band'])
    assert s['band'][-1][2] - s['band'][-1][1] > 3 * (s['band'][2][2] - s['band'][2][1])    # it widens


def test_its_numbers_are_the_codes(html, monkeypatch):
    from timeseries import thermal, weather
    page = html()
    assert 'up to 30 days' in page and '4σ, at least 0.2°' in page
    monkeypatch.setattr(weather, 'AUTO_DAYS', 45)
    monkeypatch.setattr(thermal, 'OUTLIER_SIGMAS', 5.0)
    page = html()
    assert 'up to 45 days' in page and '5σ, at least 0.2°' in page and 'Over 5× the' in page


def test_its_accuracy_is_the_one_recorded(html, timeseries_pkg):
    from timeseries import weather
    page = html()
    rows = {re.sub('<.*?>', '', name): cells for name, cells in
            ((m[0], re.findall(r'<td>([\d.]+)</td>', m[1])) for m in re.findall(r'<tr[^>]*><th>(.*?)</th>((?:<td>[\d.]+</td>){4})</tr>', page))}
    assert len(rows) == 6
    recorded = re.sub(r'\s+', ' ', weather.__doc__) + re.sub(r'\s+', ' ', (ROOT / 'CLAUDE.md').read_text())
    for name, cells in rows.items():
        assert ' / '.join(cells) in recorded, name
    bars = re.findall(r'<i></i><b>([\d.]+)</b>', page)
    assert bars[::2] == rows['The closet, as above'] and ' / '.join(bars[1::2]) in recorded


def test_the_page_hangs_together(html):
    page = html()
    main = page[page.index('<div class="help">'):page.index('id="help-data"')]
    ids = set(re.findall(r'\sid="([^"]+)"', main))
    links = re.findall(r'href="#([^"]+)"', re.sub(r'<use[^>]*>', '', main))
    assert set(links) <= ids
    toc = main[main.index('<nav'):main.index('</nav>')]
    assert re.findall(r'href="#([^"]+)"', toc) == re.findall(r'<section id="([^"]+)"', main)
    assert main.count('class="d-wide"') == main.count('class="d-narrow"') == 4     # every diagram, both ways
    assert 'src="http' not in page and "url('http" not in page
    assert '/static/help.js' in page and page.index('/static/app.js') < page.index('/static/help.js')


def test_the_analysis_says_where_it_is_explained(timeseries_env):
    client, _ = timeseries_env
    kinds = {k['type']: k for k in client.get('/api/timeseries/analyses').get_json()['analyses']}
    assert kinds['weather']['help_url'] == '/help/predictions' and kinds['battery']['help_url'] == ''


# ------------------------------------------------------------------- the page

HARNESS = r"""
<script>
window.__errors = [];
addEventListener('error', e => __errors.push(e.message));
addEventListener('load', async () => {
  const results = [];
  const check = (name, ok, info) => results.push({name, ok: !!ok, info});
  const wait = ms => new Promise(r => setTimeout(r, ms));
  const $ = id => document.getElementById(id);
  const all = (q, el = document) => Array.from(el.querySelectorAll(q));
  const shown = el => !!el && el.getClientRects().length > 0;
  await document.fonts.ready;
  await wait(400);
  try {
    const wide = innerWidth > 700;
    check('nothing sticks out sideways', document.documentElement.scrollWidth <= innerWidth, document.documentElement.scrollWidth);
    check('every chart is drawn', all('.help-chart').length === 5 && all('.help-chart svg').length === 5
      && all('.help-chart path').every(p => !/NaN|undefined/.test(p.getAttribute('d'))));
    check('diagrams: the drawing for this width', all('.d-wide').every(s => shown(s) === wide) && all('.d-narrow').every(s => shown(s) !== wide));
    const out = [];
    all(wide ? '.d-wide' : '.d-narrow').forEach(svg => {
      const frame = svg.getBoundingClientRect();
      all('text', svg).forEach(t => {
        const r = t.getBoundingClientRect(), shape = t.parentNode.matches('.d-box') && t.parentNode.querySelector('rect');
        const b = shape ? shape.getBoundingClientRect() : frame;
        if (r.left < b.left + (shape ? 3 : -1) || r.right > b.right - (shape ? 3 : -1)) out.push([t.textContent, r.left - b.left, b.right - r.right]);
        if (r.height < 9) out.push([t.textContent, 'too small', r.height]);
      });
    });
    check('no diagram text outside its box, or too small to read', !out.length, out);
    const tags = all('[data-chart="filter"] .tag').map(t => t.getBoundingClientRect());
    check('the two labels over the chart don’t run into each other', tags.length === 2 && tags[0].right < tags[1].left, tags);

    const per = all('.bar').map(b => b.querySelector('i').getBoundingClientRect().width / parseFloat(b.textContent));
    check('the bars are as long as their numbers say', per.length === 8 && Math.max(...per) / Math.min(...per) < 1.02, per);

    const says = $('try-says').textContent, line = () => document.querySelector('[data-chart="try"] .room').getAttribute('d');
    const before = line();
    check('the example room to start with', /12% of its size, 5\.0 hours late.*45% through/.test(says) && all('#try-presets [aria-pressed="true"]').length === 1, says);
    $('try-tau').value = 0;
    $('try-tau').dispatchEvent(new Event('input', {bubbles: true}));
    check('a slider redraws the room and what it says', line() !== before && /τ = 1\.0 h/.test($('try-tau-out').textContent)
      && /44% of its size, 1\.0 hours late/.test($('try-says').textContent) && !all('#try-presets [aria-pressed="true"]').length, $('try-says').textContent);
    all('#try-presets button')[2].click();
    check('an example sets all three', $('try-gain').value === '30' && $('try-heat').value === '36' && all('#try-presets button')[2].getAttribute('aria-pressed') === 'true');

    const D = JSON.parse($('help-data').textContent);
    const point = (name, share, type = 'pointermove') => {
      const box = document.querySelector(`[data-chart="${name}"]`), r = box.getBoundingClientRect();
      box.dispatchEvent(new PointerEvent(type, {bubbles: true, pointerType: 'mouse', clientX: r.left + 30 + share * (r.width - 36), clientY: r.top + 40}));
    };
    check('a hint until it’s pointed at', $('filter-says').classList.contains('is-hint'));
    point('filter', (D.filter.door[0] + 2) / 504);
    check('the open door reads as left out', /^Day 16, .*left out$/.test($('filter-says').textContent), $('filter-says').textContent);
    check('…with the crosshair on both charts', all('[data-chart^="filter"] .cross').every(c => c.style.visibility === 'visible'));
    point('filter-miss', (D.filter.snap[0] + 40) / 504);
    check('the cold snap reads as kept, from the lower chart too', /: kept$/.test($('filter-says').textContent), $('filter-says').textContent);
    point('filter', 0, 'pointerleave');
    check('gone with the pointer', $('filter-says').classList.contains('is-hint') && all('[data-chart^="filter"] .cross').every(c => c.style.visibility === 'hidden'));
    point('sure', 0.9);
    check('the runs: how many are below then', /days ahead: .*likely .* of 51 runs below the alert then$/.test($('sure-says').textContent), $('sure-says').textContent);
    point('change', 0.1);
    check('before the change: not learned from', /not learned from/.test($('change-says').textContent), $('change-says').textContent);

    check('the section list: beside the text, or above it', wide ? $('short').getBoundingClientRect().left > document.querySelector('.help-toc').getBoundingClientRect().right
      : document.querySelector('.help-toc').getBoundingClientRect().bottom < $('short').getBoundingClientRect().top);
    check('no script errors', !__errors.length, __errors);
  } catch (e) { check('the harness ran', false, String(e && e.stack || e)); }
  const pre = document.createElement('pre');
  pre.id = '__out';
  pre.textContent = 'RESULT' + JSON.stringify(results) + 'END';
  document.body.appendChild(pre);
});
</script>
"""


@needs_chromium
@pytest.mark.parametrize('width,theme', [(1280, 'graphite'), (390, 'light')])
def test_the_page_draws_and_answers(tmp_path, html, width, theme):
    seed = f"<script>try {{ localStorage.setItem('cockpit.theme', {json.dumps(theme)}); }} catch (e) {{}}</script>"
    page = html().replace('/static/', (ROOT / 'static').as_uri() + '/').replace('<head>', '<head>' + seed + HARNESS, 1)
    path = tmp_path / 'help.html'
    path.write_text(page)
    _assert_all(_run_realtime(path, width, 1000))
