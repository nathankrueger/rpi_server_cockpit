"""Quick search over a player's library: the index behind the search field on
the player tile (`GET /api/device/<id>/suggest`, static/media-library.js).

Why an index: the player's own search answers in 0.1-0.3 s, in two round
trips (a menu of kinds, then each kind). That's fine for a results page and
too slow to answer every pause in typing. So the dashboard keeps every artist,
album, song and composer of the Library in memory and answers from that. They
come from the player's own A-Z lists, the `sections` pages the browser shows:
one request per letter, with the page size raised so a letter is one request
(5,684 songs on the NAD here: 27 requests, about 3 s). The player still owns
the library: this is a read-only copy of what it lists.

Freshness: a lookup at most every CHECK_EVERY_S asks the player for its A-Z
pages again (one small request per kind) and rebuilds only if a letter's count
changed; past MAX_AGE_S it rebuilds anyway (a renamed tag keeps the counts).
Both run in the background, and the old index answers until the new one is
swapped in. Before the first build finishes, `suggest()` falls back to the
player's own search, so the field works from the first keystroke.

Matching: titles and words are normalized (NFKD, accents and punctuation
dropped, casefolded). A title matches when every query word is the start of
one of its words, or of its second line's (an album's artist, a song's artist
and album), so "steely aja" finds Aja by Steely Dan. Each kind ranks:
  1. titles that start with the whole query (alphabetical, an exact match
     first: it sorts first),
  2. titles whose own words match every query word,
  3. the rest (some words matched only the second line),
ties going to the shorter title, then alphabetical.

Complexity, per kind, for N entries, W of their words (about 4N), a query of
q words and k results:
  build:  O(W log W) once per library change: sorted arrays of the titles,
          of (title word, entry) and of (any word, entry) pairs, and each
          entry's place in the tie order (shorter, then alphabetical).
  lookup: O(log N + k) for rank 1: a bisect into the sorted titles. Only if
          that leaves room: O(q log W) bisects give each query word's range
          of postings; the entries matching every word are the intersection
          of those ranges as sets, starting from the smallest (m postings in
          all, each a C-level hash probe, no Python per entry); and the best k
          are the k smallest tie-order places, O(m log k). Nothing scans the
          library: the work is the postings of the words typed. Measured on
          100k synthetic songs on the Pi 5 (tests/test_media_index.py):
          0.01-0.5 ms typically and ~10 ms for the worst kind of query (two
          one-letter words with no title starting that way), against
          250-420 ms for a scan.
"""
import bisect
import heapq
import logging
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor

from utils import media_browse
from utils.subprocess_helper import call_blocking

logger = logging.getLogger(__name__)

KINDS = ('artist', 'album', 'track', 'composer')
TITLES = {'artist': 'Artists', 'album': 'Albums', 'track': 'Songs', 'composer': 'Composers'}
# Suggestions per kind: a short list, the browser has the rest
PER_KIND = {'artist': 4, 'album': 4, 'track': 6, 'composer': 2}
MAX_PER_KIND = 20

CHECK_EVERY_S = 300           # at most this often, a lookup triggers a change check
MAX_AGE_S = 6 * 3600          # rebuild anyway
RETRY_S = 60                  # after a failed build
PAGE_LIMIT = 2000             # items per request while crawling a letter
MAX_PAGES = 400               # per letter, in case a player's paging never ends
MAX_ENTRIES = 200_000

_SPLIT = re.compile(r'[\W_]+', re.UNICODE)
_LIMIT = re.compile(r'([?&]limit=)\d+')
_END = '\U0010ffff'           # sorts after every character: p .. p+_END is "starts with p"

_crawl_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix='media-index')


def normalize(s):
    """'Beyoncé – Déjà Vu!' -> 'beyonce deja vu'."""
    s = unicodedata.normalize('NFKD', s or '')
    s = ''.join(c for c in s if not unicodedata.combining(c))
    return ' '.join(w for w in _SPLIT.split(s.casefold()) if w)


class Entry:
    """One artist / album / song / composer: the raw browse item and its words."""
    __slots__ = ('kind', 'raw', 'norm', 'words', 'words2', 'album')

    def __init__(self, kind, raw):
        self.kind = kind
        self.raw = raw
        self.norm = normalize(raw.get('text'))
        self.words = tuple(self.norm.split())
        self.words2 = tuple(normalize(raw.get('text2')).split())
        self.album = None     # a song's album Entry, when the index has it


def _postings(entries, words_of):
    """Two parallel sorted arrays: each distinct word of each entry, and the entry."""
    pairs = sorted((w, i) for i, e in enumerate(entries) for w in set(words_of(e)))
    return [w for w, _ in pairs], [i for _, i in pairs]


