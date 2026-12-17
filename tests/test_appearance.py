"""Appearance → Colors: surface tint, chart palette, status palette, contrast.

`Cockpit.colors` (static/app.js) turns those settings into an override sheet,
`<style id="cockpit-theme-vars">`, with an `html[data-theme="…"]` block per
theme, and caches it (`cockpit.themeCss`) for the boot script in base.html.
These tests render the real dashboard (the shell is the same on every page):

- every combination keeps text, status colors and chart text readable
  (WCAG contrast, measured through the real cascade), and High contrast never
  reads weaker than Standard;
- the stock look writes no override at all, and the token table app.js tints
  from still matches app.css;
- the settings UI stores, applies and resets each choice, and the charts'
  `Cockpit.seriesColors()` follows the palette in both modes;
- the boot script applies the cached sheet before app.js runs (no flash of the
  stock colors), and ignores anything that isn't one of ours.
"""
import pathlib
import re

import pytest

from tests.test_layout import CHROMIUM, _render_dashboard
from tests.test_sortable import _assert_all, _run

ROOT = pathlib.Path(__file__).resolve().parent.parent


# Shared in-page helpers: parse any CSS color through the browser, composite
# a translucent color over its backdrop, WCAG contrast.
COLOR_JS = r"""
const probe = document.createElement('span');
document.body.appendChild(probe);
function parseColor(str) {
  probe.style.color = '';
  probe.style.color = str;
  const m = getComputedStyle(probe).color.match(/[\d.]+/g).map(Number);
  return {r: m[0], g: m[1], b: m[2], a: m.length > 3 ? m[3] : 1};
}
function over(fg, bg) {
  const a = fg.a;
  return {r: fg.r * a + bg.r * (1 - a), g: fg.g * a + bg.g * (1 - a), b: fg.b * a + bg.b * (1 - a), a: 1};
}
function lum(c) {
  const f = v => { v /= 255; return v <= 0.04045 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); };
  return 0.2126 * f(c.r) + 0.7152 * f(c.g) + 0.0722 * f(c.b);
}
function contrast(a, b) {
  const x = lum(a), y = lum(b);
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}
const tok = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
function sheet() {
  let el = document.getElementById('cockpit-theme-vars');
  if (!el) { el = document.createElement('style'); el.id = 'cockpit-theme-vars'; document.head.appendChild(el); }
  return el;
}
"""


CONTRAST_TEST = COLOR_JS + r"""
const C = Cockpit.colors;
const tints = C.TINTS.map(t => t.id).concat(
  ['#ff0000', '#00ff00', '#0000ff', '#ffff00', '#ff00ff', '#00ffff', '#808080', '#000000', '#ffffff', '#4a6fa5']);
const failures = [];
const weaker = [];
let combos = 0;
function measure() {
  const bg = parseColor(tok('--bg'));
  const solid = parseColor(tok('--surface-solid'));
  const card = over(parseColor(tok('--surface')), bg);
  // the worst of the two surfaces text actually sits on
  const on = name => {
    const fg = parseColor(tok(name));
    return Math.min(contrast(over(fg, solid), solid), contrast(over(fg, card), card));
  };
  const out = {};
  ['--text', '--text-2', '--text-3', '--chart-text', '--ok', '--warn', '--bad', '--info'].forEach(n => { out[n] = on(n); });
  out.border = parseColor(tok('--border')).a;
  return out;
}
for (const theme of ['graphite', 'light', 'matrix']) {
  const accent = theme === 'matrix' ? '#00ff41' : '#3ddc97';
  document.documentElement.style.setProperty('--accent', accent);
  document.documentElement.style.setProperty('--accent-rgb', theme === 'matrix' ? '0, 255, 65' : '61, 220, 151');
  document.documentElement.setAttribute('data-theme', theme);
  for (const tint of (theme === 'matrix' ? ['slate'] : tints)) {
    for (const status of ['standard', 'colorblind']) {
      const got = {};
      for (const level of ['standard', 'high']) {
        sheet().textContent = C.css({tint, palette: 'default', status, contrast: level, accent});
        const m = got[level] = measure();
        combos++;
        const where = `${theme} tint=${tint} status=${status} contrast=${level}`;
        const need = {
          '--text': 7, '--text-2': 4.5, '--text-3': level === 'high' ? 4.5 : 3,
          '--chart-text': level === 'high' ? 4.5 : 3,
          '--ok': 3, '--warn': 3, '--bad': 3, '--info': 3,
        };
        Object.entries(need).forEach(([n, min]) => {
          if (!(m[n] >= min)) failures.push(`${where}: ${n} ${m[n].toFixed(2)} < ${min}`);
        });
      }
      ['--text', '--text-2', '--text-3', '--chart-text'].forEach(n => {
        if (got.high[n] < got.standard[n] - 0.01) weaker.push(`${theme} ${tint} ${status}: ${n} high ${got.high[n].toFixed(2)} < standard ${got.standard[n].toFixed(2)}`);
      });
      if (got.high.border <= got.standard.border) weaker.push(`${theme} ${tint}: border alpha ${got.high.border} <= ${got.standard.border}`);
    }
  }
}
sheet().remove();
check('every combination was measured', combos === 2 * (2 * 2 * tints.length) + 2 * 2, combos);
check('text, status colors and chart text stay readable everywhere', failures.length === 0, failures.slice(0, 30));
check('high contrast is never weaker than standard', weaker.length === 0, weaker.slice(0, 30));
"""


