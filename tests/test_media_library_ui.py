"""
The library browser (static/media-library.js) on the REAL dashboard template
in headless Chromium: Jinja render, real CSS/JS, `fetch` stubbed with canned
/browse pages (keyed by path + key + q, in the shape utils/media_browse.py
returns) and a fake socket.io (see CLAUDE.md, *Verifying the UI headless*).

Covers the tile's search button, sources (home first, inputs left out),
drilling down (letters → cover grid → album with its hero), paging, Back
keeping each page, search (debounced, grouped kinds with "See all", no
matches, Escape clears), play links posted exactly as the page gave them, the
⋯ sheet (play actions before Favourite, Escape closes it before the dialog),
a source without search, an error with Try again, the now-playing footer and
the command palette.
"""
import json
import pathlib
import re
import shutil

import jinja2
import pytest

from tests.test_sortable import HELPERS, _run, _assert_all

ROOT = pathlib.Path(__file__).resolve().parent.parent
STATIC = ROOT / 'static'
CHROMIUM = shutil.which('chromium') or shutil.which('chromium-browser')

ART = '/api/device/stereo/browse_art?t=sig%3A%2FArtwork'


def item(text, **kw):
    base = {'text': text, 'text2': None, 'type': 'link', 'browse': None, 'menu': None, 'play': None,
            'action': None, 'image': None, 'duration': None, 'tracks': None}
    base.update(kw)
    return base


def page(items=None, sections=None, **kw):
    base = {'type': 'menu', 'service': None, 'search_key': None, 'next': None, 'play': None,
            'sections': sections if sections is not None else [{'title': None, 'items': items or []}]}
    base.update(kw)
    return base


def album(name, artist, key):
    return item(name, text2=artist, type='album', browse=key, menu=key + ':menu', play=f'sig:/Add?album={name}',
                image=f'{ART}{name}')


AJA = album('Aja', 'Steely Dan', 'LM:aja')
LIB = dict(service='Library', search_key='LocalMusic:Search')
B = '/api/device/stereo/browse'

