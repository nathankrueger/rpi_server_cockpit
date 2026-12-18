"""
The search field on the player tile (MediaLibrary.attachQuick in
static/media-library.js) and the A-Z list under a letter page, on the REAL
dashboard template in headless Chromium, with the library browser test's
stubbed fetch and fake socket.io (tests/test_media_library_ui.py).

The field: it sits left of the tile's search button (its own line in a narrow
card); typing asks /suggest only once it pauses (one request for a word typed
at speed), narrowing what's on screen at once meanwhile, and answers are kept,
so Backspace asks nothing; grouped suggestions with the typed part in bold;
arrows, Enter, Escape; picking an album opens the browser on it with the full
search under it (Back = the search, Back = the library); picking a song opens
its album with the song marked; a suggestion's play button plays it; Enter
with nothing picked opens the full search; the index still building says so
and isn't cached.

The A-Z list: an All button, then every letter's items in order, with a
heading per letter, paging within a letter.
"""
import shutil

import pytest

from tests.test_media_library_ui import _render
from tests.test_sortable import _run, _assert_all

CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

COMMON = r"""
const $ = id => document.getElementById(id);
const until = async (fn, ms = 4000) => { for (let t = 0; t < ms; t += 20) { if (fn()) return true; await wait(20); } return false; };
const body = $('library-body');
const title = () => $('library-title').textContent;
const key = (name, opts) => new KeyboardEvent('keydown', Object.assign({key: name, bubbles: true, cancelable: true}, opts));
"""

