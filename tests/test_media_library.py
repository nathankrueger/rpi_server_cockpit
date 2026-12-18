"""
Library browser backend: utils/bluos_utils.py (browse / run_action /
artwork_url), utils/media_browse.py (signed links, page shape, search) and the
routes in routes/devices_api.py (/browse, /play, /browse_art).

The routes run against a fake BluOS player: a real http.server on loopback
that answers /Browse from canned XML (the shapes a real C 3050 on BluOS 4.18
returned: a menu, sections, an album with a page playURL and autoplay links,
a search menu of kinds, <category> groups, nextKey paging) and records every
other request, so a test can see exactly which path the player was asked for.
"""
import http.server
import threading
import urllib.parse

import pytest

from utils import bluos_utils, media_browse
from utils.bluos_utils import parse_browse
import xml.etree.ElementTree as ET

ALBUM_KEY = 'LocalMusic:MG/LocalMusic-Album?album=Kind+of+Blue&artist=Miles+Davis'
ALBUM_MENU = 'LocalMusic:CM/LocalMusic-Album?album=Kind+of+Blue&artist=Miles+Davis'
ADD_ALBUM = '/Add?playnow=1&service=LocalMusic&album=Kind+of+Blue&artist=Miles+Davis'
TRACK_FILE = '/Add?playnow=1&file=%2Fvar%2Fmnt%2Fmusic%2FKind+of+Blue%2F01.flac'
TRACK_AUTO = '/Add?service=LocalMusic&listindex=0&nextlist=1&where=last&cursor=last&playnow=1&album=Kind+of+Blue'
ART = '/Artwork?service=LocalMusic&album=Kind+of+Blue&artist=Miles+Davis'


def _xml(s):
    return s.replace('&', '&amp;').replace('"', '&quot;')


PAGES = {
    # the top menu: sources (folders) and inputs (play items)
    '': f'''<browse type="menu">
      <item browseKey="LocalMusic:" text="Library" type="link"/>
      <item playURL="{_xml('/Play?url=Capture%3Ahw%3A0')}" text="Optical" type="audio" inputType="spdif"/>
      <item browseKey="Tidal:" text="TIDAL" type="link"/>
      <item browseKey="RadioParadise:" text="Radio Paradise" type="link"/></browse>''',
    'LocalMusic:': '''<browse serviceName="Library" searchKey="LocalMusic:Search" type="menu">
      <item browseKey="LocalMusic:Albums" text="Albums" type="link"/>
      <item browseKey="LocalMusic:Artists" text="Artists" type="link"/></browse>''',
    'LocalMusic:Albums': f'''<browse serviceName="Library" searchKey="LocalMusic:Search" type="albums"
        nextKey="LocalMusic:Albums2">
      <item browseKey="{_xml(ALBUM_KEY)}" contextMenuKey="{_xml(ALBUM_MENU)}" playURL="{_xml(ADD_ALBUM)}"
        text="Kind of Blue" text2="Miles Davis" tracks="5" image="{_xml(ART)}" type="album"/></browse>''',
    ALBUM_KEY: f'''<browse serviceName="Library" searchKey="LocalMusic:Search" type="tracks" playURL="{_xml(ADD_ALBUM)}">
      <item playURL="{_xml(TRACK_FILE)}" autoplayURL="{_xml(TRACK_AUTO)}" text="1. So What" duration="563"
        image="{_xml(ART)}" type="track"/></browse>''',
    ALBUM_MENU: f'''<browse type="contextMenu">
      <item actionURL="/AddFavourite?album=Kind+of+Blue&amp;service=LocalMusic" text="Favourite" type="favourite-add"/>
      <item actionURL="{_xml(ADD_ALBUM.replace('playnow=1', 'playnow=-1') + '&where=next')}" text="Add next" type="addAll-next"/>
      <item actionURL="/SetPreset?id=1&amp;name=x" text="Add preset" type="preset"/></browse>''',
    'LocalMusic:Search': '''<browse serviceName="Library" searchKey="LocalMusic:Search" type="menu">
      <item browseKey="LocalMusic:Artist?expr=Q" text="Artists" type="link"/>
      <item browseKey="LocalMusic:Album?expr=Q" text="Albums" type="link"/>
      <item browseKey="LocalMusic:Song?expr=Q" text="Songs" type="link"/></browse>''',
    'LocalMusic:Artist?expr=Q': '<browse serviceName="Library" type="artists"></browse>',
    'LocalMusic:Album?expr=Q': f'''<browse serviceName="Library" type="albums">
      <item browseKey="{_xml(ALBUM_KEY)}" playURL="{_xml(ADD_ALBUM)}" text="Kind of Blue" type="album"/></browse>''',
    'LocalMusic:Song?expr=Q': f'''<browse serviceName="Library" type="tracks" nextKey="LocalMusic:Song?expr=Q&amp;start=50">
      <item playURL="{_xml(TRACK_FILE)}" text="So What" type="track"/></browse>''',
    'RadioParadise:': '''<browse serviceName="Radio Paradise" type="menu">
      <category text="MQA"><item playURL="/Play?url=RadioParadise%3A%2F0" text="Main Mix"
        image="https://img.radioparadise.com/0.jpg" type="audio"/></category>
      <category text="CD Quality"><item playURL="/Play?url=RadioParadise%3A%2F1" text="Mellow Mix" type="audio"/></category>
    </browse>''',
}