FIX = {
    f'{B}||': page([item('Playlists', browse='BluOS:'), item('Optical', type='audio', play='sig:/Play?url=optical'),
                    item('Library', browse='LocalMusic:'), item('TIDAL', browse='Tidal:'),
                    item('Radio Paradise', browse='RadioParadise:')]),
    f'{B}|LocalMusic:|': page([item('Albums', browse='LM:Albums'), item('Artists', browse='LM:Artists')], **LIB),
    f'{B}|LM:Albums|': page([item('A', type='section', text2='2', browse='LM:A'),
                             item('B', type='section', text2='1', browse='LM:B')], type='sections', **LIB),
    f'{B}|LM:A|': page([album('Abbey Road', 'The Beatles', 'LM:abbey'), AJA], type='albums', next='LM:A2', **LIB),
    f'{B}|LM:A2|': page([album('Amused to Death', 'Roger Waters', 'LM:amused')], type='albums', **LIB),
    f'{B}|LM:B|': page([album('Bitches Brew', 'Miles Davis', 'LM:bitches')], type='albums', **LIB),
    f'{B}|LM:aja|': page([item('1. Black Cow', type='track', duration=310, play='sig:/Add?auto=aja0', image=f'{ART}Aja',
                               menu='LM:cow:menu'),
                          item('2. Aja', type='track', duration=477, play='sig:/Add?auto=aja1', image=f'{ART}Aja')],
                         type='tracks', play='sig:/Add?album=Aja', **LIB),
    f'{B}|LM:aja:menu|': page([item('Favourite', type='favourite-add', action='sig:/AddFavourite?aja'),
                               item('Play now', type='add-now', action='sig:/Add?now=aja'),
                               item('Add next', type='addAll-next', action='sig:/Add?next=aja'),
                               item('Play all', type='addAll-last', action='sig:/Add?all=aja'),
                               item('Add preset', type='preset')], type='contextMenu'),
    f'{B}|LocalMusic:Search|aja': page(sections=[
        {'title': 'Albums', 'type': 'albums', 'more': None, 'items': [AJA]},
        {'title': 'Songs', 'type': 'tracks', 'more': 'LM:Songs?aja', 'items': [
            item('Aja', type='track', text2='Steely Dan • Aja', duration=477, play='sig:/Add?auto=s0', image=f'{ART}Aja'),
            item('Peg', type='track', text2='Steely Dan • Aja', duration=237, play='sig:/Add?auto=s1', image=f'{ART}Peg')]},
    ], type='search', **LIB),
    f'{B}|LM:Songs?aja|': page([item('Aja', type='track', play='sig:/Add?auto=s0')], type='tracks', **LIB),
    f'{B}|LocalMusic:Search|zzz': page(sections=[], type='search', **LIB),
    f'{B}|Tidal:|': page([item('New', browse='Tidal:New')], service='TIDAL', search_key='Tidal:Search'),
    f'{B}|RadioParadise:|': page(sections=[{'title': 'MQA', 'items': [
        item('Main Mix', type='audio', play='sig:/Play?rp0', image='/api/device/stereo/browse_art?t=rp')]}],
        service='Radio Paradise'),
    f'{B}|BluOS:|': {'__status': 502, 'error': "The player didn't answer: boom"},
    '/api/devices||': [{'id': 'stereo', 'type': 'bluos', 'display_name': 'Living Room Stereo', 'group': None,
                        'volume_max': 60, 'volume_max_step': 2, 'volume_tick_ms': 250,
                        'library': {'home': 'LocalMusic:'}}],
    '/api/devices/status||': {'stereo': {'online': True, 'playing': False, 'state': 'pause', 'title': 'So What',
                                         'artist': 'Miles Davis', 'album': 'Kind of Blue', 'volume': 20, 'secs': 10,
                                         'totlen': 563, 'can_seek': True, 'image': None}},
    '/api/services||': [], '/api/status||': {'internet': True}, '/api/automations||': {'automations': []},
    '/api/remote_machines||': [], '/api/server_config||': {},
    '/api/system||': {'hostname': 't', 'cpu_percent': 1, 'cpu_per_core': [1], 'ram_percent': 1, 'ram_used_gb': 1,
                      'ram_total_gb': 2, 'disk_percent': 1, 'disk_free_gb': 1, 'disk_total_gb': 2, 'disk_mount': '/',
                      'network_interface': 'eth0', 'upload_mbps': '0', 'download_mbps': '0', 'ip_address': '10.0.0.2',
                      'uptime': '1d', 'uname': '6', 'cpu_temp': 40, 'top_cpu_processes': []},
    '/api/ui_state||': {'revision': 0, 'values': {}, 'updated': {}},
}

STUB = """
<script>
(function () {
  window.__FIX = %(fix)s;
  window.__posts = [];
  window.__gets = [];
  function reply(status, body) {
    return new Promise(r => setTimeout(() => r({ok: status < 400, status: status,
      json: () => Promise.resolve(body), text: () => Promise.resolve(JSON.stringify(body))}), 20));
  }
  window.fetch = function (url, opts) {
    const u = new URL(String(url), location.href);
    const path = u.pathname.replace(/^.*?(?=\\/api\\/)/, '');
    if (opts && opts.method === 'POST') {
      const body = opts.body ? JSON.parse(opts.body) : null;
      window.__posts.push({path: path, body: body});
      if (path.endsWith('/play')) return reply(200, {success: true, status: {online: true, playing: true, title: 'Black Cow',
        artist: 'Steely Dan', album: 'Aja', image: null}});
      return reply(200, {success: true});
    }
    const key = path + '|' + (u.searchParams.get('key') || '') + '|' + (u.searchParams.get('q') || '');
    window.__gets.push(key);
    const fix = window.__FIX[key];
    if (fix === undefined) return Promise.reject(new TypeError('offline harness: ' + key));
    if (fix && fix.__status) return reply(fix.__status, fix);
    return reply(200, fix);
  };
  const handlers = {};
  const fake = {connected: true, disconnected: false,
    on(ev, fn) { (handlers[ev] = handlers[ev] || []).push(fn); return fake; },
    emit() { return fake; }, connect() { return fake; }};
  window.io = function () { return fake; };
  window.__emit = (ev, data) => (handlers[ev] || []).forEach(fn => fn(JSON.parse(JSON.stringify(data))));
})();
</script>
"""