QUICK = COMMON + r"""
const S = '/api/device/stereo/suggest';
const ART = '/api/device/stereo/browse_art?t=sig%3A%2FArtwork';
const it = (text, type, extra) => Object.assign({text, text2: null, type, browse: null, menu: null, play: null,
  action: null, image: null}, extra);
const AJA = it('Aja', 'album', {text2: 'Steely Dan', browse: 'LM:aja', play: 'sig:/Add?album=Aja', image: ART + 'Aja',
  menu: 'LM:aja:menu', tracks: 2});
const COW = it('Black Cow', 'track', {text2: 'Steely Dan • Aja', play: 'sig:/Add?playnow=cow', image: ART + 'Aja', album: AJA});
const STAY = it('Stay', 'track', {text2: 'Nina Q • Elsewhere', play: 'sig:/Add?playnow=stay', image: ART + 'Else'});
const answer = (sections, extra) => Object.assign({source: 'index', building: false, count: 3,
  search_key: 'LocalMusic:Search', sections}, extra);
window.__FIX[S + '||'] = answer([]);
window.__FIX[S + '||st'] = answer([
  {title: 'Artists', kind: 'artist', items: [it('Steely Dan', 'artist', {browse: 'LM:steely'})]},
  {title: 'Albums', kind: 'album', items: [AJA]},
  {title: 'Songs', kind: 'track', items: [COW, STAY]}]);
window.__FIX[S + '||steely'] = answer([
  {title: 'Artists', kind: 'artist', items: [it('Steely Dan', 'artist', {browse: 'LM:steely'})]},
  {title: 'Albums', kind: 'album', items: [AJA]},
  {title: 'Songs', kind: 'track', items: [COW]}]);
window.__FIX[S + '||aja'] = answer([{title: 'Albums', kind: 'album', items: [AJA]}]);
window.__FIX[S + '||zz'] = answer([], {source: 'player', building: true, count: null});
window.__FIX['/api/device/stereo/browse|LocalMusic:Search|st'] = {type: 'search', service: 'Library',
  search_key: 'LocalMusic:Search', next: null, play: null,
  sections: [{title: 'Albums', type: 'albums', more: null, items: [AJA]}]};

const input = await (async () => { await until(() => $('device-stereo-quick')); return $('device-stereo-quick'); })();
const btn = $('device-stereo-library');
const panel = () => $('device-stereo-quick-list');
const asked = () => window.__gets.filter(k => k.startsWith(S + '|'));
const rows = () => Array.from(panel().querySelectorAll('.lib-sug-row:not(.is-all)'));
const names = () => rows().map(r => r.querySelector('.lib-title').textContent);
const heads = () => Array.from(panel().querySelectorAll('.lib-sug-head')).map(e => e.textContent);
const shown = () => panel() && !panel().hidden;
const plays = () => window.__posts.filter(p => p.path === '/api/device/stereo/play').map(p => p.body.token);
const toastSaid = re => Array.from(document.querySelectorAll('.toast-text')).some(t => re.test(t.textContent));
async function type(s, gap) {
  for (const ch of s) {
    input.value += ch;
    input.dispatchEvent(new Event('input'));
    await wait(gap);
  }
}
function setTo(s) { input.value = s; input.dispatchEvent(new Event('input')); }

// --- where it is
const ir = input.getBoundingClientRect(), br = btn.getBoundingClientRect();
const titleEl = document.querySelector('#device-stereo .card-title');
const tr = titleEl.getBoundingClientRect();
if (window.innerWidth >= 1000) {
  check('the field sits left of the search button, in the head', ir.right <= br.left + 1 && Math.abs((ir.top + ir.bottom) / 2 - (br.top + br.bottom) / 2) < 3
    && Math.abs((ir.top + ir.bottom) / 2 - (tr.top + tr.bottom) / 2) < 6, [ir.right, br.left, ir.top, br.top, tr.top]);
  check('...with room to type', ir.width >= 140, ir.width);
} else {
  const card = $('device-stereo').getBoundingClientRect();
  check('a narrow card gives it a line of its own, under the title', ir.top >= tr.bottom - 1 && ir.right <= br.left + 1
    && ir.width > card.width * 0.6, [ir.top, tr.bottom, ir.width, card.width]);
}
check('it is a combobox for its list', input.getAttribute('role') === 'combobox'
  && input.getAttribute('aria-controls') === 'device-stereo-quick-list' && input.placeholder === 'Search library');

// --- focus warms the index; typing asks once it pauses
input.focus();
await until(() => asked().length === 1);
check('focus asks the server to have the index ready', asked()[0] === S + '||', asked());
await type('st', 60);
check('nothing is asked while typing', asked().length === 1, asked());
await until(() => names().length === 4);
check('one request for "st", once typing paused', asked().join(',') === [S + '||', S + '||st'].join(','), asked());
check('grouped by kind', heads().join(',') === 'Artists,Albums,Songs', heads());
check('suggestions', names().join(',') === 'Steely Dan,Aja,Black Cow,Stay', names());
const bold = Array.from(panel().querySelectorAll('.lib-title b')).map(b => b.textContent);
check('the typed part is bold', bold.join(',') === 'St,St', bold);
const pr = panel().getBoundingClientRect();
check('the list hangs under the field, on screen', pr.top >= input.getBoundingClientRect().bottom && pr.top - input.getBoundingClientRect().bottom < 12
  && pr.left >= 0 && pr.right <= window.innerWidth && pr.bottom <= window.innerHeight + 1, [pr.top, pr.left, pr.right, pr.bottom]);
check('the last option searches everything', /Search for “st”/.test(panel().querySelector('.lib-sug-row.is-all').textContent));

await type('e', 0);
check('a keystroke narrows what is shown at once, without asking',
  names().join(',') === 'Steely Dan,Aja,Black Cow' && asked().length === 2 && panel().classList.contains('is-pending'), [names(), asked()]);
await type('ely', 60);
check('still nothing asked mid-word', asked().length === 2, asked());
await until(() => asked().length === 3 && !panel().classList.contains('is-pending'));
check('the whole word typed at speed costs one request', asked()[2] === S + '||steely', asked());

setTo('st');
check('Backspace to an earlier query answers from memory, asking nothing',
  names().join(',') === 'Steely Dan,Aja,Black Cow,Stay' && !panel().classList.contains('is-pending'), names());
await wait(300);
check('...even after the pause', asked().length === 3, asked());

// --- keyboard
input.dispatchEvent(key('ArrowDown'));
check('ArrowDown picks the first suggestion', rows()[0].classList.contains('is-active')
  && input.getAttribute('aria-activedescendant') === rows()[0].id);
input.dispatchEvent(key('ArrowUp'));
check('ArrowUp from the top wraps to "Search for"', panel().querySelector('.lib-sug-row.is-all').classList.contains('is-active'));
input.dispatchEvent(key('ArrowDown')); input.dispatchEvent(key('ArrowDown'));
check('...and on down the list', rows()[1].classList.contains('is-active'));
input.dispatchEvent(key('Enter'));
check('Enter on an album opens the browser at it', Cockpit.isModalOpen('libraryModal') && !shown());
await until(() => body.querySelector('.lib-hero'));
check('the album, with its hero', title() === 'Aja' && body.querySelector('.lib-hero-title').textContent === 'Aja', title());
check('the full search is under it', $('library-subtitle').textContent === 'Library › “st”' && $('library-search').value === 'st',
  [$('library-subtitle').textContent, $('library-search').value]);
$('library-back').click();
await until(() => title() === '“st”' && body.querySelector('.lib-tile, .lib-row'));
check('Back is the search results', title() === '“st”' && body.querySelector('.lib-section-title').textContent === 'Albums');
$('library-back').click();
await until(() => body.querySelector('.lib-row') && title() === 'Library');
check('Back again is the library', title() === 'Library' && $('library-back').hidden);
await until(() => document.querySelectorAll('#library-sources .lib-source').length > 1);
check('with the source chips', document.querySelector('#library-sources .lib-source').textContent === 'Library');
Cockpit.closeModal('libraryModal');

// --- a song opens its album, marked
input.focus();
setTo('st');
await until(() => shown() && names().length === 4);
rows()[2].dispatchEvent(new MouseEvent('click', {bubbles: true}));
await until(() => body.querySelector('.lib-row.is-found'));
const found = body.querySelector('.lib-row.is-found');
check('picking a song opens its album with the song marked', title() === 'Aja' && found
  && found.querySelector('.lib-title').textContent === '1. Black Cow', found && found.textContent);
Cockpit.closeModal('libraryModal');

// --- play from a suggestion
input.focus();
setTo('st');
await until(() => shown() && names().length === 4);
rows()[3].querySelector('.lib-sug-play').click();
await until(() => plays().length === 1);
check('a suggestion\'s play button plays it, posting its link', plays()[0] === 'sig:/Add?playnow=stay' && !Cockpit.isModalOpen('libraryModal'), plays());
await until(() => toastSaid(/Playing “Stay”/));
check('...and says so', toastSaid(/Playing “Stay”/));
check('artists have no play button', !rows()[0].querySelector('.lib-sug-play'));

// --- Escape, Enter for everything, the button
input.dispatchEvent(key('Escape'));
check('Escape closes the list, keeps the text', !shown() && input.value === 'st');
input.dispatchEvent(key('Escape'));
check('a second Escape clears it', input.value === '');
setTo('aja');
await until(() => shown() && names().join() === 'Aja');
input.dispatchEvent(key('Enter'));
await until(() => title() === '“aja”' && body.querySelector('.lib-section-title'));
check('Enter with nothing picked opens the full search', title() === '“aja”' && !shown());
Cockpit.closeModal('libraryModal');
btn.click();
await until(() => title() === '“aja”');
check('the search button opens the browser at what is typed', Cockpit.isModalOpen('libraryModal') && title() === '“aja”');
Cockpit.closeModal('libraryModal');
input.focus();
setTo('');
check('clearing the field closes the list', !shown());
btn.click();
await until(() => Cockpit.isModalOpen('libraryModal'));
check('the button with nothing typed opens the browser where it was', title() === '“aja”', title());
Cockpit.closeModal('libraryModal');

// --- a click outside closes it; the index still building
input.focus();
setTo('zz');
await until(() => shown() && panel().querySelector('.lib-sug-empty') && !panel().classList.contains('is-pending'));
check('while the index builds it says so', panel().querySelector('.lib-sug-empty').textContent === 'Indexing the library…');
const n = asked().length;
setTo('z'); setTo('zz');
await until(() => asked().length > n);
check('an answer from before the index was ready is not kept', asked().length === n + 1, asked().slice(n));
document.body.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
check('a press outside closes the list', !shown());
"""