class _Player(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        self.server.requests.append(self.path)
        if parts.path == '/Browse':
            qs = dict(urllib.parse.parse_qsl(parts.query))
            key = qs.get('key', '')
            if self.server.down:
                return self._send(500, b'broken', 'text/plain')
            body = PAGES.get(key)
            if body is None:
                return self._send(404, b'', 'text/plain')
            return self._send(200, ('<?xml version="1.0"?>' + body).encode(), 'text/xml')
        if parts.path == '/Artwork':
            return self._send(200, b'\xff\xd8jpeg', self.server.art_type)
        if parts.path == '/Status':
            return self._send(200, b'<status><state>play</state><title1>So What</title1><volume>20</volume></status>', 'text/xml')
        if parts.path == '/Add' and 'fail=1' in parts.query:
            return self._send(200, b'<error>No such file</error>', 'text/xml')
        return self._send(200, b'<addsong length="5"/>', 'text/xml')

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def player():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Player)
    httpd.requests = []
    httpd.down = False
    httpd.art_type = 'image/jpeg'
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield httpd
    httpd.shutdown()


@pytest.fixture
def stereo(player, monkeypatch):
    """Two players on the fake (so a link can be tried on the wrong one) and a
    device whose type has no library."""
    import routes.devices_api as devices_api
    import app_state
    port = player.server_address[1]
    devices = {
        'stereo': {'id': 'stereo', 'type': 'bluos', 'host': '127.0.0.1', 'port': port, 'display_name': 'Stereo'},
        'den': {'id': 'den', 'type': 'bluos', 'host': '127.0.0.1', 'port': port},
        'cam': {'id': 'cam', 'type': 'camera', 'host': '127.0.0.1'},
    }
    monkeypatch.setattr(devices_api, 'get_device_config', devices.get)
    monkeypatch.setattr(devices_api, 'get_all_devices', lambda: list(devices.values()))
    for did in devices:
        monkeypatch.setitem(app_state.device_status_cache, did, {})
        monkeypatch.setitem(app_state.device_art_urls, did, None)
    return player


def _items(page):
    return [i for s in page['sections'] for i in s['items']]


def _plays(player):
    return [r for r in player.requests if not r.startswith(('/Browse', '/Status', '/Artwork'))]


# ------------------------------------------------------------------ parsing

def test_parse_browse_sections_categories_and_paging():
    page = parse_browse(ET.fromstring(PAGES['RadioParadise:']))
    assert [s['title'] for s in page['sections']] == ['MQA', 'CD Quality']
    assert page['sections'][0]['items'][0]['play_url'] == '/Play?url=RadioParadise%3A%2F0'
    page = parse_browse(ET.fromstring(PAGES['LocalMusic:Albums']))
    assert page['next_key'] == 'LocalMusic:Albums2' and page['search_key'] == 'LocalMusic:Search'
    album = page['sections'][0]['items'][0]
    assert (album['browse_key'], album['context_key'], album['play_url'], album['tracks']) == (ALBUM_KEY, ALBUM_MENU, ADD_ALBUM, 5)
    track = parse_browse(ET.fromstring(PAGES[ALBUM_KEY]))
    assert track['play_url'] == ADD_ALBUM
    assert track['sections'][0]['items'][0]['autoplay_url'] == TRACK_AUTO
    assert track['sections'][0]['items'][0]['duration'] == 563
    assert parse_browse(ET.fromstring('<browse type="tracks"></browse>'))['sections'] == []
    with pytest.raises(ValueError):
        parse_browse(ET.fromstring('<error>nope</error>'))


@pytest.mark.parametrize('url, ok', [
    ('/Add?playnow=1&file=x', True), ('/Play?url=Tidal%3A1', True), ('/Load?service=LocalMusic&name=x', True),
    ('/AddFavourite?album=x', True), ('/DeleteFavourite?albumid=1', True),
    ('/Volume?level=100', False), ('/SetPreset?id=1', False), ('/Reboot', False), ('/Addx', False),
    ('//evil.example/Add', False), ('http://evil.example/Add', False), ('Add?x', False), ('', False), (None, False),
])
def test_only_playback_paths_are_actions(url, ok):
    assert bluos_utils.is_action_path(url) is ok


