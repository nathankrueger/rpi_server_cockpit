"""BluOS / Bluesound player client (stdlib only).

BluOS devices expose a REST API on port 11000: plain HTTP GET requests with
URL-encoded params and XML responses, no auth. This module is a thin client
over that API, using only the standard library (`urllib` + `xml.etree`), the
same approach as routes/external_api.py.

Under eventlet, `monkey_patch()` patches `socket`, so these blocking `urllib`
calls cooperatively yield and don't freeze the event loop.

See plans/bluos-api-notes.md for endpoint details.
"""
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

DEFAULT_PORT = 11000
DEFAULT_TIMEOUT = 5
# A browse page is ~0.3s; queuing a whole genre/artist can take the player a while.
BROWSE_TIMEOUT = 10
ACTION_TIMEOUT = 20

# Player paths the library browser may call. A browse page's play links
# (playURL, autoplayURL) and a context menu's actionURL are all one of these:
# queue/play, load a playlist, (un)favourite. Anything else the player lists
# (/SetPreset overwrites a preset slot) isn't offered, and no link can reach
# /Volume, so the volume_max cap holds.
ACTION_PATHS = frozenset({'/Add', '/Play', '/Load', '/AddFavourite', '/DeleteFavourite', '/RemoveFavourite'})


def _base_url(host, port=DEFAULT_PORT):
    return f"http://{host}:{port}"