TABLE_TEST = COLOR_JS + r"""
const C = Cockpit.colors;
// The stock look is no override at all
const stock = {tint: 'slate', palette: 'default', status: 'standard', contrast: 'standard', accent: '#3ddc97'};
check('the stock look writes no sheet', C.css(stock) === '', C.css(stock));
check('stock settings: no sheet in the page, nothing cached',
  !document.getElementById('cockpit-theme-vars') && localStorage.getItem('cockpit.themeCss') === null);
// The neutral table app.js tints from reproduces app.css (keep in step)
const drift = [];
for (const theme of ['graphite', 'light']) {
  document.documentElement.setAttribute('data-theme', theme);
  Object.entries(C.NEUTRALS[theme]).forEach(([name, [L, Ch, H, alpha]]) => {
    const want = parseColor(tok(name));
    const got = C.oklchToRgb(L, Ch, H);
    const d = Math.max(Math.abs(got.r - want.r), Math.abs(got.g - want.g), Math.abs(got.b - want.b));
    const da = Math.abs((alpha == null ? 1 : alpha) - want.a);
    if (d > 2 || da > 0.005) drift.push(`${theme} ${name}: table ${JSON.stringify(got)} a=${alpha} vs app.css ${tok(name)}`);
  });
  // and the stock status / palette lists shown in the previews are app.css's
  const st = C.statusColors('standard', theme);
  ['ok', 'warn', 'bad', 'info'].forEach(r => {
    if (st[r] !== tok('--' + r)) drift.push(`${theme} --${r}: preview ${st[r]} vs app.css ${tok('--' + r)}`);
  });
  C.paletteColors('default', theme).forEach((hex, i) => {
    if (hex !== tok(`--series-${i + 1}`)) drift.push(`${theme} --series-${i + 1}: ${hex} vs ${tok(`--series-${i + 1}`)}`);
  });
}
document.documentElement.setAttribute('data-theme', 'matrix');
const ms = C.statusColors('standard', 'matrix');
['ok', 'warn', 'bad', 'info'].forEach(r => { if (ms[r] !== tok('--' + r)) drift.push(`matrix --${r}`); });
document.documentElement.setAttribute('data-theme', 'graphite');
check('the token table matches app.css', drift.length === 0, drift);
// Palettes: 8 distinct colors per mode
const bad = C.PALETTES.filter(p => ['dark', 'light'].some(m =>
  p[m].length !== 8 || new Set(p[m]).size !== 8 || p[m].some(x => !/^#[0-9a-f]{6}$/.test(x))));
check('every palette has 8 distinct hex colors per mode', bad.length === 0, bad.map(p => p.id));
// A tint really re-hues: Ocean's background is bluer than Warm's, Neutral has no chroma
const bgOf = tint => C.hexToOklch(C.tokens('graphite', Object.assign({}, stock, {tint}))['--bg']);
check('neutral is gray', bgOf('neutral')[1] < 0.003, bgOf('neutral'));
check('ocean is blue-ish, warm is warm', Math.abs(bgOf('ocean')[2] - 236) < 12 && Math.abs(bgOf('warm')[2] - 62) < 20,
  [bgOf('ocean'), bgOf('warm')]);
// Lightness is kept: a tint never moves the background's L by more than a hair
check('tints keep the theme\'s lightness', ['ocean', 'warm', 'forest', 'plum', '#ff0000'].every(t =>
  Math.abs(bgOf(t)[0] - 0.1498) < 0.012), ['ocean', 'warm', 'forest', 'plum', '#ff0000'].map(bgOf));
// Custom: hue and strength come from the pick; a gray pick is neutral
const ct = C.resolveTint('#808080', '#3ddc97');
check('a gray custom tint has no strength', ct && ct.k < 0.05, ct);
check('an accent tint with a gray accent is neutral', C.resolveTint('accent', '#888888').k === 0);
"""