def test_artwork_url_asks_the_player_for_a_thumbnail():
    assert bluos_utils.artwork_url(ART, 'p', 11000, 192) == f'http://p:11000{ART}&followRedirects=1&width=192'
    assert bluos_utils.artwork_url(ART, 'p', 11000) == f'http://p:11000{ART}&followRedirects=1'
    # someone else's image can't be resized by the player: left alone
    assert bluos_utils.artwork_url('https://img.example/a.jpg', 'p', 11000, 192) == 'https://img.example/a.jpg'
    assert bluos_utils.artwork_url('/images/LibraryIcon.png', 'p', 11000, 192) == \
        'http://p:11000/images/LibraryIcon.png?followRedirects=1'


# ------------------------------------------------------------------ signing

def test_tokens_are_bound_to_device_purpose_and_value():
    t = media_browse.sign('stereo', 'act', ADD_ALBUM)
    assert media_browse.verify('stereo', 'act', t) == ADD_ALBUM
    assert media_browse.verify('den', 'act', t) is None          # another player
    assert media_browse.verify('stereo', 'img', t) is None       # an image link isn't a play link
    mac = t.split(':', 1)[0]
    assert media_browse.verify('stereo', 'act', f'{mac}:/Volume?level=100') is None
    for junk in (None, '', 'nocolon', ':/Add', 'x' * 9000, 42):
        assert media_browse.verify('stereo', 'act', junk) is None


def test_client_page_signs_play_links_and_hides_disallowed_ones():
    raw = parse_browse(ET.fromstring(PAGES[ALBUM_KEY]))
    page = media_browse.client_page('stereo', raw, bluos_utils.is_action_path)
    track = page['sections'][0]['items'][0]
    # a track plays with its autoplay link: it, then the rest of the album
    assert media_browse.verify('stereo', 'act', track['play']) == TRACK_AUTO
    assert media_browse.verify('stereo', 'act', page['play']) == ADD_ALBUM
    assert track['image'].startswith('/api/device/stereo/browse_art?t=')
    menu = media_browse.client_page('stereo', parse_browse(ET.fromstring(PAGES[ALBUM_MENU])), bluos_utils.is_action_path)
    actions = {i['text']: i['action'] for i in _items(menu)}
    assert actions['Add preset'] is None and actions['Favourite'] and actions['Add next']


def test_search_expands_kinds_drops_empty_ones_and_marks_more():
    calls = []

    def browse(dev, key, query):
        calls.append((key, query))
        return parse_browse(ET.fromstring(PAGES[key]))
    lib = {'browse': browse, 'is_action': bluos_utils.is_action_path}
    page = media_browse.search('stereo', {}, lib, 'LocalMusic:Search', 'blue')
    assert calls[0] == ('LocalMusic:Search', 'blue')
    assert [(s['title'], s['type'], s['more']) for s in page['sections']] == [
        ('Albums', 'albums', None), ('Songs', 'tracks', 'LocalMusic:Song?expr=Q')]   # no artists matched
    assert page['type'] == 'search' and page['search_key'] == 'LocalMusic:Search'
    # more than per_section of a kind: cut, with "See all"
    page = media_browse.search('stereo', {}, lib, 'LocalMusic:Search', 'blue', per_section=0)
    assert all(s['items'] == [] and s['more'] for s in page['sections'])


def test_search_survives_one_kind_failing_but_not_all():
    def flaky(dev, key, query):
        if key.startswith('LocalMusic:Song'):
            raise OSError('timed out')
        return parse_browse(ET.fromstring(PAGES[key]))
    lib = {'browse': flaky, 'is_action': bluos_utils.is_action_path}
    page = media_browse.search('stereo', {}, lib, 'LocalMusic:Search', 'blue')
    assert [s['title'] for s in page['sections']] == ['Albums']

    def dead(dev, key, query):
        if query:
            return parse_browse(ET.fromstring(PAGES[key]))
        raise OSError('down')
    with pytest.raises(RuntimeError):
        media_browse.search('stereo', {}, {'browse': dead, 'is_action': bluos_utils.is_action_path},
                            'LocalMusic:Search', 'blue')


# ------------------------------------------------------------------- routes

def test_devices_list_says_which_have_a_library(client, stereo):
    devs = {d['id']: d for d in client.get('/api/devices').get_json()}
    assert devs['stereo']['library'] == {'home': 'LocalMusic:'}
    assert devs['cam']['library'] is None