AZ = COMMON + r"""
await until(() => $('device-stereo-library'));
$('device-stereo-library').click();
await until(() => body.querySelector('.lib-row'));
Array.from(body.querySelectorAll('.lib-row-main')).find(b => b.textContent.includes('Albums')).click();
await until(() => body.querySelector('.lib-letter'));
const all = body.querySelector('.lib-letter-all');
check('the letters start with All', all && all.textContent === 'AllA–Z');
const az = body.querySelector('.lib-az');
check('everything A-Z is listed under the letters', az && az.querySelector('.lib-section-title').textContent === 'All, A–Z'
  && az.getBoundingClientRect().top >= body.querySelector('.lib-letters').getBoundingClientRect().bottom);
// The list loads as it nears the screen (an IntersectionObserver); the button does the same
for (let i = 0; i < 6 && az.querySelector('.lib-more button'); i++) {
  await until(() => !az.querySelector('.lib-more button') || az.querySelector('.lib-more button').textContent === 'Load more', 1000);
  const b = az.querySelector('.lib-more button');
  if (b) b.click();
  await wait(80);
}
await until(() => !az.querySelector('.lib-more'));
const heads = Array.from(az.querySelectorAll('.lib-az-head')).map(e => e.textContent);
const tiles = Array.from(az.querySelectorAll('.lib-tile-title')).map(e => e.textContent);
check('a heading per letter, in order', heads.join(',') === 'A,B', heads);
check('every item, each letter\'s pages in order', tiles.join(',') === 'Abbey Road,Aja,Amused to Death,Bitches Brew', tiles);
check('the headings stick while their items scroll by', getComputedStyle(az.querySelector('.lib-az-head')).position === 'sticky');
check('each letter page asked once', ['|LM:A|', '|LM:A2|', '|LM:B|'].every(k => window.__gets.filter(g => g.endsWith(k)).length === 1),
  window.__gets.filter(g => g.includes('|LM:')));
body.scrollTop = 0;
// smooth scrolling doesn't advance under virtual time: same target, at once
const scrollCalls = [];
const realScrollTo = body.scrollTo.bind(body);
body.scrollTo = (o) => { scrollCalls.push(o); realScrollTo(Object.assign({}, o, {behavior: 'auto'})); };
all.click();
await wait(100);
check('...smoothly', scrollCalls.length === 1 && scrollCalls[0].behavior === 'smooth', scrollCalls);
const box = body.getBoundingClientRect();
check('All scrolls to the list', Math.abs(az.getBoundingClientRect().top - box.top) < 30 || body.scrollTop + body.clientHeight >= body.scrollHeight - 2,
  [az.getBoundingClientRect().top, box.top, body.scrollTop]);
// a letter still drills in
body.querySelector('.lib-letter:not(.lib-letter-all)').click();
await until(() => title() === 'A');
check('a letter still opens just that letter', title() === 'A' && !body.querySelector('.lib-az'));
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1240, 500])
def test_quick_search(tmp_path, width):
    _assert_all(_run(_render(tmp_path, test=QUICK), width, 900))


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_a_to_z_under_the_letters(tmp_path):
    _assert_all(_run(_render(tmp_path, test=AZ), 1240, 900))
