"""
The weather-station sources: any number of each type, Ambient Weather
(timeseries/ambient.py) and Weather Underground (timeseries/wunderground.py),
each a connection with its own keys and stations, its own poller thread and
its own file, `config/sources/<id>.json` (gitignored, 0600: it holds keys).

* **Ids** are the type, then numbered: `ambient`, `ambient-2`,
  `wunderground`… They name the file and the routes (/api/sources/<id>) and
  never change; the card's title is the source's own `name`, if given.
* **Adding** one (create()) makes the instance, has it save the keys (which
  it tries against the service first), and only then lists and starts it, so
  refused keys leave nothing behind. **Removing** one stops its poller and
  deletes its file (the keys); the series it recorded stay (the Data
  dialog's Nodes tab deletes those).
* **Migration**: the single-source files of the first version,
  `config/ambient_weather.json` and `config/wunderground.json`, become
  `config/sources/ambient.json` / `wunderground.json` on first load (type
  added, the old file removed), so an install that had a station connected
  keeps recording it.
* A file that isn't valid JSON is listed with its error (under the type its
  id starts with) and never overwritten; removing it deletes it.
"""
import json
import os
import re
import threading
import time
from typing import Callable, Dict, List, Optional

from timeseries.ambient import AmbientSource
from timeseries.station_source import _ROOT, SourceError, StationSource
from timeseries.wunderground import WundergroundSource

TYPES: Dict[str, type] = {'ambient': AmbientSource, 'wunderground': WundergroundSource}
LEGACY = {'ambient': 'ambient_weather.json', 'wunderground': 'wunderground.json'}
ID_RE = re.compile(r'^[a-z][a-z0-9]*(-[0-9]+)?$')


def _order(src: StationSource):
    m = re.search(r'-(\d+)$', src.source_id)
    return (list(TYPES).index(src.TYPE), int(m.group(1)) if m else 1, src.source_id)


class SourceRegistry:
    def __init__(self, db: Callable, directory: Optional[str] = None, legacy_dir: Optional[str] = None,
                 clock: Callable[[], float] = time.time):
        self._db = db
        default = os.path.join(_ROOT, 'config', 'sources')
        self.directory = directory or os.environ.get('COCKPIT_SOURCES_DIR') or default
        self.legacy_dir = legacy_dir if legacy_dir is not None else (
            os.path.join(_ROOT, 'config') if self.directory == default else None)
        self.clock = clock
        self._sources: Dict[str, StationSource] = {}
        self._reserved = set()               # ids being created (their keys are being tried)
        self._lock = threading.Lock()
        self._started = False

    def _path(self, source_id: str) -> str:
        return os.path.join(self.directory, f'{source_id}.json')

    def _make(self, kind: str, source_id: str) -> StationSource:
        src = TYPES[kind](self._db, self._path(source_id), source_id=source_id, clock=self.clock)
        return src

    # ------------------------------------------------------------ load
    def migrate(self):
        """The first version's one file per type → config/sources/<type>.json."""
        if not self.legacy_dir:
            return
        for kind, name in LEGACY.items():
            old = os.path.join(self.legacy_dir, name)
            new = self._path(kind)
            if not os.path.exists(old) or os.path.exists(new):
                continue
            try:
                with open(old) as f:
                    cfg = json.load(f)
            except (OSError, ValueError) as e:
                print(f'Sources: left {old} alone, it isn’t valid JSON ({e})')
                continue
            if not isinstance(cfg, dict):
                continue
            src = self._make(kind, kind)
            src._write(cfg)                 # adds the type, 0600, atomic
            os.remove(old)
            print(f'Sources: moved {old} to {new}')

    def load(self) -> 'SourceRegistry':
        self.migrate()
        found = {}
        try:
            names = sorted(os.listdir(self.directory))
        except FileNotFoundError:
            names = []
        for fn in names:
            if not fn.endswith('.json'):
                continue
            sid = fn[:-5]
            if not ID_RE.match(sid):
                continue
            try:
                with open(os.path.join(self.directory, fn)) as f:
                    kind = json.load(f).get('type')
            except (OSError, ValueError, AttributeError):
                kind = None                 # broken: listed under the type its id names, with the error
            if kind not in TYPES:
                kind = sid.split('-')[0]
            if kind in TYPES:
                found[sid] = self._make(kind, sid)
        with self._lock:
            self._sources = found
        return self

    def start(self):
        with self._lock:
            self._started = True
            sources = list(self._sources.values())
        for src in sources:
            src.start()

    # ------------------------------------------------------------ the list
    def list(self) -> List[StationSource]:
        with self._lock:
            return sorted(self._sources.values(), key=_order)

    def get(self, source_id: str) -> Optional[StationSource]:
        with self._lock:
            return self._sources.get(source_id)

    def _new_id(self, kind: str) -> str:
        n = 1
        while True:
            sid = kind if n == 1 else f'{kind}-{n}'
            if sid not in self._sources and sid not in self._reserved and not os.path.exists(self._path(sid)):
                return sid
            n += 1

    def create(self, kind, body: dict) -> StationSource:
        """A new source of `kind`, set up from a connect form's body (keys, a
        station for Weather Underground, a name). Raises SourceError, saving
        nothing, if the service refuses or something's missing."""
        if kind not in TYPES:
            raise SourceError('Unknown kind of source')
        if not isinstance(body, dict):
            raise SourceError('Expected a JSON object')
        with self._lock:                     # not held while the keys are tried (a network call)
            sid = self._new_id(kind)
            self._reserved.add(sid)
        src = self._make(kind, sid)
        try:
            src.update({k: v for k, v in body.items() if k != 'type'})
            if not src.status()['configured']:
                raise SourceError(src.CONNECT_HINT)
        except Exception:
            self._discard(src)
            with self._lock:
                self._reserved.discard(sid)
            raise
        with self._lock:
            self._reserved.discard(sid)
            self._sources[sid] = src
            started = self._started
        if started:
            src.start()
        return src

    @staticmethod
    def _discard(src: StationSource):
        try:
            os.remove(src.config_path)
        except FileNotFoundError:
            pass

    def remove(self, source_id: str) -> bool:
        """Stop a source and delete its file (its keys). Its series stay."""
        with self._lock:
            src = self._sources.pop(source_id, None)
        if src is None:
            return False
        src.stop()
        self._discard(src)
        return True


_registry: Optional[SourceRegistry] = None
_registry_lock = threading.Lock()


def get_registry() -> SourceRegistry:
    global _registry
    with _registry_lock:
        if _registry is None:
            from timeseries.routes import get_timeseries_db
            _registry = SourceRegistry(get_timeseries_db).load()
        return _registry


def set_registry(registry: Optional[SourceRegistry]):
    global _registry
    _registry = registry


def start_sources():
    get_registry().start()