def _matching(words, ids, qwords):
    """Entries with a word starting with each query word: the words' posting
    ranges intersected as sets, smallest first (module docstring)."""
    ranges = []
    for w in qwords:
        lo = bisect.bisect_left(words, w)
        hi = bisect.bisect_left(words, w + _END, lo)
        if lo == hi:
            return set()          # a word nothing has
        ranges.append((hi - lo, lo, hi))
    ranges.sort()
    _, lo, hi = ranges[0]
    found = set(ids[lo:hi])
    for _, lo, hi in ranges[1:]:
        found.intersection_update(ids[lo:hi])
        if not found:
            break
    return found


class _Kind:
    """The sorted arrays for one kind (module docstring: Complexity)."""
    __slots__ = ('entries', 'titles', 'title_ids', 'twords', 'tword_ids', 'words', 'word_ids', 'place', 'by_place')

    def __init__(self, entries):
        self.entries = entries
        n = len(entries)
        order = sorted(range(n), key=lambda i: entries[i].norm)
        self.titles = [entries[i].norm for i in order]
        self.title_ids = order
        self.twords, self.tword_ids = _postings(entries, lambda e: e.words)
        self.words, self.word_ids = _postings(entries, lambda e: e.words + e.words2)
        # tie order: shorter title first, then alphabetical
        self.by_place = sorted(range(n), key=lambda i: (len(entries[i].norm), entries[i].norm))
        self.place = [0] * n
        for p, i in enumerate(self.by_place):
            self.place[i] = p

    def _best(self, ids, k):
        if not ids or k <= 0:
            return []
        return [self.by_place[p] for p in heapq.nsmallest(k, map(self.place.__getitem__, ids))]

    def query(self, qnorm, qwords, k):
        """Indexes into self.entries, best first."""
        titles = self.titles
        # 1. the whole title starts with the query: a bisect, alphabetical
        lo = bisect.bisect_left(titles, qnorm)
        hi = min(bisect.bisect_left(titles, qnorm + _END, lo), lo + k)
        out = [self.title_ids[j] for j in range(lo, hi)]
        if len(out) >= k:
            return out
        taken = set(out)
        # 2. every query word starts a word of the title
        own = _matching(self.twords, self.tword_ids, qwords) - taken
        out += self._best(own, k - len(out))
        if len(out) >= k:
            return out
        # 3. ... of the title or the second line
        rest = _matching(self.words, self.word_ids, qwords) - own - taken
        out += self._best(rest, k - len(out))
        return out


class LibraryIndex:
    def __init__(self, entries_by_kind, search_key=None, signature=None, section_keys=(), built_at=None):
        self.kinds = {k: _Kind(v) for k, v in entries_by_kind.items() if v}
        self.count = sum(len(v) for v in entries_by_kind.values())
        self.search_key = search_key
        self.signature = signature
        self.section_keys = tuple(section_keys)
        self.built_at = time.time() if built_at is None else built_at
        self._link_albums(entries_by_kind.get('album') or [], entries_by_kind.get('track') or [])

    @staticmethod
    def _link_albums(albums, tracks):
        """A song's second line is "Artist • Album": find that album, so picking
        a song can open it. Same title twice: the one by that artist."""
        by_title = {}
        for a in albums:
            by_title.setdefault(a.norm, []).append(a)
        for t in tracks:
            artist, sep, album = (t.raw.get('text2') or '').partition(' • ')
            if not sep:
                continue
            found = by_title.get(normalize(album))
            if not found:
                continue
            artist = normalize(artist)
            t.album = next((a for a in found if normalize(a.raw.get('text2')) == artist), found[0])

    def query(self, q, per_kind=None):
        """[(kind, [Entry, ...]), ...] in KINDS order, kinds without matches left out."""
        qnorm = normalize(q)
        qwords = qnorm.split()
        if not qwords:
            return []
        out = []
        for kind in KINDS:
            idx = self.kinds.get(kind)
            k = (per_kind or PER_KIND).get(kind, 0)
            if not idx or k <= 0:
                continue
            found = idx.query(qnorm, qwords, k)
            if found:
                out.append((kind, [idx.entries[i] for i in found]))
        return out


# ---------------------------------------------------------------- crawling
def _items(page):
    return [i for s in page.get('sections', []) for i in s['items']]


def _widen(key):
    """A letter's key with a bigger page size: one request instead of one per 50."""
    return _LIMIT.sub(lambda m: m.group(1) + str(PAGE_LIMIT), key, count=1)


def _crawl_letter(browse, key):
    got = []
    key = _widen(key)
    for _ in range(MAX_PAGES):
        page = browse(key)
        got.extend(_items(page))
        key = page.get('next_key')
        if not key or len(got) >= MAX_ENTRIES:
            break
    return got


def _letters(page):
    return [s for s in _items(page) if s.get('type') == 'section' and s.get('browse_key')]


def _signature_of(pages):
    return tuple((key, tuple((s.get('text'), s.get('text2')) for s in _letters(page))) for key, page in pages)


