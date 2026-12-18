"""
The library index behind the tile's search field (utils/media_index.py) and
its route, GET /api/device/<id>/suggest.

A fake BluOS player on loopback serves the Library the way the real one does
(a menu of lists; Artists / Albums / Songs / Composers as A-Z `sections`
pages; each letter a page whose key carries `limit=50`, paged with nextKey),
so the crawl, the change check and the player-search fallback run against
real HTTP. The ranking and the big-O claims are checked on the index itself,
the latter on 100k synthetic titles against a plain scan.
"""
import http.server
import random
import re
import statistics
import threading
import time
import urllib.parse

import pytest

from utils import device_types, media_browse, media_index
from utils.media_index import LibraryIndex, Entry, normalize


def _xml(s):
    return (s or '').replace('&', '&amp;').replace('"', '&quot;').replace('<', '&lt;')


ARTISTS = ['Miles Davis', 'Steely Dan', 'The Beatles', 'Beyoncé', 'Aja Tribute Band']
ALBUMS = [('Kind of Blue', 'Miles Davis'), ('Aja', 'Steely Dan'), ('Abbey Road', 'The Beatles'),
          ('Aja', 'Aja Tribute Band'), ('Lemonade', 'Beyoncé')]
SONGS = [('So What', 'Miles Davis', 'Kind of Blue'), ('Black Cow', 'Steely Dan', 'Aja'),
         ('Aja', 'Steely Dan', 'Aja'), ('Peg', 'Steely Dan', 'Aja'), ('Something', 'The Beatles', 'Abbey Road'),
         ('Sorry', 'Beyoncé', 'Lemonade'), ('Unknown Song', 'Nobody', 'Missing Album'),
         ('Aja', 'Aja Tribute Band', 'Aja'), ('Blue in Green', 'Miles Davis', 'Kind of Blue'),
         ('Be Kind To Yourself', 'Nina Q', 'Other Album')]
COMPOSERS = ['Walter Becker']


def _q(s):
    return urllib.parse.quote_plus(s)


def _library(songs):
    """{kind: [(sort letter, item attrs)]} the way the player lists them."""
    out = {'Artist': [], 'Album': [], 'Song': [], 'Composer': []}
    for a in ARTISTS:
        out['Artist'].append({'text': a, 'type': 'artist', 'browseKey': f'LocalMusic:MG/LocalMusic-Artist?artist={_q(a)}',
                              'contextMenuKey': f'LocalMusic:CM/LocalMusic-Artist?artist={_q(a)}'})
    for title, artist in ALBUMS:
        q = f'album={_q(title)}&artist={_q(artist)}'
        out['Album'].append({'text': title, 'text2': artist, 'type': 'album',
                             'browseKey': f'LocalMusic:MG/LocalMusic-Album?{q}',
                             'contextMenuKey': f'LocalMusic:CM/LocalMusic-Album?{q}',
                             'playURL': f'/Add?playnow=1&service=LocalMusic&{q}',
                             'image': f'/Artwork?service=LocalMusic&{q}', 'tracks': '9'})
    for title, artist, album in songs:
        f = _q(f'/var/mnt/music/{artist}/{album}/{title}.flac')
        out['Song'].append({'text': title, 'text2': f'{artist} • {album}', 'type': 'track',
                            'playURL': f'/Add?playnow=1&file={f}',
                            'contextMenuKey': f'LocalMusic:CM/LocalMusic-Song?file={f}',
                            'image': f'/Artwork?service=LocalMusic&artist={_q(artist)}&album={_q(album)}'})
    for c in COMPOSERS:
        out['Composer'].append({'text': c, 'type': 'composer', 'browseKey': f'LocalMusic:MG/LocalMusic-Composer?composer={_q(c)}'})
    for kind in out:
        out[kind].sort(key=lambda it: it['text'].lower())
    return out


def _letter(text):
    c = text[:1].upper()
    return c if c.isalpha() else '#'


def _item_xml(attrs):
    return '<item ' + ' '.join(f'{k}="{_xml(str(v))}"' for k, v in attrs.items()) + '/>'


SEC_RE = re.compile(r'^LocalMusic:S:(\w+)/x&(?:limit=(\d+)|start=(\d+)&end=(\d+))&section=(.+)$')


