"""Library browser for devices that have one (BluOS players: utils/bluos_utils.py).

A device type's `library` handlers (utils/device_types.py) return pages in
`bluos_utils.parse_browse`'s shape. This module turns them into what the
browser gets (static/media-library.js):

  {type, service, search_key, next, play, sections: [{title, type?, more?, items}]}
  item: {text, text2, type, browse, menu, play, action, image, duration, tracks}

`browse` / `menu` / `next` / `more` are browse keys, passed back as they are:
a key only ever goes into the player's /Browse, which reads.

`play` / `action` are the player's own play links (a track, an album, a menu
entry such as "Add next"), **signed**: the browser sends the token back and
the server follows the link only if the signature is this server's and the
path is one the type allows (`is_action`). So a client can make the player do
what one of its pages offered and nothing else (no /Volume past volume_max, no
URL of its choosing). `image` is the art proxy's URL with a signed image link,
so the proxy only ever fetches artwork a page listed, never an arbitrary URL.

The signing key is made per process, so links from before a restart stop
working (the page reloads itself after one: Cockpit.freshness).
"""
import hashlib
import hmac
import logging
import secrets
import urllib.parse
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

_KEY = secrets.token_bytes(32)
MAX_KEY_LEN = 4096
MAX_QUERY_LEN = 200
MAX_TOKEN_LEN = 8192
# Search shows this many of each kind (Artists, Albums, Songs...); "See all" opens the rest.
SEARCH_PER_SECTION = 8
_SEARCH_MAX_SECTIONS = 8

_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='media-browse')


def _mac(device_id, purpose, value):
    msg = f"{purpose}\0{device_id}\0{value}".encode('utf-8')
    return hmac.new(_KEY, msg, hashlib.sha256).hexdigest()[:32]


def sign(device_id, purpose, value):
    """`<mac>:<value>`, good for this device and purpose ('act' | 'img') only."""
    return f"{_mac(device_id, purpose, value)}:{value}"


def verify(device_id, purpose, token):
    """The value inside a token this process signed, else None."""
    if not isinstance(token, str) or len(token) > MAX_TOKEN_LEN or ':' not in token:
        return None
    mac, value = token.split(':', 1)
    if not value or not hmac.compare_digest(mac, _mac(device_id, purpose, value)):
        return None
    return value


def art_path(device_id, image):
    token = urllib.parse.quote(sign(device_id, 'img', image), safe='')
    return f"/api/device/{urllib.parse.quote(device_id, safe='')}/browse_art?t={token}"


def _act(device_id, url, is_action):
    return sign(device_id, 'act', url) if url and is_action(url) else None


def client_item(device_id, it, is_action):
    """One raw item as the browser gets it (module docstring)."""
    return {
        'text': it.get('text') or '',
        'text2': it.get('text2'),
        'type': it.get('type'),
        'browse': it.get('browse_key'),
        'menu': it.get('context_key'),
        # A track's autoplay link plays it and then the rest of its list,
        # which is what tapping a track in an album means.
        'play': _act(device_id, it.get('autoplay_url'), is_action) or _act(device_id, it.get('play_url'), is_action),
        'action': _act(device_id, it.get('action_url'), is_action),
        'image': art_path(device_id, it['image']) if it.get('image') else None,
        'duration': it.get('duration'),
        'tracks': it.get('tracks'),
    }


def client_page(device_id, page, is_action):
    """A raw page as the browser gets it (module docstring)."""
    return {
        'type': page.get('type'),
        'service': page.get('service'),
        'search_key': page.get('search_key'),
        'next': page.get('next_key'),
        'play': _act(device_id, page.get('play_url'), is_action),
        'sections': [{'title': s.get('title'), 'items': [client_item(device_id, i, is_action) for i in s['items']]}
                     for s in page.get('sections', [])],
    }


def _items(page):
    return [i for s in page.get('sections', []) for i in s['items']]


def _is_menu_of_links(items):
    return bool(items) and all(i.get('browse_key') and i.get('type') == 'link'
                               and not (i.get('play_url') or i.get('autoplay_url'))
                               for i in items)


def search(device_id, device, library, key, query, per_section=SEARCH_PER_SECTION):
    """Search a source. A BluOS search answers with a menu of kinds (Artists,
    Albums, Songs, Composers), each a link to its results; those are fetched
    at once and returned as one page of sections, each with up to
    `per_section` results and `more` (the kind's key) when there are more.
    Kinds with no results are left out, so no sections = no matches."""
    first = library['browse'](device, key, query)
    links = _items(first)
    if not _is_menu_of_links(links):
        page = client_page(device_id, first, library['is_action'])
        page['type'] = page['type'] or 'search'
        return page

    links = links[:_SEARCH_MAX_SECTIONS]
    futures = [_pool.submit(library['browse'], device, link['browse_key'], None) for link in links]
    sections = []
    failures = 0
    for link, future in zip(links, futures):
        try:
            sub = future.result(timeout=30)
        except Exception as e:  # one kind failing shouldn't sink the rest
            failures += 1
            logger.warning("library search: %s failed: %s", link.get('text'), e)
            continue
        found = _items(sub)
        if not found:
            continue
        shown = client_page(device_id, dict(sub, sections=[{'title': None, 'items': found[:per_section]}]),
                            library['is_action'])
        sections.append({
            'title': link.get('text'),
            'type': sub.get('type'),
            'more': link['browse_key'] if len(found) > per_section or sub.get('next_key') else None,
            'items': shown['sections'][0]['items'],
        })
    if failures and failures == len(links):
        raise RuntimeError('the player answered none of the result lists')
    return {
        'type': 'search',
        'service': first.get('service'),
        'search_key': first.get('search_key') or key,
        'next': None,
        'play': None,
        'sections': sections,
    }