def crawl(device, library):
    """Every artist, album, song and composer the library lists A-Z."""
    def browse(key):
        return library['browse'](device, key, None)

    home = browse(library['home'])
    pages = []
    for link in _items(home):
        if not link.get('browse_key') or link.get('type') != 'link':
            continue
        page = browse(link['browse_key'])
        if page.get('type') == 'sections':
            pages.append((link['browse_key'], page))
    entries = {k: [] for k in KINDS}
    total = 0
    for _, page in pages:
        for got in _crawl_pool.map(lambda s: _crawl_letter(browse, s['browse_key']), _letters(page)):
            for it in got:
                kind = it.get('type')
                if kind in entries and it.get('text') and total < MAX_ENTRIES:
                    entries[kind].append(Entry(kind, it))
                    total += 1
    return entries, home.get('search_key'), _signature_of(pages), [k for k, _ in pages]


def current_signature(device, library, section_keys):
    pages = [(key, library['browse'](device, key, None)) for key in section_keys]
    return _signature_of(pages)


def build(device, library):
    entries, search_key, signature, section_keys = crawl(device, library)
    # sorting ~40k words is the CPU part: off the event loop
    return call_blocking(LibraryIndex, entries, search_key, signature, section_keys)


# -------------------------------------------------------------- per device
class _State:
    def __init__(self, addr):
        self.addr = addr
        self.index = None
        self.busy = False
        self.checked_at = 0.0
        self.failed_at = 0.0
        self.error = None
        self.search_key = None
        self.lock = threading.Lock()


_states = {}
_states_lock = threading.Lock()


def _state(device_id, device):
    addr = (device.get('host'), device.get('port'))
    with _states_lock:
        st = _states.get(device_id)
        if st is None or st.addr != addr:     # a new player at that id: start over
            st = _states[device_id] = _State(addr)
        return st


def reset():
    """Forget every index (tests)."""
    with _states_lock:
        _states.clear()


def _refresh(st, device, library, mode):
    try:
        idx = st.index
        if mode == 'check' and idx is not None:
            if current_signature(device, library, idx.section_keys) == idx.signature:
                return
            logger.info("library index: %s changed, rebuilding", device.get('id'))
        started = time.time()
        new = build(device, library)
        st.index = new
        st.search_key = new.search_key or st.search_key
        st.error = None
        logger.info("library index: %s, %d entries in %.1fs", device.get('id'), new.count, time.time() - started)
    except Exception as e:
        st.failed_at = time.time()
        st.error = str(e)
        logger.warning("library index: %s failed: %s", device.get('id'), e)
    finally:
        st.busy = False


def get_index(device_id, device, library, wait=False):
    """(index or None, building). Starts a build or a change check in the
    background when one is due; `wait` runs it here instead (tests)."""
    st = _state(device_id, device)
    now = time.time()
    mode = None
    with st.lock:
        idx = st.index
        if not st.busy:
            if idx is None:
                if now - st.failed_at >= RETRY_S:
                    mode = 'build'
            elif now - idx.built_at >= MAX_AGE_S:
                mode = 'build'
            elif now - st.checked_at >= CHECK_EVERY_S:
                mode = 'check'
            if mode:
                st.busy = True
                st.checked_at = now
    if mode:
        if wait:
            _refresh(st, device, library, mode)
        else:
            threading.Thread(target=_refresh, args=(st, device, library, mode), daemon=True,
                             name=f'media-index-{device_id}').start()
    return st.index, st.busy


def _client(device_id, e, is_action):
    it = media_browse.client_item(device_id, e.raw, is_action)
    if e.album is not None:
        a = media_browse.client_item(device_id, e.album.raw, is_action)
        it['album'] = {k: a[k] for k in ('text', 'text2', 'type', 'browse', 'menu', 'play', 'image', 'tracks')}
    return it


def suggest(device_id, device, library, q, per_kind=None):
    """What the tile's search field shows for `q` (routes/devices_api.py)."""
    idx, building = get_index(device_id, device, library)
    st = _state(device_id, device)
    base = {'q': q, 'building': building, 'count': idx.count if idx else None,
            'search_key': (idx.search_key if idx else None) or st.search_key}
    if not q:
        return dict(base, source='index' if idx else None, sections=[])
    if idx is not None:
        return dict(base, source='index', sections=[
            {'title': TITLES[kind], 'kind': kind, 'items': [_client(device_id, e, library['is_action']) for e in found]}
            for kind, found in idx.query(q, per_kind)])
    # Not built yet: the player's own search, so the field works meanwhile
    if not st.search_key:
        st.search_key = library['browse'](device, library['home'], None).get('search_key')
    if not st.search_key:
        return dict(base, source=None, sections=[])
    page = media_browse.search(device_id, device, library, st.search_key, q,
                               per_section=max((per_kind or PER_KIND).values()))
    return dict(base, source='player', search_key=st.search_key, sections=[
        {'title': s.get('title'), 'kind': None, 'items': s['items']} for s in page.get('sections', [])])