def test_browse_route_pages_and_keeps_the_address_off_the_client(client, stereo):
    top = client.get('/api/device/stereo/browse')
    assert top.status_code == 200
    assert [(i['text'], bool(i['browse']), bool(i['play'])) for i in _items(top.get_json())] == [
        ('Library', True, False), ('Optical', False, True), ('TIDAL', True, False), ('Radio Paradise', True, False)]
    albums = client.get('/api/device/stereo/browse?key=' + urllib.parse.quote('LocalMusic:Albums'))
    body = albums.get_data(as_text=True)
    assert albums.get_json()['next'] == 'LocalMusic:Albums2'
    assert '127.0.0.1' not in body and str(stereo.server_address[1]) not in body
    assert ('/Browse?key=' + urllib.parse.quote_plus('LocalMusic:Albums')) in stereo.requests


def test_browse_route_validation(client, stereo):
    assert client.get('/api/device/nope/browse').status_code == 404
    assert client.get('/api/device/cam/browse').status_code == 400
    assert client.get('/api/device/stereo/browse?q=blue').status_code == 400          # search needs a source
    assert client.get('/api/device/stereo/browse?key=' + 'x' * 5000).status_code == 400
    assert client.get('/api/device/stereo/browse?key=k&q=' + 'q' * 201).status_code == 400
    missing = client.get('/api/device/stereo/browse?key=Nope:')
    assert missing.status_code == 502 and "didn't answer" in missing.get_json()['error']
    stereo.down = True
    assert client.get('/api/device/stereo/browse').status_code == 502


def test_search_route(client, stereo):
    r = client.get('/api/device/stereo/browse?key=LocalMusic%3ASearch&q=blue')
    assert r.status_code == 200
    assert [s['title'] for s in r.get_json()['sections']] == ['Albums', 'Songs']
    assert '/Browse?key=LocalMusic%3ASearch&q=blue' in stereo.requests


def test_play_follows_exactly_the_link_the_page_offered(client, stereo):
    page = client.get('/api/device/stereo/browse?key=' + urllib.parse.quote(ALBUM_KEY)).get_json()
    track = page['sections'][0]['items'][0]
    r = client.post('/api/device/stereo/play', json={'token': track['play']})
    assert r.status_code == 200 and r.get_json()['success'] is True
    assert r.get_json()['status']['title'] == 'So What'      # fresh status for the tile
    assert _plays(stereo) == [TRACK_AUTO]
    r = client.post('/api/device/stereo/play', json={'token': page['play']})
    assert r.status_code == 200 and _plays(stereo) == [TRACK_AUTO, ADD_ALBUM]


def test_play_refuses_forged_foreign_and_non_playback_links(client, stereo):
    page = client.get('/api/device/stereo/browse?key=' + urllib.parse.quote(ALBUM_KEY)).get_json()
    token = page['play']
    mac = token.split(':', 1)[0]
    for bad in [f'{mac}:/Volume?level=100', 'deadbeef:/Add?file=x', '/Add?file=x', None, 7]:
        r = client.post('/api/device/stereo/play', json={'token': bad})
        assert r.status_code == 403, bad
    # a link signed for the stereo isn't good on another player
    assert client.post('/api/device/den/play', json={'token': token}).status_code == 403
    # correctly signed, but not a playback path (defense in depth)
    vol = media_browse.sign('stereo', 'act', '/Volume?level=100')
    assert client.post('/api/device/stereo/play', json={'token': vol}).status_code == 400
    assert client.post('/api/device/stereo/play', data='nope', content_type='text/plain').status_code == 403
    assert _plays(stereo) == []


def test_play_reports_the_players_refusal(client, stereo):
    tok = media_browse.sign('stereo', 'act', '/Add?fail=1')
    r = client.post('/api/device/stereo/play', json={'token': tok})
    assert r.status_code == 502 and 'No such file' in r.get_json()['error']


def test_browse_art_fetches_only_listed_images_at_the_asked_size(client, stereo):
    page = client.get('/api/device/stereo/browse?key=LocalMusic%3AAlbums').get_json()
    img = _items(page)[0]['image']
    r = client.get(img + '&w=192')
    assert r.status_code == 200 and r.mimetype == 'image/jpeg' and r.data == b'\xff\xd8jpeg'
    assert 'max-age' in r.headers['Cache-Control'] and r.headers['X-Content-Type-Options'] == 'nosniff'
    assert stereo.requests[-1] == f'{ART}&followRedirects=1&width=192'
    client.get(img + '&w=99999')
    assert stereo.requests[-1].endswith('&width=1024')
    forged = '/api/device/stereo/browse_art?t=' + urllib.parse.quote('0' * 32 + ':/Artwork?x', safe='')
    assert client.get(forged).status_code == 404
    assert client.get(img.replace('/stereo/', '/den/')).status_code == 404
    stereo.art_type = 'text/html'
    assert client.get(img).status_code == 502