TEST = r"""
const $ = id => document.getElementById(id);
const body = $('library-body');
const until = async (fn, ms = 4000) => { for (let t = 0; t < ms; t += 20) { if (fn()) return true; await wait(20); } return false; };
const texts = sel => Array.from(body.querySelectorAll(sel)).map(e => e.textContent.trim());
const rowNamed = name => Array.from(body.querySelectorAll('.lib-row-main')).find(b => b.querySelector('.lib-title').textContent === name);
const plays = () => window.__posts.filter(p => p.path === '/api/device/stereo/play').map(p => p.body.token);
const toastSaid = re => Array.from(document.querySelectorAll('.toast-text')).some(t => re.test(t.textContent));
const title = () => $('library-title').textContent;
const esc = el => el.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true, cancelable: true}));

await until(() => $('device-stereo-library'));
check('the player tile has a library (search) button', !!$('device-stereo-library'));
$('device-stereo-library').click();
check('it opens the library dialog', Cockpit.isModalOpen('libraryModal'));
await until(() => body.querySelector('.lib-row'));
check('opens on the Library', texts('.lib-title').join(',') === 'Albums,Artists' && title() === 'Library', texts('.lib-title'));
const chips = () => Array.from(document.querySelectorAll('#library-sources .lib-source'));
check('sources are the player\'s folders, home first, inputs left out',
  chips().map(c => c.textContent).join(',') === 'Library,Playlists,TIDAL,Radio Paradise'
  && chips()[0].getAttribute('aria-pressed') === 'true', chips().map(c => c.textContent));
check('the search field names the source', $('library-search').placeholder === 'Search Library');
check('at the root: the player\'s name, no Back', $('library-subtitle').textContent === 'Living Room Stereo' && $('library-back').hidden);

// --- drill down: Albums -> the letter bar -> A (a filter: cover grid) -> next page
rowNamed('Albums').click();
const bar = $('library-azbar');
const letterBtns = () => Array.from(bar.querySelectorAll('.lib-letter'));
const pressed = () => letterBtns().filter(b => b.getAttribute('aria-pressed') === 'true').map(b => b.querySelector('span').textContent);
// what's on screen: the shown filter's list (others keep theirs, hidden)
const shown = sel => Array.from(body.querySelectorAll(sel)).filter(e => !e.closest('[hidden]'));
const shownTexts = sel => shown(sel).map(e => e.textContent.trim());
await until(() => !bar.hidden && bar.querySelector('.lib-letter'));
check('A-Z sections as a bar of letters with counts, led by All', letterBtns().map(b => b.textContent).join('|') === 'All|A2|B1',
  letterBtns().map(b => b.textContent));
check('the bar is dialog chrome, above the list', !body.contains(bar) && bar.getBoundingClientRect().bottom <= body.getBoundingClientRect().top + 1);
check('All is chosen first', pressed().join() === 'All', pressed());
check('Back is named for where it goes', title() === 'Albums' && !$('library-back').hidden && $('library-icon').hidden
  && $('library-back').textContent === 'Library' && $('library-back').getAttribute('aria-label') === 'Back to Library',
  [title(), $('library-back').textContent]);
letterBtns()[1].click();
check('a letter is a filter: chosen, and not a level', pressed().join() === 'A' && title() === 'Albums' && !bar.hidden);
await until(() => shown('.lib-tile').length);
check('albums as a cover grid', shownTexts('.lib-tile-title').slice(0, 2).join(',') === 'Abbey Road,Aja', shownTexts('.lib-tile-title'));
check('one letter has no letter heading', !shown('.lib-az-head').length);
const src = shown('.lib-tile img')[0].getAttribute('src');
check('covers ask the server for a thumbnail size', /&w=(64|96|128|192|256|384|512)$/.test(src), src);
const moreBtn = shown('.lib-more button')[0];
if (moreBtn) moreBtn.click();
await until(() => shownTexts('.lib-tile-title').length === 3);
check('the next page is appended, then the button goes', shownTexts('.lib-tile-title').join(',') === 'Abbey Road,Aja,Amused to Death'
  && !shown('.lib-more').length, shownTexts('.lib-tile-title'));
letterBtns()[2].click();
await until(() => shownTexts('.lib-tile-title').join() === 'Bitches Brew');
check('another letter shows its own', pressed().join() === 'B' && shownTexts('.lib-tile-title').join() === 'Bitches Brew');
const asked = k => window.__gets.filter(g => g.endsWith(k)).length;
const aBefore = asked('|LM:A|');
letterBtns()[1].click();
check('back to a letter: its list as it was, asked for nothing', pressed().join() === 'A'
  && shownTexts('.lib-tile-title').length === 3 && asked('|LM:A|') === aBefore);

// --- play from a cover, posting exactly the page's link
shown('.lib-tile')[1].querySelector('.lib-tile-play').click();
await until(() => plays().length === 1);
check('a cover\'s play button plays the album', plays()[0] === 'sig:/Add?album=Aja', plays());
await until(() => toastSaid(/Playing “Aja”/));
check('a toast says what is playing', toastSaid(/Playing “Aja”/));

// --- the album page
shown('.lib-grid')[0].scrollIntoView();
body.scrollTop = 40;
const gridScroll = body.scrollTop;
shown('.lib-tile-main')[1].click();
await until(() => body.querySelector('.lib-hero'));
check('a level down: Back names the page it came from, the crumbs the ones above', title() === 'Aja'
  && $('library-back').textContent === 'Albums' && $('library-subtitle').textContent === 'Library › Albums' && bar.hidden,
  [title(), $('library-back').textContent, $('library-subtitle').textContent]);
const heroSub = body.querySelector('.lib-hero-sub').textContent.replace(/\u00a0/g, ' ');
check('album page: hero with title, artist, tracks and length', body.querySelector('.lib-hero-title').textContent === 'Aja'
  && heroSub === 'Steely Dan · 2 tracks · 13 min', heroSub);
check('tracks that share the album cover show no thumbnails, but their length',
  !body.querySelector('.lib-row .lib-thumb') && texts('.lib-dur').join(',') === '5:10,7:57', texts('.lib-dur'));
rowNamed('1. Black Cow').click();
await until(() => plays().length === 2);
check('tapping a track plays it (its autoplay link: it, then the rest)', plays()[1] === 'sig:/Add?auto=aja0', plays());
body.querySelector('.lib-hero-actions .btn-primary').click();
await until(() => plays().length === 3);
check('the hero\'s Play plays the whole album', plays()[2] === 'sig:/Add?album=Aja', plays());

// --- the ⋯ sheet
body.querySelector('.lib-hero-actions .btn:not(.btn-primary)').click();
await until(() => document.querySelector('.lib-sheet-item'));
const actions = Array.from(document.querySelectorAll('.lib-sheet-item')).map(b => b.textContent);
check('the menu lists playback first, Favourite last, and leaves out what it can\'t do',
  actions.join(',') === 'Play now,Add next,Play all,Favourite', actions);
esc(document.activeElement);
check('Escape closes the menu, not the dialog', !document.querySelector('.lib-sheet.is-open') && Cockpit.isModalOpen('libraryModal'));
body.querySelector('.lib-hero-actions .btn:not(.btn-primary)').click();
await until(() => document.querySelector('.lib-sheet-item'));
Array.from(document.querySelectorAll('.lib-sheet-item')).find(b => b.textContent === 'Add next').click();
await until(() => plays().length === 4);
check('a menu action posts its own link', plays()[3] === 'sig:/Add?next=aja', plays());
await until(() => toastSaid(/“Aja” plays next/));
check('and says what it did', toastSaid(/“Aja” plays next/));
body.querySelector('.lib-hero-actions .btn:not(.btn-primary)').click();
await until(() => document.querySelector('.lib-sheet-item'));
Array.from(document.querySelectorAll('.lib-sheet-item')).find(b => b.textContent === 'Play all').click();
await until(() => toastSaid(/^Playing “Aja”/) && plays().length === 5);
check('the toast goes by the action\'s words ("Play all" is an add-last type)', plays()[4] === 'sig:/Add?all=aja'
  && !toastSaid(/Added “Aja” to the queue/), plays());

// --- Back keeps each page as it was
$('library-back').click();
check('Back shows the grid again at once, with its filter, the appended page and its scroll',
  title() === 'Albums' && pressed().join() === 'A' && !bar.hidden && shownTexts('.lib-tile-title').length === 3
  && body.scrollTop === gridScroll, [title(), pressed(), body.scrollTop, gridScroll]);
$('library-back').click();
check('...back to the root', title() === 'Library' && $('library-back').hidden && !$('library-icon').hidden && bar.hidden);

// --- a crumb goes straight to its level; Backspace is Back
rowNamed('Albums').click();
await until(() => !bar.hidden);
letterBtns()[1].click();
await until(() => shown('.lib-tile-main').length > 1);
shown('.lib-tile-main')[1].click();
await until(() => body.querySelector('.lib-hero'));
Array.from($('library-subtitle').querySelectorAll('.lib-crumb')).find(c => c.textContent === 'Library').click();
check('the Library crumb goes straight to the Library', title() === 'Library');
rowNamed('Albums').click();
await until(() => !bar.hidden);
$('libraryModal').querySelector('.modal-content').dispatchEvent(new KeyboardEvent('keydown', {key: 'Backspace', bubbles: true, cancelable: true}));
check('Backspace goes back a level', title() === 'Library');

// --- search: debounced, grouped, See all, clearing goes back
const input = $('library-search');
input.value = 'aj'; input.dispatchEvent(new Event('input'));
input.value = 'aja'; input.dispatchEvent(new Event('input'));
await until(() => body.querySelector('.lib-section-title'));
check('search shows each kind that matched', texts('.lib-section-title').join(',') === 'Albums,Songs', texts('.lib-section-title'));
check('typing is debounced into one search', window.__gets.filter(k => k.includes('|LocalMusic:Search|')).length === 1,
  window.__gets.filter(k => k.includes('Search')));
check('songs from different albums show their covers', body.querySelectorAll('.lib-list .lib-thumb').length === 2);
check('the title is the query', title() === '“aja”');
$('library-search-form').requestSubmit();
await wait(100);
check('Search for the same query doesn\'t fetch it again', window.__gets.filter(k => k.includes('|LocalMusic:Search|')).length === 1);
const seeAll = body.querySelectorAll('.lib-see-all');
check('"See all" only on a kind with more', seeAll.length === 1 && seeAll[0].closest('.lib-section').querySelector('.lib-section-title').textContent === 'Songs');
seeAll[0].click();
await until(() => title() === 'Songs');
check('See all opens the whole kind', title() === 'Songs' && $('library-subtitle').textContent.endsWith('“aja”'));
$('library-back').click();
input.value = ''; input.dispatchEvent(new Event('input'));
check('clearing the search goes back to where it started', title() === 'Library');
input.value = 'zzz';
$('library-search-form').requestSubmit();
await until(() => body.querySelector('.empty-title'));
check('no matches says so', body.querySelector('.empty-title').textContent === 'No matches for “zzz”');
input.focus();
esc(input);
check('Escape in the field clears the search and keeps the dialog', input.value === '' && title() === 'Library'
  && Cockpit.isModalOpen('libraryModal'), [input.value, title(), Cockpit.isModalOpen('libraryModal')]);
await wait(200);
check('...after history catches up too', title() === 'Library' && Cockpit.isModalOpen('libraryModal'), [title(), Cockpit.isModalOpen('libraryModal')]);
input.value = 'zzz';
$('library-search-form').requestSubmit();
await until(() => title() === '“zzz”' && body.querySelector('.empty-title'));
const x = input.parentElement.querySelector('.lib-clear');
check('the browser\'s field has the round × too', !!x && getComputedStyle(x).visibility === 'visible');
x.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true, cancelable: true}));
x.click();
check('pressing it clears the search and goes back', input.value === '' && title() === 'Library' && Cockpit.isModalOpen('libraryModal'),
  [input.value, title()]);

// --- other sources
chips().find(c => c.textContent === 'TIDAL').click();
await until(() => title() === 'TIDAL' && body.querySelector('.lib-row'));
check('a source chip switches source, and search follows it', $('library-search').placeholder === 'Search TIDAL'
  && chips().find(c => c.textContent === 'TIDAL').getAttribute('aria-pressed') === 'true');
chips().find(c => c.textContent === 'Radio Paradise').click();
await until(() => body.querySelector('.lib-section-title'));
check('a source without search disables the field', input.disabled && input.placeholder === 'Radio Paradise has no search');
check('category groups get their title', texts('.lib-section-title').join(',') === 'MQA');
rowNamed('Main Mix').click();
await until(() => plays().length === 6);
check('a station plays on tap', plays()[5] === 'sig:/Play?rp0');
chips().find(c => c.textContent === 'Playlists').click();
await until(() => body.querySelector('.lib-error'));
check('a page that fails says so, with the reason', /boom/.test(body.querySelector('.lib-error').textContent));
window.__FIX['/api/device/stereo/browse|BluOS:|'] = {type: 'playlists', service: 'BluOS', search_key: null, next: null, play: null, sections: []};
body.querySelector('.lib-error button').click();
await until(() => body.querySelector('.empty-title'));
check('Try again loads it', body.querySelector('.empty-title').textContent === 'Nothing here');

// --- now playing footer follows the player
check('the footer starts from the tile\'s status', $('library-now-title').textContent === 'Black Cow');
window.__emit('device_status', {stereo: {online: true, playing: true, state: 'play', title: 'Peg', artist: 'Steely Dan',
  album: 'Aja', volume: 20, secs: 5, totlen: 237, can_seek: true, image: null}});
check('device_status updates the footer', $('library-now-title').textContent === 'Peg'
  && $('library-now-sub').textContent === 'Steely Dan — Aja' && $('library-now-play').getAttribute('aria-label') === 'Pause');
$('library-now-play').click();
await until(() => window.__posts.some(p => p.path === '/api/device/stereo/command'));
const cmd = window.__posts.find(p => p.path === '/api/device/stereo/command');
check('its button pauses the player, like the tile\'s', cmd && cmd.body.action === 'pause'
  && $('library-now-play').getAttribute('aria-label') === 'Play', cmd);

// --- closing and reopening keeps the place
Cockpit.closeModal('libraryModal');
$('device-stereo-library').click();
check('reopening keeps the place', Cockpit.isModalOpen('libraryModal') && title() === 'Playlists');
esc(document);
check('Escape closes the dialog', !Cockpit.isModalOpen('libraryModal'));

// --- command palette
Cockpit.openPalette();
const pin = document.querySelector('.palette-input');
pin.value = 'search living library';
pin.dispatchEvent(new Event('input'));
const cmdTitles = Array.from(document.querySelectorAll('.palette-item .palette-title')).map(e => e.textContent);
check('the palette offers "Search … library"', cmdTitles.includes('Search Living Room Stereo library'), cmdTitles);
"""


