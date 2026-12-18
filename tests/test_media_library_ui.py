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

// --- drill down: Albums -> A-Z -> A (cover grid) -> next page
rowNamed('Albums').click();
await until(() => body.querySelector('.lib-letter'));
check('A-Z sections as letters with counts, after an All button', texts('.lib-letter').join('|') === 'AllA–Z|A2|B1', texts('.lib-letter'));
body.querySelector('.lib-letter:not(.lib-letter-all)').click();
await until(() => body.querySelector('.lib-tile'));
check('albums as a cover grid', texts('.lib-tile-title').slice(0, 2).join(',') === 'Abbey Road,Aja', texts('.lib-tile-title'));
check('breadcrumb and Back', title() === 'A' && $('library-subtitle').textContent === 'Library › Albums' && !$('library-back').hidden,
  [title(), $('library-subtitle').textContent]);
const src = body.querySelector('.lib-tile img').getAttribute('src');
check('covers ask the server for a thumbnail size', /&w=(64|96|128|192|256|384|512)$/.test(src), src);
const moreBtn = body.querySelector('.lib-more button');
if (moreBtn) moreBtn.click();
await until(() => texts('.lib-tile-title').length === 3);
check('the next page is appended, then the button goes', texts('.lib-tile-title').join(',') === 'Abbey Road,Aja,Amused to Death'
  && !body.querySelector('.lib-more'), texts('.lib-tile-title'));

// --- play from a cover, posting exactly the page's link
body.querySelectorAll('.lib-tile')[1].querySelector('.lib-tile-play').click();
await until(() => plays().length === 1);
check('a cover\'s play button plays the album', plays()[0] === 'sig:/Add?album=Aja', plays());
await until(() => toastSaid(/Playing “Aja”/));
check('a toast says what is playing', toastSaid(/Playing “Aja”/));

// --- the album page
body.querySelector('.lib-grid').scrollIntoView();
body.scrollTop = 40;
const gridScroll = body.scrollTop;
body.querySelectorAll('.lib-tile-main')[1].click();
await until(() => body.querySelector('.lib-hero'));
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
check('Back shows the grid again at once, with the appended page and its scroll',
  title() === 'A' && texts('.lib-tile-title').length === 3 && body.scrollTop === gridScroll, [title(), body.scrollTop, gridScroll]);
$('library-back').click(); $('library-back').click();
check('...back to the root', title() === 'Library' && $('library-back').hidden);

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
  && Cockpit.isModalOpen('libraryModal'));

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