UI_TEST = COLOR_JS + r"""
const C = Cockpit.colors;
const root = document.documentElement;
let themeEvents = 0;
document.addEventListener('cockpit:theme', () => themeEvents++);
Cockpit.openSettings('appearance');
await wait(100);
const panel = document.querySelector('[data-panel="appearance"]');
const tintCards = [...panel.querySelectorAll('#tint-options [data-tint]')];
check('a card per tint preset, then Custom', tintCards.map(c => c.dataset.tint).join() ===
  C.TINTS.map(t => t.id).concat('custom').join(), tintCards.map(c => c.dataset.tint));
check('slate is selected by default', panel.querySelector('[data-tint="slate"]').getAttribute('aria-pressed') === 'true');
check('previews are drawn from the generated colors',
  panel.querySelector('[data-tint="ocean"] .tint-swatch').style.getPropertyValue('--sw-bg') ===
  C.tintPreview('graphite', 'ocean').bg);
check('reset is disabled at the stock colors', document.getElementById('reset-colors-btn').disabled);
const stockBg = tok('--bg'), stockText2 = tok('--text-2'), stockOk = tok('--ok');

// Tint
panel.querySelector('[data-tint="ocean"]').click();
await wait(30);
const css = document.getElementById('cockpit-theme-vars');
check('ocean: stored', localStorage.getItem('cockpit.tint') === 'ocean');
check('ocean: the sheet is in the page and cached for boot', css && css.textContent === localStorage.getItem('cockpit.themeCss')
  && css.textContent.startsWith('/*cockpit-theme'));
check('ocean: the background changed', tok('--bg') !== stockBg && /^#[0-9a-f]{6}$/.test(tok('--bg')), tok('--bg'));
check('ocean: the theme-color meta follows', document.querySelector('meta[name="theme-color"]').content === tok('--bg'));
check('ocean: selected', panel.querySelector('[data-tint="ocean"]').getAttribute('aria-pressed') === 'true'
  && panel.querySelector('[data-tint="slate"]').getAttribute('aria-pressed') === 'false');
check('pages hear about it', themeEvents >= 1, themeEvents);
check('reset is enabled now', !document.getElementById('reset-colors-btn').disabled);

// Custom tint through the color input
const input = document.getElementById('tint-custom');
input.value = '#a0522d';
input.dispatchEvent(new Event('input', {bubbles: true}));
await wait(200);
check('custom: stored as the hex', localStorage.getItem('cockpit.tint') === '#a0522d');
check('custom: its card is selected and shows the tint', panel.querySelector('[data-tint="custom"]').classList.contains('is-on')
  && !panel.querySelector('[data-tint="custom"] .tint-swatch').classList.contains('is-blank'));
const warmHue = C.hexToOklch(tok('--bg'))[2];
check('custom: the background takes the pick\'s hue', Math.abs(warmHue - C.hexToOklch('#a0522d')[2]) < 15, warmHue);

// Chart colors
const vivid = C.PALETTES.find(p => p.id === 'vivid');
panel.querySelector('[data-palette="vivid"]').click();
await wait(30);
check('vivid: stored', localStorage.getItem('cockpit.palette') === 'vivid');
check('vivid: Cockpit.seriesColors() is the dark set', JSON.stringify(Cockpit.seriesColors()) === JSON.stringify(vivid.dark),
  Cockpit.seriesColors());
check('vivid: plotly colorway follows', JSON.stringify(Cockpit.plotlyTheme().colorway) === JSON.stringify(vivid.dark));
check('palette strips show the colors', [...panel.querySelectorAll('[data-palette="earth"] .palette-strip i')]
  .map(i => parseColor(i.style.background)).every((c, n) => {
    const want = parseColor(C.PALETTES.find(p => p.id === 'earth').dark[n]);
    return c.r === want.r && c.g === want.g && c.b === want.b;
  }));

// Status colors
panel.querySelector('[data-status="colorblind"]').click();
await wait(30);
check('colorblind: stored', localStorage.getItem('cockpit.status') === 'colorblind');
check('colorblind: --ok is blue, --bad orange', tok('--ok') === C.STATUS.colorblind.graphite.ok
  && tok('--bad') === C.STATUS.colorblind.graphite.bad && tok('--ok-rgb') === '55, 146, 253', [tok('--ok'), tok('--ok-rgb')]);

// Contrast
panel.querySelector('[data-contrast-value="high"]').click();
await wait(30);
check('high contrast: stored and pressed', localStorage.getItem('cockpit.contrast') === 'high'
  && panel.querySelector('[data-contrast-value="high"]').getAttribute('aria-pressed') === 'true');
check('high contrast: secondary text is stronger', contrast(parseColor(tok('--text-2')), parseColor(tok('--surface-solid')))
  > contrast(parseColor(stockText2), parseColor('#12161e')));

// Light theme: the light steps of the same choices
panel.querySelector('[data-theme-value="light"]').click();
await wait(30);
check('light: the vivid light set', JSON.stringify(Cockpit.seriesColors()) === JSON.stringify(vivid.light), Cockpit.seriesColors());
check('light: colorblind light status', tok('--ok') === C.STATUS.colorblind.light.ok, tok('--ok'));
check('light: previews switch to light', panel.querySelector('[data-palette="vivid"] .palette-strip i').style.background !== ''
  && parseColor(panel.querySelector('[data-palette="vivid"] .palette-strip i').style.background).r === parseColor(vivid.light[0]).r);

// Matrix: no tint
panel.querySelector('[data-theme-value="matrix"]').click();
await wait(30);
check('matrix: tint cards are disabled', document.getElementById('tint-options').classList.contains('is-disabled')
  && panel.querySelector('[data-tint="ocean"]').disabled && document.getElementById('tint-custom').disabled);
check('matrix: the hint says why', /Matrix/.test(document.getElementById('tint-hint').textContent));
check('matrix: the tint isn\'t applied', tok('--bg') === '#000000', tok('--bg'));
check('matrix: palette and status still are', tok('--series-1') === vivid.dark[0] && tok('--ok') === C.STATUS.colorblind.matrix.ok);

// Back to graphite, then the command palette
panel.querySelector('[data-theme-value="graphite"]').click();
await wait(30);
Cockpit.openPalette();
await wait(60);
const pin = document.querySelector('.palette-input');
pin.value = 'contrast';
pin.dispatchEvent(new Event('input', {bubbles: true}));
await wait(30);
const titles = [...document.querySelectorAll('.palette-item .palette-title')].map(e => e.textContent);
check('palette offers the contrast toggle', titles.includes('Contrast: standard'), titles);
pin.value = 'reset colors';
pin.dispatchEvent(new Event('input', {bubbles: true}));
await wait(30);
const titles2 = [...document.querySelectorAll('.palette-item .palette-title')].map(e => e.textContent);
check('palette offers Reset colors', titles2.includes('Reset colors'), titles2);
Cockpit.closeModal(document.getElementById('paletteModal'));
await wait(30);

// Reset
document.getElementById('reset-colors-btn').click();
await wait(30);
check('reset: settings removed', ['cockpit.tint', 'cockpit.palette', 'cockpit.status', 'cockpit.contrast', 'cockpit.themeCss']
  .every(k => localStorage.getItem(k) === null));
check('reset: accent back to stock', localStorage.getItem('cockpit.accent') === '#3ddc97');
check('reset: no sheet, stock tokens', !document.getElementById('cockpit-theme-vars') && tok('--bg') === stockBg
  && tok('--ok') === stockOk && tok('--text-2') === stockText2, [tok('--bg'), tok('--ok')]);
check('reset: slate selected, reset disabled', panel.querySelector('[data-tint="slate"]').getAttribute('aria-pressed') === 'true'
  && document.getElementById('reset-colors-btn').disabled);
check('appearance never syncs', typeof Cockpit.sync.isSyncedKey === 'function' && !['cockpit.tint', 'cockpit.palette',
  'cockpit.status', 'cockpit.contrast', 'cockpit.themeCss'].some(k => Cockpit.sync.isSyncedKey(k)));
"""