def _render(tmp_path, test=TEST, head=''):
    """index.html with the stubbed fetch/socket, `head` scripts and `test` run after load."""
    env = jinja2.Environment(loader=jinja2.FileSystemLoader(str(ROOT / 'templates')))
    html = env.get_template('index.html').render(
        versioned_static=lambda f: (STATIC / f).as_uri(),
        url_for=lambda *a, **k: (STATIC / k.get('filename', '')).as_uri(),
        server_hostname='testhost',
        boot=None,
    )
    html = re.sub(r'<script[^>]*socket\.io\.min\.js[^>]*></script>', '', html)
    html = html.replace('<head>', '<head>' + STUB % {'fix': json.dumps(FIX)} + HELPERS + head, 1)
    html = html.replace('</body>', '<script>window.addEventListener("load", () => setTimeout(async () => {\n'
                                   f'try {{ {test} }} catch (e) {{ check("exception", false, String(e && e.stack || e)); }}\n'
                                   'finish(); }, 600));</script></body>', 1)
    page = tmp_path / 'index.html'
    page.write_text(html)
    return page


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
@pytest.mark.parametrize('width', [1240, 500])
def test_library_browser(tmp_path, width):
    _assert_all(_run(_render(tmp_path), width, 900))


HISTORY = r"""
const $ = id => document.getElementById(id);
const body = $('library-body');
const until = async (fn, ms = 4000) => { for (let t = 0; t < ms; t += 20) { if (fn()) return true; await wait(20); } return false; };
const title = () => $('library-title').textContent;
const rowNamed = name => Array.from(body.querySelectorAll('.lib-row-main')).find(b => b.querySelector('.lib-title').textContent === name);
const shown = sel => Array.from(body.querySelectorAll(sel)).filter(e => !e.closest('[hidden]'));
const H = window.history;   // dashboard.js has a global `history` of its own
const lvl = () => (H.state && H.state.cockpitLibrary) || 0;
const goBack = async (want) => { H.back(); return until(want, 1000); };

await until(() => $('device-stereo-library'));
const start = H.length;
$('device-stereo-library').click();
await until(() => rowNamed('Albums'));
check('opening adds a level to history', lvl() === 1 && H.length === start + 1, [lvl(), H.length - start]);
rowNamed('Albums').click();
await until(() => !$('library-azbar').hidden);
$('library-azbar').querySelectorAll('.lib-letter')[1].click();
await until(() => shown('.lib-tile-main').length > 1);
check('a letter is a filter: no history entry', lvl() === 2, lvl());
shown('.lib-tile-main')[1].click();
await until(() => body.querySelector('.lib-hero'));
check('each level is an entry', lvl() === 3 && title() === 'Aja', [lvl(), title()]);
const hero = body.querySelector('.lib-hero');

check('the browser\'s Back goes up a level', await goBack(() => title() === 'Albums') && lvl() === 2
  && $('library-azbar').querySelector('[aria-pressed="true"] span').textContent === 'A', [title(), lvl()]);
check('...and its Forward comes back to the same page, as it was', await (async () => { H.forward(); return until(() => title() === 'Aja', 1000); })()
  && body.querySelector('.lib-hero') === hero && lvl() === 3);
check('Back, Back: the Library', await goBack(() => title() === 'Albums') && await goBack(() => title() === 'Library') && lvl() === 1);
check('Back at the top level closes the dialog', await goBack(() => !Cockpit.isModalOpen('libraryModal')) && lvl() === 0);
check('and the page is where it was', H.length === start + 3 && Cockpit.isModalOpen('libraryModal') === false);

// The dialog's own Back moves the page at once and history with it; its popstate is expected, not acted on
$('device-stereo-library').click();
check('reopening keeps the place and its level', title() === 'Library' && lvl() === 1);
rowNamed('Albums').click();
await until(() => !$('library-azbar').hidden);
shown('.lib-tile-main')[0] || $('library-azbar').querySelectorAll('.lib-letter')[1].click();
await until(() => shown('.lib-tile-main').length > 1);
shown('.lib-tile-main')[1].click();
await until(() => body.querySelector('.lib-hero'));
check('three levels', lvl() === 3);
$('library-back').click(); $('library-back').click();
check('two clicks on Back: two levels, at once', title() === 'Library');
await wait(200);
check('history followed, and nothing went Forward on its own', title() === 'Library' && lvl() === 1 && Cockpit.isModalOpen('libraryModal'),
  [title(), lvl()]);

// Closing with the X (or Escape) takes the dialog's levels off history
rowNamed('Albums').click();
await until(() => !$('library-azbar').hidden);
check('a level again', lvl() === 2);
document.querySelector('#libraryModal .modal-close').click();
await until(() => lvl() === 0, 1000);
check('closing takes its levels off history', !Cockpit.isModalOpen('libraryModal') && lvl() === 0, lvl());
await wait(200);
check('...and that doesn\'t reopen or close anything', !Cockpit.isModalOpen('libraryModal'));

// Opened at a song from the tile's search: home › search › album, three levels
$('device-stereo-library').click();
check('reopened at its place', title() === 'Albums' && lvl() === 2, [title(), lvl()]);
"""


@pytest.mark.skipif(CHROMIUM is None, reason='chromium not installed')
def test_browser_back_goes_up_a_level(tmp_path):
    """Each level of the browser is a history entry: the browser's own Back
    (a trackpad swipe, a mouse's back button, ⌘[, Android's back) goes up a
    level and past the top closes the dialog; Forward comes back; the dialog's
    own Back and its X keep history in step."""
    _assert_all(_run(_render(tmp_path, test=HISTORY), 1240, 900))