def _get(host, port, path, params=None, timeout=DEFAULT_TIMEOUT):
    """GET a BluOS endpoint and return the parsed XML root element.

    `path` may already carry a query string (a link from a browse page), in
    which case `params` is left out.
    """
    url = f"{_base_url(host, port)}{path}"
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={'User-Agent': 'rpi-dashboard'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    return ET.fromstring(data)


def _text(root, tag, default=None):
    el = root.find(tag)
    return el.text if el is not None and el.text is not None else default


def _int(root, tag, default=None):
    val = _text(root, tag)
    if val is None:
        return default
    try:
        return int(float(val))
    except (ValueError, TypeError):
        return default


def _normalize_image(image, host, port):
    """Turn a BluOS <image> value into an absolute, fetchable URL.

    Absolute URLs (service-hosted artwork) are returned as-is. Relative paths
    (often /Artwork...) are prefixed with the player address and given
    followRedirects=1 so a GET returns image bytes rather than a 302.
    """
    if not image:
        return None
    if image.startswith('http://') or image.startswith('https://'):
        return image
    # Relative values must stay paths on the player: without the leading '/', a
    # value like "@other-host/x" would turn into http://player:11000@other-host/x
    # (userinfo), i.e. a fetch from a different host.
    if not image.startswith('/'):
        image = '/' + image
    sep = '&' if '?' in image else '?'
    return f"{_base_url(host, port)}{image}{sep}followRedirects=1"


def get_status(host, port=DEFAULT_PORT):
    """Return current player status as a plain dict.

    Keys: state, playing, title, artist, album, volume, secs, totlen, image,
    can_seek. `title` falls back through title1/title2/title3 (line 1 is usually
    the song). `can_seek` reflects whether the current source/track supports
    seeking (some streaming tracks report canSeek=0).
    """
    root = _get(host, port, '/Status')
    state = _text(root, 'state', 'stop')
    image = _normalize_image(_text(root, 'image'), host, port)
    # BluOS reports 'stream' (not 'play') for streaming sources like TidalConnect
    # / internet radio — both mean audio is playing.
    playing = state in ('play', 'stream')
    return {
        'state': state,
        'playing': playing,
        'title': _text(root, 'title1') or _text(root, 'name'),
        'artist': _text(root, 'title2') or _text(root, 'artist'),
        'album': _text(root, 'title3') or _text(root, 'album'),
        'volume': _int(root, 'volume', 0),
        'secs': _int(root, 'secs', 0),
        'totlen': _int(root, 'totlen', 0),
        'can_seek': bool(_int(root, 'canSeek', 0)),
        'image': image,
    }


def set_volume(host, port, level):
    """Set absolute volume 0-100. Callers clamp to volume_max before this."""
    _get(host, port, '/Volume', {'level': int(level)})


def play(host, port):
    _get(host, port, '/Play')


def pause(host, port):
    _get(host, port, '/Pause')


def toggle(host, port):
    """Toggle play/pause based on current state."""
    if get_status(host, port)['playing']:
        pause(host, port)
    else:
        play(host, port)


def stop(host, port):
    _get(host, port, '/Stop')


def skip(host, port):
    """Next track."""
    _get(host, port, '/Skip')


def back(host, port):
    """Previous track."""
    _get(host, port, '/Back')


def seek(host, port, secs):
    """Seek to an absolute position in seconds within the current track."""
    _get(host, port, '/Play', {'seek': int(secs)})


# ------------------------------------------------------------------ library
# The player's browse tree (/Browse?key=...) is what the BluOS app shows: a
# page of items, each with a browseKey (open it), a playURL / autoplayURL
# (play it; autoplay = this track, then the rest of the list), a
# contextMenuKey (a page of actions: Play now, Shuffle, Add next, ...) and an
# image. Library (the SMB share the player indexes), TIDAL, radio and the
# rest all speak it, and a source's root page names its searchKey. Pages
# longer than ~50 items carry a nextKey; some group items in <category>.


def _attr_int(el, name):
    value = el.get(name)
    if value in (None, ''):
        return None
    try:
        return int(float(value))
    except ValueError:
        return None


def _browse_item(el):
    return {
        'text': el.get('text') or '',
        'text2': el.get('text2') or None,
        'type': el.get('type') or None,
        'browse_key': el.get('browseKey') or None,
        'context_key': el.get('contextMenuKey') or None,
        'play_url': el.get('playURL') or None,
        'autoplay_url': el.get('autoplayURL') or None,
        'action_url': el.get('actionURL') or None,
        'image': el.get('image') or None,
        'duration': _attr_int(el, 'duration'),
        'tracks': _attr_int(el, 'tracks'),
    }


def parse_browse(root):
    """A /Browse response as a plain dict: page attributes plus `sections`,
    each `{title, items}` in document order (loose items form an untitled
    section; each <category> its own)."""
    if root.tag != 'browse':
        raise ValueError(f"Unexpected browse response <{root.tag}>")
    sections = []
    loose = None
    for child in root:
        if child.tag == 'item':
            if loose is None:
                loose = {'title': None, 'items': []}
                sections.append(loose)
            loose['items'].append(_browse_item(child))
        elif child.tag == 'category':
            loose = None
            sections.append({'title': child.get('text') or None,
                             'items': [_browse_item(i) for i in child.iter('item')]})
    return {
        'type': root.get('type') or None,
        'service': root.get('serviceName') or None,
        'search_key': root.get('searchKey') or None,
        'play_url': root.get('playURL') or None,
        'next_key': root.get('nextKey') or None,
        'sections': [s for s in sections if s['items']],
    }


def _strip_own_origin(value, host, port):
    """A link the player gave as an absolute URL to itself, as a path, so its
    address never reaches the browser (images, play links)."""
    base = _base_url(host, port)
    if value and value.startswith(base + '/'):
        return value[len(base):]
    return value


def browse(host, port=DEFAULT_PORT, key=None, query=None):
    """One page of the player's browse tree. No key = its top menu (sources
    and inputs); `query` goes with a source's searchKey."""
    params = {}
    if key:
        params['key'] = key
    if query:
        params['q'] = query
    page = parse_browse(_get(host, port, '/Browse', params, timeout=BROWSE_TIMEOUT))
    page['play_url'] = _strip_own_origin(page['play_url'], host, port)
    for section in page['sections']:
        for item in section['items']:
            for field in ('play_url', 'autoplay_url', 'action_url', 'image'):
                item[field] = _strip_own_origin(item[field], host, port)
    return page


def is_action_path(url):
    """True for a player-relative link to one of ACTION_PATHS."""
    if not isinstance(url, str) or not url.startswith('/') or url.startswith('//'):
        return False
    parts = urllib.parse.urlsplit(url)
    return not parts.scheme and not parts.netloc and parts.path in ACTION_PATHS


def run_action(host, port, path):
    """Follow a play/queue link from a browse page (see ACTION_PATHS)."""
    if not is_action_path(path):
        raise ValueError('Not a playback action')
    req = urllib.request.Request(f"{_base_url(host, port)}{path}", headers={'User-Agent': 'rpi-dashboard'})
    with urllib.request.urlopen(req, timeout=ACTION_TIMEOUT) as resp:
        data = resp.read(1024 * 1024)
    # The answer is a small XML note (<addsong>, <state>, ...) or an <error>.
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return
    if root.tag == 'error':
        raise ValueError((root.text or '').strip() or 'The player refused')


def artwork_url(image, host, port=DEFAULT_PORT, width=None):
    """Absolute URL for a browse item's image. The player's own /Artwork
    scales to `width` (a 300px cover is 7 KB at 100px instead of ~50 KB), which
    is what keeps a page of thumbnails light on a phone."""
    url = _normalize_image(image, host, port)
    if url and width and url.startswith(f"{_base_url(host, port)}/Artwork?"):
        url = f"{url}&width={int(width)}"
    return url


# Album art is tens to hundreds of KB; anything far beyond this is not artwork
# and would otherwise be buffered whole into memory.
MAX_ARTWORK_BYTES = 10 * 1024 * 1024


def fetch_artwork(image_url, timeout=DEFAULT_TIMEOUT, max_bytes=MAX_ARTWORK_BYTES):
    """Fetch artwork bytes for the art proxy. Returns (data, content_type).

    Raises ValueError for a non-http(s) URL or a response over max_bytes.
    """
    if urllib.parse.urlsplit(image_url).scheme not in ('http', 'https'):
        raise ValueError('Unsupported artwork URL scheme')
    req = urllib.request.Request(image_url, headers={'User-Agent': 'rpi-dashboard'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read(max_bytes + 1)
        content_type = resp.headers.get('Content-Type', 'image/jpeg')
    if len(data) > max_bytes:
        raise ValueError('Artwork too large')
    return data, content_type