BOOT_SEED = r"""
localStorage.setItem('cockpit.themeCss', '/*cockpit-theme 1*/\nhtml[data-theme="graphite"]{--bg:#123456;--series-1:#abcdef}');
"""

# Runs during parsing, after app.css has loaded and before the deferred app.js
BOOT_PROBE = r"""<script>
window.__atParse = {
  bg: getComputedStyle(document.documentElement).getPropertyValue('--bg').trim(),
  s1: getComputedStyle(document.documentElement).getPropertyValue('--series-1').trim(),
  cockpit: !!window.Cockpit,
};
</script>"""

BOOT_TEST = r"""
check('the cached sheet was in place before app.js ran', __atParse.bg === '#123456' && __atParse.s1 === '#abcdef'
  && __atParse.cockpit === false, __atParse);
// The settings themselves are stock, so app.js drops the stale sheet and its cache
check('app.js then regenerates it (stock: nothing)', !document.getElementById('cockpit-theme-vars')
  && localStorage.getItem('cockpit.themeCss') === null
  && getComputedStyle(document.documentElement).getPropertyValue('--bg').trim() === '#090b10');
"""

FOREIGN_SEED = r"""
localStorage.setItem('cockpit.themeCss', 'html{--bg:#ff0000}');
localStorage.setItem('cockpit.palette', 'earth');
"""