class _Player(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        parts = urllib.parse.urlsplit(self.path)
        srv = self.server
        srv.requests.append(self.path)
        if parts.path != '/Browse':
            return self._send(200, '<addsong/>')
        if srv.down:
            return self._send(500, 'broken')
        qs = dict(urllib.parse.parse_qsl(parts.query))
        key, q = qs.get('key', ''), qs.get('q')
        lib = _library(srv.songs)
        head = '<browse serviceName="Library" searchKey="LocalMusic:Search"'
        if key == 'LocalMusic:':
            return self._send(200, head + ' type="menu">' + ''.join(
                f'<item browseKey="LocalMusic:bySection:{k}/x" text="{k}s" type="link"/>' for k in lib)
                + '<item browseKey="LocalMusic:GG/Genres" text="Genres" type="link"/></browse>')
        if key == 'LocalMusic:GG/Genres':
            return self._send(200, head + ' type="genres"><item browseKey="LocalMusic:G/Jazz" text="Jazz" type="genre"/></browse>')
        m = re.match(r'^LocalMusic:bySection:(\w+)/x$', key)
        if m:
            items = lib[m.group(1)]
            letters = sorted({_letter(i['text']) for i in items})
            return self._send(200, head + ' type="sections">' + ''.join(
                f'<item browseKey="{_xml(f"LocalMusic:S:{m.group(1)}/x&limit=50&section={L}")}" text="{L}" '
                f'text2="{sum(1 for i in items if _letter(i["text"]) == L)}" type="section"/>' for L in letters) + '</browse>')
        m = SEC_RE.match(key)
        if m:
            kind, limit, start, end, letter = m.groups()
            if srv.gate is not None:
                srv.gate.wait(10)
            items = [i for i in lib[kind] if _letter(i['text']) == letter]
            start = int(start or 0)
            size = min(int(limit) if limit else int(end) - start + 1, srv.max_page)
            page = items[start:start + size]
            nxt = ''
            if start + size < len(items):
                nk = f'LocalMusic:S:{kind}/x&start={start + size}&end={start + 2 * size - 1}&section={letter}'
                nxt = f' nextKey="{_xml(nk)}"'
            return self._send(200, head + f' type="{kind.lower()}s"{nxt}>' + ''.join(_item_xml(i) for i in page) + '</browse>')
        if key == 'LocalMusic:Search' and q:
            return self._send(200, head + ' type="menu"><item browseKey="LocalMusic:SongSearch?q=' + _xml(_q(q))
                              + '" text="Songs" type="link"/></browse>')
        if key.startswith('LocalMusic:SongSearch?q='):
            q = urllib.parse.unquote_plus(key.split('=', 1)[1]).lower()
            found = [i for i in lib['Song'] if q in i['text'].lower()]
            return self._send(200, head + ' type="tracks">' + ''.join(_item_xml(i) for i in found) + '</browse>')
        return self._send(404, '')

    def _send(self, code, body):
        data = ('<?xml version="1.0"?>' + body).encode() if code == 200 else body.encode()
        self.send_response(code)
        self.send_header('Content-Type', 'text/xml')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


@pytest.fixture
def player():
    httpd = http.server.ThreadingHTTPServer(('127.0.0.1', 0), _Player)
    httpd.requests = []
    httpd.down = False
    httpd.gate = None
    httpd.max_page = 10_000
    httpd.songs = list(SONGS)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    media_index.reset()
    yield httpd
    if httpd.gate is not None:
        httpd.gate.set()
    httpd.shutdown()
    media_index.reset()


@pytest.fixture
def dev(player):
    return {'id': 'stereo', 'type': 'bluos', 'host': '127.0.0.1', 'port': player.server_address[1], 'display_name': 'Stereo'}


@pytest.fixture
def lib():
    return device_types.get_library({'type': 'bluos'})


def _letters_asked(player):
    return [r for r in player.requests if 'LocalMusic%3AS%3A' in r]


def _titles(result, kind):
    return [e.raw['text'] for k, es in result if k == kind for e in es]


def _wait(pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        if pred():
            return True
        time.sleep(0.02)
    return False


# ------------------------------------------------------------------ normalize

def test_normalize_drops_accents_punctuation_and_case():
    assert normalize('Beyoncé – Déjà Vu!') == 'beyonce deja vu'
    assert normalize('S&M') == 's m'
    assert normalize('  AC/DC_Live ') == 'ac dc live'
    assert normalize(None) == ''


# ---------------------------------------------------------------------- crawl

def test_crawl_reads_every_list_a_letter_at_a_time(player, dev, lib):
    entries, search_key, signature, keys = media_index.crawl(dev, lib)
    assert {k: len(v) for k, v in entries.items()} == {'artist': 5, 'album': 5, 'track': 10, 'composer': 1}
    assert search_key == 'LocalMusic:Search'
    assert keys == [f'LocalMusic:bySection:{k}/x' for k in ('Artist', 'Album', 'Song', 'Composer')]
    asked = [urllib.parse.unquote(r) for r in _letters_asked(player)]
    assert asked and all('limit=2000' in r for r in asked), asked   # a letter in one request
    assert not any('LocalMusic:G/Jazz' in r for r in player.requests)  # not a sections list: not crawled
    # the signature is each list's letters with their counts
    assert dict(signature)['LocalMusic:bySection:Song/x'] == (('A', '2'), ('B', '3'), ('P', '1'), ('S', '3'), ('U', '1'))


def test_crawl_follows_paging_when_the_player_ignores_the_page_size(player, dev, lib):
    player.max_page = 1
    entries, *_ = media_index.crawl(dev, lib)
    assert sorted(e.raw['text'] for e in entries['track']) == sorted(s[0] for s in SONGS)
    assert any('start%3D' in r for r in player.requests)


# -------------------------------------------------------------------- ranking

@pytest.fixture
def index(player, dev, lib):
    return media_index.build(dev, lib)


def test_whole_title_prefix_first_then_word_matches(index):
    r = index.query('aja')
    assert _titles(r, 'artist') == ['Aja Tribute Band']
    assert _titles(r, 'album') == ['Aja', 'Aja']
    # exact titles first; then songs whose album is Aja (second line), shorter first
    assert _titles(r, 'track') == ['Aja', 'Aja', 'Peg', 'Black Cow']
    assert [k for k, _ in r] == ['artist', 'album', 'track']   # kinds in a fixed order, empty ones left out


def test_prefixes_are_alphabetical_and_capped_per_kind(index):
    # whole-title prefixes, alphabetical; then titles with a later word that starts so
    assert _titles(index.query('so'), 'track') == ['So What', 'Something', 'Sorry', 'Unknown Song']
    assert _titles(index.query('so', {'track': 2}), 'track') == ['So What', 'Something']
    assert index.query('so', {'track': 0}) == []


def test_words_anywhere_and_across_the_second_line(index):
    assert _titles(index.query('beatles'), 'artist') == ['The Beatles']        # a later word
    assert _titles(index.query('the bea'), 'artist') == ['The Beatles']        # the whole title
    assert _titles(index.query('beyonce'), 'artist') == ['Beyoncé']             # no accent typed
    r = index.query('steely aja')                                              # artist + title
    assert _titles(r, 'album') == ['Aja']
    assert r[0][1][0].raw['text2'] == 'Steely Dan'
    assert _titles(r, 'track') == ['Aja', 'Peg', 'Black Cow']
    assert index.query('miles zzz') == []
    assert index.query('zzz') == []
    assert index.query('  ') == []
    assert index.query('!!') == []


def test_a_title_word_match_ranks_above_a_second_line_match(index):
    # "kind" is a word of one song's title and of two songs' album (Kind of Blue):
    # the title match comes first, though it's the longest
    assert _titles(index.query('kind'), 'track') == ['Be Kind To Yourself', 'So What', 'Blue in Green']
    assert _titles(index.query('dan'), 'track') == ['Aja', 'Peg', 'Black Cow']   # all by the artist


def test_songs_know_their_album(index):
    songs = {(e.raw['text'], e.raw['text2']): e for e in index.kinds['track'].entries}
    cow = songs[('Black Cow', 'Steely Dan • Aja')]
    assert cow.album.raw['text2'] == 'Steely Dan'           # same title twice: the artist's own
    assert songs[('Aja', 'Aja Tribute Band • Aja')].album.raw['text2'] == 'Aja Tribute Band'
    assert songs[('Unknown Song', 'Nobody • Missing Album')].album is None


# -------------------------------------------------------------------- suggest

def test_suggest_answers_from_the_index_with_signed_links(player, dev, lib):
    media_index.get_index('stereo', dev, lib, wait=True)
    out = media_index.suggest('stereo', dev, lib, 'black')
    assert out['source'] == 'index' and out['count'] == 21 and out['search_key'] == 'LocalMusic:Search'
    assert out['building'] is False
    (songs,) = out['sections']
    assert songs['title'] == 'Songs' and songs['kind'] == 'track'
    cow = songs['items'][0]
    assert cow['text'] == 'Black Cow' and cow['text2'] == 'Steely Dan • Aja'
    assert media_browse.verify('stereo', 'act', cow['play']).startswith('/Add?playnow=1&file=')
    assert cow['image'].startswith('/api/device/stereo/browse_art?t=')
    assert cow['album']['browse'] == 'LocalMusic:MG/LocalMusic-Album?album=Aja&artist=Steely+Dan'
    assert media_browse.verify('stereo', 'act', cow['album']['play']).startswith('/Add?playnow=1&service=LocalMusic&album=Aja')
    assert media_browse.verify('den', 'act', cow['play']) is None   # bound to this player


def test_suggest_falls_back_to_the_players_search_until_the_index_is_built(player, dev, lib):
    player.gate = threading.Event()      # letters hang: the first build can't finish yet
    out = media_index.suggest('stereo', dev, lib, 'so')
    assert out['source'] == 'player' and out['building'] is True and out['count'] is None
    assert [i['text'] for s in out['sections'] for i in s['items']] == ['So What', 'Something', 'Sorry', 'Unknown Song']
    player.gate.set()
    assert _wait(lambda: media_index.get_index('stereo', dev, lib)[0] is not None)
    out = media_index.suggest('stereo', dev, lib, 'so')
    assert out['source'] == 'index' and out['building'] is False


def test_the_index_is_checked_now_and_then_and_rebuilt_only_on_a_change(player, dev, lib, monkeypatch):
    idx, _ = media_index.get_index('stereo', dev, lib, wait=True)
    assert idx.count == 21
    n = len(player.requests)
    assert media_index.get_index('stereo', dev, lib, wait=True)[0] is idx    # fresh: asks nothing
    assert len(player.requests) == n

    clock = [time.time() + media_index.CHECK_EVERY_S + 1]
    monkeypatch.setattr(media_index.time, 'time', lambda: clock[0])
    assert media_index.get_index('stereo', dev, lib, wait=True)[0] is idx    # nothing changed: kept
    new = player.requests[n:]
    assert len(new) == 4 and not any('LocalMusic%3AS%3A' in r for r in new)  # only the four A-Z lists

    player.songs.append(('Deacon Blues', 'Steely Dan', 'Aja'))               # the player rescanned
    clock[0] += media_index.CHECK_EVERY_S + 1
    idx2, _ = media_index.get_index('stereo', dev, lib, wait=True)
    assert idx2 is not idx and idx2.count == 22
    assert _titles(idx2.query('deacon'), 'track') == ['Deacon Blues']

    clock[0] += media_index.MAX_AGE_S + 1                                    # too old: rebuilt anyway
    assert media_index.get_index('stereo', dev, lib, wait=True)[0] is not idx2


def test_a_failed_build_keeps_the_old_index_and_waits_to_retry(player, dev, lib, monkeypatch):
    player.down = True
    idx, _ = media_index.get_index('stereo', dev, lib, wait=True)
    assert idx is None
    n = len(player.requests)
    assert media_index.get_index('stereo', dev, lib, wait=True)[0] is None
    assert len(player.requests) == n                                          # not retried at once
    player.down = False
    later = time.time() + media_index.RETRY_S + 1
    monkeypatch.setattr(media_index.time, 'time', lambda: later)
    idx, _ = media_index.get_index('stereo', dev, lib, wait=True)
    assert idx is not None and idx.count == 21

    player.down = True                                                       # a failed rebuild: old one stays
    later += media_index.MAX_AGE_S + 1
    assert media_index.get_index('stereo', dev, lib, wait=True)[0] is idx


# ---------------------------------------------------------------------- route

@pytest.fixture
def routed(player, dev, monkeypatch):
    import routes.devices_api as devices_api
    devices = {'stereo': dev, 'cam': {'id': 'cam', 'type': 'camera', 'host': '127.0.0.1'}}
    monkeypatch.setattr(devices_api, 'get_device_config', devices.get)
    return player


def test_route(client, routed, lib, dev):
    r = client.get('/api/device/stereo/suggest')                     # what the field asks on focus
    assert r.status_code == 200 and r.get_json()['sections'] == []
    assert _wait(lambda: media_index.get_index('stereo', dev, lib)[0] is not None)
    body = client.get('/api/device/stereo/suggest?q=aja').get_json()
    assert body['source'] == 'index' and [s['title'] for s in body['sections']] == ['Artists', 'Albums', 'Songs']
    body = client.get('/api/device/stereo/suggest?q=aja&n=1').get_json()
    assert [len(s['items']) for s in body['sections']] == [1, 1, 1]
    body = client.get('/api/device/stereo/suggest?q=s&n=999').get_json()
    assert sum(len(s['items']) for s in body['sections']) <= 4 * media_index.MAX_PER_KIND
    assert client.get('/api/device/stereo/suggest?q=a&n=x').status_code == 400
    assert client.get('/api/device/stereo/suggest?q=' + 'a' * 201).status_code == 400
    assert client.get('/api/device/nope/suggest?q=a').status_code == 404
    assert client.get('/api/device/cam/suggest?q=a').status_code == 400


def test_route_says_so_when_the_player_is_down(client, routed):
    routed.down = True
    r = client.get('/api/device/stereo/suggest?q=aja')
    assert r.status_code == 502 and "didn't answer" in r.get_json()['error']


# -------------------------------------------------------------------- big O

def _synthetic(n, seed=7):
    rnd = random.Random(seed)
    syll = ['la', 'mo', 'ri', 'ta', 'ne', 'so', 'vi', 'ka', 'du', 'pe', 'gro', 'stra', 'blu', 'mi', 'zor', 'que']
    word = lambda: ''.join(rnd.choice(syll) for _ in range(rnd.randint(1, 3)))
    phrase = lambda k: ' '.join(word().capitalize() for _ in range(k))
    artists = [phrase(2) for _ in range(n // 50)]
    entries = {'artist': [Entry('artist', {'text': a}) for a in artists], 'album': [], 'track': [], 'composer': []}
    for i in range(n // 10):
        entries['album'].append(Entry('album', {'text': phrase(rnd.randint(1, 4)), 'text2': rnd.choice(artists)}))
    while len(entries['track']) < n:
        alb = rnd.choice(entries['album']).raw
        entries['track'].append(Entry('track', {'text': phrase(rnd.randint(1, 5)), 'text2': f"{alb['text2']} • {alb['text']}"}))
    return entries


def _scan(entries_by_kind, q, per_kind):
    """The obvious way: look at every title (what the index must beat)."""
    qn = normalize(q)
    qw = qn.split()
    out = []
    for kind, entries in entries_by_kind.items():
        hits = [e for e in entries if all(any(w.startswith(x) for w in e.words + e.words2) for x in qw)]
        if hits:
            out.append((kind, sorted(hits, key=lambda e: (not e.norm.startswith(qn), len(e.norm), e.norm))[:per_kind.get(kind, 0)]))
    return out


def test_lookups_stay_fast_on_a_big_library():
    entries = _synthetic(100_000)
    idx = LibraryIndex(entries)
    queries = ['l', 'la', 'stra', 'mo ri', 'blu que', 'zorgro', 'kadu pe', 'vi', 'quemi', 'nothinghere',
               'l m', 's q', 'p s']   # the last three: common words, no title starts that way
    def timed(fn, rounds=3):
        t = []
        for _ in range(rounds):
            for q in queries:
                s = time.perf_counter()
                fn(q)
                t.append(time.perf_counter() - s)
        return statistics.median(t), max(t)
    med, worst = timed(idx.query)
    scan_med, _ = timed(lambda q: _scan(entries, q, media_index.PER_KIND), rounds=1)
    # Pi 5: ~0.02 ms median and ~10 ms worst for the index, ~300 ms for the scan
    assert med < 0.005 and worst < 0.05, (med, worst)
    assert med * 20 < scan_med, (med, scan_med)
    # and it finds what the scan finds (same rule; the index may order ties differently)
    for q in queries:
        got = {k: {e.norm for e in es} for k, es in idx.query(q, {k: 10**9 for k in media_index.KINDS})}
        want = {k: {e.norm for e in es} for k, es in _scan(entries, q, {k: 10**9 for k in media_index.KINDS})}
        assert got == want, q