FOREIGN_TEST = r"""
check('a cache without our marker is never applied', __atParse.bg === '#090b10', __atParse);
check('app.js writes its own sheet for the saved palette', localStorage.getItem('cockpit.themeCss').startsWith('/*cockpit-theme')
  && getComputedStyle(document.documentElement).getPropertyValue('--series-1').trim() === Cockpit.colors.PALETTES.find(p => p.id === 'earth').dark[0]);
"""


def _with_probe(page):
    html = page.read_text()
    html = re.sub(r'(<script[^>]*app\.js[^>]*></script>)', BOOT_PROBE + r'\1', html, count=1)
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_every_color_combination_stays_readable(tmp_path):
    _assert_all(_run(_render_dashboard(tmp_path, CONTRAST_TEST), 1240, 900))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_token_table_matches_app_css(tmp_path):
    _assert_all(_run(_render_dashboard(tmp_path, TABLE_TEST), 1240, 900))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_color_settings_ui(tmp_path):
    _assert_all(_run(_render_dashboard(tmp_path, UI_TEST), 1240, 1200))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_boot_applies_cached_colors_before_app_js(tmp_path):
    _assert_all(_run(_with_probe(_render_dashboard(tmp_path, BOOT_TEST, BOOT_SEED)), 1240, 900))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_boot_ignores_a_foreign_cache(tmp_path):
    _assert_all(_run(_with_probe(_render_dashboard(tmp_path, FOREIGN_TEST, FOREIGN_SEED)), 1240, 900))


def test_boot_script_and_app_js_agree_on_the_cache():
    base = (ROOT / 'templates' / 'base.html').read_text()
    app = (ROOT / 'static' / 'app.js').read_text()
    for needle in ("'cockpit.themeCss'", "'cockpit-theme-vars'", '/*cockpit-theme'):
        assert needle in base, needle
        assert needle in app, needle
