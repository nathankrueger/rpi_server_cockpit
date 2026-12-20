"""
Data management for the timeseries database: node rename / merge, range
clearing, retention pruning, backups and an operation journal.

Design rules (each one is load-bearing; see tests/test_data_maintenance.py):

* **Short transactions.** Rows are moved / deleted in time-ordered chunks of
  CHUNK_ROWS, one transaction each (tens of ms), so sensor ingest, which
  writes from the event loop, is never blocked for long.
* **Idempotent, resumable operations.** Every operation can be re-run from
  the start and converges to the same result: a move only ever touches rows
  still under the source id, a delete only rows still in range. A crash
  mid-operation is therefore repaired by running it again, which the journal
  does at the next start (once; a second failure is left for a human).
* **Journal first.** An operation's full plan is appended (and fsynced) to
  the journal before any row changes, then its outcome.
* **One backup.** Before a destructive manual operation the database is
  copied, after checking the disk has room, to a temp file, verified with
  `PRAGMA quick_check`, then atomically renamed over the single backup file,
  so there is only ever the live database and the backup of the state before
  the latest change.
* **Merges keep the target's value** where both series have a sample at the
  same timestamp (the target is the live, newer name); dropped duplicates are
  counted and reported.

Node model (matches the sensor gateway, data_log/utils/protocol.py): an
external series' first tag is its node name and its id is
`slug(node) + '_' + rest`, where slug() lowercases and maps space/dash to '_'.
"""
import json
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from typing import Callable, Dict, List, Optional

from timeseries.db import identity_from_tags
from timeseries.derived import remap_inputs

CHUNK_ROWS = 2000
NODE_NAME_RE = re.compile(r'^[A-Za-z0-9 _-]{1,32}$')
JOURNAL_KEEP = 500          # journal lines kept when the file is compacted
BACKUP_MARGIN = 1.15        # free space needed: db size * margin + BACKUP_SLACK
BACKUP_SLACK = 512 * 1024 * 1024
DAY = 86400.0


def real_lock():
    """A real OS lock even under eventlet: maintenance runs in worker (tpool)
    threads, where eventlet's green locks must not be used."""
    try:
        from eventlet import patcher
        if patcher.is_monkey_patched('thread'):
            return patcher.original('threading').Lock()
    except ImportError:
        pass
    return threading.Lock()


class DataError(ValueError):
    """A request that can't be done as asked (shown to the user)."""


def slug(name: str) -> str:
    """Series-id form of a node name (gateway's sensor_id_part)."""
    return name.lower().replace(' ', '_').replace('-', '_')


def clean_node_name(name) -> str:
    if not isinstance(name, str):
        raise DataError('Name must be text')
    name = ' '.join(name.split())
    if not NODE_NAME_RE.match(name):
        raise DataError('Names are 1-32 letters, digits, spaces, - or _')
    return name


class Maintenance:
    """All maintenance operations on one database file."""

    def __init__(self, db_path: str, journal_path: Optional[str] = None, backup_path: Optional[str] = None,
                 is_builtin: Callable[[str], bool] = lambda sid: False, chunk_rows: int = CHUNK_ROWS):
        self.db_path = db_path
        base = os.path.splitext(db_path)[0] if db_path.endswith('.db') else db_path
        self.journal_path = journal_path or base + '.journal.jsonl'
        self.backup_path = backup_path or db_path + '.bak'
        self.is_builtin = is_builtin
        self.chunk_rows = chunk_rows
        self._journal_lock = real_lock()
        self._ensure_schema()

    # ------------------------------------------------------------ plumbing
    def connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA busy_timeout = 30000')
        # Durable against a process crash (WAL); a power cut can lose the last
        # chunk, which a resumed operation simply redoes.
        conn.execute('PRAGMA synchronous = NORMAL')
        return conn

    @staticmethod
    def _commit_chunk(conn):
        """Commit one chunk and checkpoint the WAL ourselves (PASSIVE: never waits on
        anyone). Otherwise the log grows during a long run and whichever connection
        commits next past the auto-checkpoint threshold - usually sensor ingest - pays
        for copying our pages, which showed up as ~1s ingest stalls."""
        conn.execute('COMMIT')
        conn.execute('PRAGMA wal_checkpoint(PASSIVE)')

    def _ensure_schema(self):
        conn = self.connect()
        try:
            conn.execute('''CREATE TABLE IF NOT EXISTS retention_policies (
                scope TEXT PRIMARY KEY,          -- '*', 'node:<name>' or 'series:<id>'
                max_age_days REAL                -- NULL = keep forever
            )''')
            conn.execute('''CREATE TABLE IF NOT EXISTS series_renames (
                seq INTEGER PRIMARY KEY AUTOINCREMENT,
                old_id TEXT NOT NULL,
                new_id TEXT NOT NULL,
                op_id TEXT,
                at REAL NOT NULL
            )''')
        finally:
            conn.close()

    # ------------------------------------------------------------ journal
    def journal(self, op_id: str, event: str, **fields):
        entry = {'op_id': op_id, 'event': event, 'at': time.time(), **fields}
        line = json.dumps(entry, default=str)
        with self._journal_lock:
            with open(self.journal_path, 'a') as f:
                f.write(line + '\n')
                f.flush()
                os.fsync(f.fileno())
        return entry

    def read_journal(self) -> List[dict]:
        try:
            with open(self.journal_path) as f:
                out = []
                for line in f:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue  # a torn final line from a crash
                return out
        except FileNotFoundError:
            return []

    def operations(self, limit: int = 100) -> List[dict]:
        """Journal folded into one record per operation, newest first."""
        ops: Dict[str, dict] = {}
        for e in self.read_journal():
            op = ops.setdefault(e['op_id'], {'op_id': e['op_id'], 'events': []})
            op['events'].append(e['event'])
            if e['event'] == 'start':
                op.update(kind=e.get('kind'), title=e.get('title'), started=e['at'], plan=e.get('plan'),
                          backup=e.get('backup'), status='running')
            elif e['event'] in ('done', 'failed', 'interrupted'):
                op.update(status=e['event'], finished=e['at'], result=e.get('result'), error=e.get('error'))
            elif e['event'] == 'resumed':
                op['resumed'] = True
        return sorted(ops.values(), key=lambda o: -(o.get('started') or 0))[:limit]

    def compact_journal(self):
        """Keep the newest JOURNAL_KEEP lines (whole operations stay intact enough to read)."""
        with self._journal_lock:
            lines = []
            try:
                with open(self.journal_path) as f:
                    lines = f.readlines()
            except FileNotFoundError:
                return
            if len(lines) <= JOURNAL_KEEP:
                return
            tmp = self.journal_path + '.tmp'
            with open(tmp, 'w') as f:
                f.writelines(lines[-JOURNAL_KEEP:])
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.journal_path)

    def incomplete_operations(self) -> List[dict]:
        return [o for o in self.operations(limit=10_000) if o.get('status') == 'running']

    # ------------------------------------------------------------ inventory
    def external_series(self, conn=None) -> Dict[str, dict]:
        own = conn is None
        conn = conn or self.connect()
        try:
            rows = conn.execute('SELECT id, name, units, category, tags, description, gateway, node, node_id FROM external_timeseries').fetchall()
        finally:
            if own:
                conn.close()
        out = {}
        for r in rows:
            try:
                tags = json.loads(r['tags'] or '[]')
            except ValueError:
                tags = []
            tags = tags if isinstance(tags, list) else []
            node, node_id = r['node'], r['node_id']
            if node is None or node_id is None:
                # Registered since startup by a client that sends no identity (an
                # older gateway): the same tag-layout rule the startup backfill uses.
                ident = identity_from_tags(r['id'], tags)
                if ident:
                    node, node_id = node or ident[0], node_id or ident[1]
            out[r['id']] = {'id': r['id'], 'name': r['name'], 'units': r['units'], 'category': r['category'],
                            'tags': tags, 'description': r['description'],
                            'gateway': r['gateway'], 'node': node, 'node_id': node_id}
        return out

    @staticmethod
    def node_of(meta: dict) -> Optional[str]:
        """The node a gateway series belongs to: the `node` the gateway sent (else, for
        clients that don't send it, its first tag), when its id is built from it."""
        node = meta.get('node')
        if isinstance(node, str) and node and meta['id'].startswith(slug(node) + '_'):
            return node
        tags = meta.get('tags') or []
        if not tags or not isinstance(tags[0], str):
            return None
        node = tags[0]
        return node if meta['id'].startswith(slug(node) + '_') else None

    def series_ids(self, conn=None) -> List[str]:
        """Distinct series ids with data, by skip-scanning the index: O(series * log rows),
        milliseconds, where SELECT DISTINCT would read all ~17M index entries."""
        own = conn is None
        conn = conn or self.connect()
        try:
            rows = conn.execute('''WITH RECURSIVE ids(id) AS (
                                       SELECT MIN(timeseries_id) FROM timeseries_data
                                       UNION ALL
                                       SELECT (SELECT MIN(timeseries_id) FROM timeseries_data WHERE timeseries_id > ids.id)
                                       FROM ids WHERE ids.id IS NOT NULL)
                                   SELECT id FROM ids WHERE id IS NOT NULL''').fetchall()
            return [r[0] for r in rows]
        finally:
            if own:
                conn.close()

    def series_stats(self) -> Dict[str, dict]:
        """{series_id: {count, first, last}} for every series with data (one index scan)."""
        conn = self.connect()
        try:
            rows = conn.execute('''SELECT timeseries_id AS id, COUNT(*) AS n, MIN(timestamp) AS first, MAX(timestamp) AS last
                                   FROM timeseries_data GROUP BY timeseries_id''').fetchall()
            return {r['id']: {'count': r['n'], 'first': r['first'], 'last': r['last']} for r in rows}
        finally:
            conn.close()

    def nodes(self, stats: Optional[dict] = None) -> List[dict]:
        stats = stats if stats is not None else self.series_stats()
        groups: Dict[str, dict] = {}
        for sid, meta in self.external_series().items():
            node = self.node_of(meta)
            if not node:
                continue
            g = groups.setdefault(node, {'name': node, 'slug': slug(node), 'series': [], 'count': 0,
                                         'first': None, 'last': None, 'radios': set(), 'gateway': meta.get('gateway')})
            st = stats.get(sid, {})
            g['series'].append(sid)
            g['count'] += st.get('count', 0)
            if st.get('first') is not None:
                g['first'] = st['first'] if g['first'] is None else min(g['first'], st['first'])
                g['last'] = st['last'] if g['last'] is None else max(g['last'], st['last'])
            if meta.get('node_id'):
                g['radios'].add(meta['node_id'])  # sent by the gateway (or backfilled from its tag layout)
        out = []
        for g in groups.values():
            # radios: every radio id behind the node (normally one); radio_ids: the ones
            # worth showing, i.e. differing from the name (an unaliased node IS its radio id)
            g['radios'] = sorted(g['radios'])
            g['radio_ids'] = [r for r in g['radios'] if r != g['name']]
            g['series'].sort()
            out.append(g)
        return sorted(out, key=lambda g: g['name'].lower())

    # ------------------------------------------------------------ rename / merge
    def plan_rename(self, from_name: str, to_name: str) -> dict:
        """What renaming node `from_name` to `to_name` would do (no changes made)."""
        to_name = clean_node_name(to_name)
        conn = self.connect()
        try:
            metas = self.external_series(conn)
            src = {sid: m for sid, m in metas.items() if self.node_of(m) == from_name}
            if not src:
                raise DataError(f'No node named “{from_name}”')
            if to_name == from_name:
                raise DataError('That is already its name')
            from_slug, to_slug = slug(from_name), slug(to_name)
            moves, problems = [], []
            target_nodes = {self.node_of(m) for m in metas.values()} - {None}
            for sid in sorted(src):
                meta = src[sid]
                rest = sid[len(from_slug) + 1:]
                to_id = f'{to_slug}_{rest}'
                new_name = to_name + meta['name'][len(from_name):] if meta['name'].startswith(from_name) else meta['name']
                target = metas.get(to_id) if to_id != sid else None
                if self.is_builtin(to_id):
                    problems.append(f'{to_id} is a built-in series')
                if target and target['units'] != meta['units']:
                    problems.append(f'{meta["name"]} ({meta["units"]}) and {target["name"]} ({target["units"]}) have different units')
                n = conn.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ?', (sid,)).fetchone()[0]
                overlap = 0
                if target and to_id != sid:
                    overlap = conn.execute('''SELECT COUNT(*) FROM timeseries_data a
                                              JOIN timeseries_data b ON b.timeseries_id = ? AND b.timestamp = a.timestamp
                                              WHERE a.timeseries_id = ?''', (to_id, sid)).fetchone()[0]
                last = conn.execute('SELECT MAX(timestamp) FROM timeseries_data WHERE timeseries_id = ?', (sid,)).fetchone()[0]
                moves.append({'from_id': sid, 'to_id': to_id, 'from_name': meta['name'], 'to_name': new_name,
                              'units': meta['units'], 'samples': n, 'overlap': overlap, 'last': last,
                              'kind': 'relabel' if to_id == sid else ('merge' if target else 'rename')})
            # Merging two different radios is allowed (a replaced sensor), but it's
            # also exactly how a mix-up happens, so say so loudly.
            from_radios = sorted({m['node_id'] for m in src.values() if m.get('node_id')})
            to_radios = sorted({m['node_id'] for m in metas.values() if self.node_of(m) == to_name and m.get('node_id')})
            warnings = []
            if from_radios and to_radios and not set(from_radios) & set(to_radios):
                warnings.append(f'Different radios: {from_name} is radio {", ".join(from_radios)}, '
                                f'{to_name} is radio {", ".join(to_radios)}')
            return {
                'from': from_name, 'to': to_name, 'merge_into_existing': to_name in target_nodes,
                'from_radios': from_radios, 'to_radios': to_radios, 'warnings': warnings,
                'moves': moves, 'problems': problems,
                'samples': sum(m['samples'] for m in moves),
                'overlap': sum(m['overlap'] for m in moves),
                'last_sample': max((m['last'] or 0) for m in moves) or None,
            }
        finally:
            conn.close()

    def _move_series_rows(self, conn, from_id: str, to_id: str, progress=None, until: Optional[float] = None) -> dict:
        """Move rows of from_id (all, or those with timestamp <= until) to to_id in time-ordered
        chunks; target wins on duplicate timestamps."""
        moved = dropped = 0
        lo = None
        while True:
            conds, args = ['timeseries_id = ?'], [from_id]
            if lo is not None:
                conds.append('timestamp > ?')
                args.append(lo)
            if until is not None:
                conds.append('timestamp <= ?')
                args.append(until)
            where = ' AND '.join(conds)
            # Upper bound of this chunk: the chunk_rows-th next timestamp (or the last one)
            row = conn.execute(f'SELECT timestamp FROM timeseries_data WHERE {where} ORDER BY timestamp '
                               f'LIMIT 1 OFFSET {self.chunk_rows - 1}', args).fetchone()
            if row is None:
                row = conn.execute(f'SELECT MAX(timestamp) FROM timeseries_data WHERE {where}', args).fetchone()
                if row is None or row[0] is None:
                    break
            hi = row[0]
            rng = where + ' AND timestamp <= ?'
            rargs = (*args, hi)
            conn.execute('BEGIN IMMEDIATE')
            try:
                cur = conn.execute(f'UPDATE OR IGNORE timeseries_data SET timeseries_id = ? WHERE {rng}', (to_id, *rargs))
                moved += cur.rowcount
                # what's left in range collided with a target sample at the same timestamp
                cur = conn.execute(f'DELETE FROM timeseries_data WHERE {rng}', rargs)
                dropped += cur.rowcount
                self._commit_chunk(conn)
            except BaseException:
                if conn.in_transaction:  # a failed COMMIT may already have rolled back
                    conn.execute('ROLLBACK')
                raise
            lo = hi
            if progress:
                progress(moved + dropped)
        return {'moved': moved, 'dropped_duplicates': dropped}

    def execute_rename(self, plan: dict, op_id: str, progress: Optional[Callable] = None) -> dict:
        """Apply a plan from plan_rename(). Idempotent: safe to re-run after a crash."""
        if plan.get('problems'):
            raise DataError('; '.join(plan['problems']))
        conn = self.connect()
        total = max(1, plan.get('samples') or 1)
        done_rows = 0
        result = {'moved': 0, 'dropped_duplicates': 0, 'series': []}
        try:
            for mv in plan['moves']:
                base = done_rows
                if mv['to_id'] != mv['from_id']:
                    r = self._move_series_rows(conn, mv['from_id'], mv['to_id'],
                                               progress=(lambda n, b=base: progress and progress(min(1.0, (b + n) / total))))
                    # Rows that arrived under the old id while we worked (a still-live
                    # source): sweep a couple more times, then report what's left.
                    for _ in range(2):
                        left = conn.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ?', (mv['from_id'],)).fetchone()[0]
                        if not left:
                            break
                        more = self._move_series_rows(conn, mv['from_id'], mv['to_id'])
                        r = {k: r[k] + more[k] for k in r}
                    result['moved'] += r['moved']
                    result['dropped_duplicates'] += r['dropped_duplicates']
                    done_rows += mv['samples']
                self._rewrite_metadata(conn, mv, plan, op_id)
                result['series'].append({'from_id': mv['from_id'], 'to_id': mv['to_id'], **({} if mv['to_id'] == mv['from_id'] else r)})
            self._rename_policy(conn, f'node:{plan["from"]}', f'node:{plan["to"]}')
            return result
        finally:
            conn.close()

    # ------------------------------------------------------------ split (move history up to a time)
    def plan_split(self, from_name: str, to_name: str, until: float) -> dict:
        """Move node `from_name`'s samples with timestamp <= `until` into the matching series of
        existing node `to_name` (same measures); later samples stay. Undoes a merge into the wrong
        node when the two radios' histories don't overlap in time. No changes made."""
        if isinstance(until, bool) or not isinstance(until, (int, float)):
            raise DataError('`until` must be a timestamp')
        conn = self.connect()
        try:
            metas = self.external_series(conn)
            src = {sid: m for sid, m in metas.items() if self.node_of(m) == from_name}
            if not src:
                raise DataError(f'No node named “{from_name}”')
            if not any(self.node_of(m) == to_name for m in metas.values()):
                raise DataError(f'No node named “{to_name}”')
            if to_name == from_name:
                raise DataError('Pick a different node')
            moves, problems = [], []
            for sid in sorted(src):
                to_id = f'{slug(to_name)}_{sid[len(slug(from_name)) + 1:]}'
                target = metas.get(to_id)
                n = conn.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ? AND timestamp <= ?', (sid, until)).fetchone()[0]
                if not target:
                    if n:
                        problems.append(f'{to_name} has no series {to_id} for {src[sid]["name"]}')
                    continue
                if target['units'] != src[sid]['units']:
                    problems.append(f'{src[sid]["name"]} ({src[sid]["units"]}) and {target["name"]} ({target["units"]}) have different units')
                overlap = conn.execute('''SELECT COUNT(*) FROM timeseries_data a
                                          JOIN timeseries_data b ON b.timeseries_id = ? AND b.timestamp = a.timestamp
                                          WHERE a.timeseries_id = ? AND a.timestamp <= ?''', (to_id, sid, until)).fetchone()[0]
                moves.append({'from_id': sid, 'to_id': to_id, 'samples': n, 'overlap': overlap})
        finally:
            conn.close()
        return {'from': from_name, 'to': to_name, 'until': until, 'moves': moves, 'problems': problems,
                'samples': sum(m['samples'] for m in moves), 'overlap': sum(m['overlap'] for m in moves)}

    def execute_split(self, plan: dict, op_id: str = '', progress: Optional[Callable] = None) -> dict:
        """Apply plan_split(). Idempotent: only rows still under the source id and <= until move."""
        if plan.get('problems'):
            raise DataError('; '.join(plan['problems']))
        conn = self.connect()
        total, done = max(1, plan.get('samples') or 1), 0
        result = {'moved': 0, 'dropped_duplicates': 0, 'series': []}
        try:
            for mv in plan['moves']:
                base = done
                r = self._move_series_rows(conn, mv['from_id'], mv['to_id'], until=plan['until'],
                                           progress=(lambda n, b=base: progress and progress(min(1.0, (b + n) / total))))
                done += mv['samples']
                result['moved'] += r['moved']
                result['dropped_duplicates'] += r['dropped_duplicates']
                result['series'].append({'from_id': mv['from_id'], 'to_id': mv['to_id'], **r})
            return result
        finally:
            conn.close()

    # ------------------------------------------------------------ extract (move an exact set of samples)
    def execute_extract(self, plan: dict, op_id: str = '', progress: Optional[Callable] = None) -> dict:
        """Move exactly the listed samples of each series to another series, registering that
        series' metadata if it doesn't exist. For undoing a merge whose samples interleave in
        time with the target's own, so no time bound separates them: the exact timestamps come
        from a backup taken before the merge and are journaled in the plan.

        plan = {'moves': [{'from_id', 'to_id', 'timestamps': [...], 'meta': {name, units,
        category, tags, description, gateway, node, node_id}}], 'samples': n}
        Idempotent: only rows still under from_id at a listed timestamp move; the target keeps
        its own value at a timestamp it already has (counted as dropped)."""
        conn = self.connect()
        total, done = max(1, plan.get('samples') or 1), 0
        result = {'moved': 0, 'dropped_duplicates': 0, 'series': []}
        try:
            for mv in plan['moves']:
                meta = mv['meta']
                conn.execute('BEGIN IMMEDIATE')
                try:
                    conn.execute('''INSERT OR IGNORE INTO external_timeseries
                                    (id, name, units, category, tags, description, gateway, node, node_id)
                                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                                 (mv['to_id'], meta['name'], meta['units'], meta.get('category', 'External'),
                                  json.dumps(meta.get('tags') or []), meta.get('description', ''), meta.get('gateway'),
                                  meta.get('node'), meta.get('node_id')))
                    conn.execute('COMMIT')
                except BaseException:
                    if conn.in_transaction:
                        conn.execute('ROLLBACK')
                    raise
                ts = sorted(mv['timestamps'])
                moved = dropped = 0
                for i in range(0, len(ts), self.chunk_rows):
                    part = ts[i:i + self.chunk_rows]
                    marks = ','.join('?' * len(part))
                    conn.execute('BEGIN IMMEDIATE')
                    try:
                        moved += conn.execute(f'UPDATE OR IGNORE timeseries_data SET timeseries_id = ? '
                                              f'WHERE timeseries_id = ? AND timestamp IN ({marks})',
                                              (mv['to_id'], mv['from_id'], *part)).rowcount
                        dropped += conn.execute(f'DELETE FROM timeseries_data WHERE timeseries_id = ? AND timestamp IN ({marks})',
                                                (mv['from_id'], *part)).rowcount
                        self._commit_chunk(conn)
                    except BaseException:
                        if conn.in_transaction:
                            conn.execute('ROLLBACK')
                        raise
                    done += len(part)
                    if progress:
                        progress(min(1.0, done / total))
                result['moved'] += moved
                result['dropped_duplicates'] += dropped
                result['series'].append({'from_id': mv['from_id'], 'to_id': mv['to_id'], 'moved': moved, 'dropped_duplicates': dropped})
            return result
        finally:
            conn.close()

    def _rewrite_metadata(self, conn, mv: dict, plan: dict, op_id: str):
        metas = self.external_series(conn)
        src = metas.get(mv['from_id'])
        dst = metas.get(mv['to_id']) if mv['to_id'] != mv['from_id'] else None
        conn.execute('BEGIN IMMEDIATE')
        try:
            if mv['to_id'] == mv['from_id']:
                if src:  # relabel only (same id): new display name + first tag
                    tags = [plan['to']] + [t for t in src['tags'][1:] if t != plan['to']]
                    if plan['from'] not in tags:
                        tags.append(plan['from'])
                    conn.execute('UPDATE external_timeseries SET name = ?, tags = ?, node = ? WHERE id = ?',
                                 (mv['to_name'], json.dumps(tags), plan['to'], mv['from_id']))
            elif dst:
                # merge: the live target keeps its metadata; remember the old name as a tag
                if plan['from'] not in dst['tags']:
                    conn.execute('UPDATE external_timeseries SET tags = ? WHERE id = ?',
                                 (json.dumps(dst['tags'] + [plan['from']]), mv['to_id']))
                conn.execute('DELETE FROM external_timeseries WHERE id = ?', (mv['from_id'],))
            elif src:
                tags = [plan['to']] + [t for t in src['tags'][1:] if t != plan['to']]
                if plan['from'] not in tags:
                    tags.append(plan['from'])
                # the series keeps its radio id under its new name
                conn.execute('''INSERT OR REPLACE INTO external_timeseries (id, name, units, category, tags, description, gateway, node, node_id)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)''',
                             (mv['to_id'], mv['to_name'], src['units'], src['category'], json.dumps(tags),
                              src['description'], src['gateway'], plan['to'], src.get('node_id')))
                conn.execute('DELETE FROM external_timeseries WHERE id = ?', (mv['from_id'],))
            if mv['to_id'] != mv['from_id']:
                self._rename_policy(conn, f'series:{mv["from_id"]}', f'series:{mv["to_id"]}', in_txn=True)
                # formula series that used the old id follow it (timeseries/derived.py)
                remap_inputs(conn, mv['from_id'], mv['to_id'])
                already = conn.execute('SELECT 1 FROM series_renames WHERE old_id = ? AND new_id = ? AND op_id = ?',
                                       (mv['from_id'], mv['to_id'], op_id)).fetchone()
                if not already:
                    conn.execute('INSERT INTO series_renames (old_id, new_id, op_id, at) VALUES (?, ?, ?, ?)',
                                 (mv['from_id'], mv['to_id'], op_id, time.time()))
            conn.execute('COMMIT')
        except BaseException:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise

    def renames_since(self, seq: int = 0) -> List[dict]:
        conn = self.connect()
        try:
            rows = conn.execute('SELECT seq, old_id, new_id, at FROM series_renames WHERE seq > ? ORDER BY seq', (seq,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    # ------------------------------------------------------------ clearing
    def count_range(self, series_ids: List[str], start: Optional[float], end: Optional[float]) -> int:
        conn = self.connect()
        try:
            total = 0
            for sid in series_ids:
                total += conn.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ? AND timestamp >= ? AND timestamp <= ?',
                                      (sid, start if start is not None else float('-inf'),
                                       end if end is not None else float('inf'))).fetchone()[0]
            return total
        finally:
            conn.close()

    def _delete_range(self, conn, sid: str, start: Optional[float], end: Optional[float], progress=None) -> int:
        """Delete sid's rows with start <= timestamp <= end, oldest first, in chunks."""
        lo = start if start is not None else float('-inf')
        hi_limit = end if end is not None else float('inf')
        deleted = 0
        while True:
            row = conn.execute(f'''SELECT timestamp FROM timeseries_data
                                   WHERE timeseries_id = ? AND timestamp >= ? AND timestamp <= ?
                                   ORDER BY timestamp LIMIT 1 OFFSET {self.chunk_rows - 1}''', (sid, lo, hi_limit)).fetchone()
            hi = row[0] if row else hi_limit
            conn.execute('BEGIN IMMEDIATE')
            try:
                cur = conn.execute('DELETE FROM timeseries_data WHERE timeseries_id = ? AND timestamp >= ? AND timestamp <= ?',
                                   (sid, lo, hi))
                deleted += cur.rowcount
                self._commit_chunk(conn)
            except BaseException:
                if conn.in_transaction:  # a failed COMMIT may already have rolled back
                    conn.execute('ROLLBACK')
                raise
            if progress:
                progress(deleted)
            if row is None or hi >= hi_limit:
                break
            lo = hi
        return deleted

    def clear_range(self, series_ids: List[str], start: Optional[float], end: Optional[float], progress=None) -> dict:
        if start is not None and end is not None and start > end:
            raise DataError('The start must be before the end')
        conn = self.connect()
        try:
            total = max(1, self.count_range(series_ids, start, end))
            done, per = 0, {}
            for sid in series_ids:
                base = done
                n = self._delete_range(conn, sid, start, end,
                                       progress=(lambda k, b=base: progress and progress(min(1.0, (b + k) / total))))
                per[sid] = n
                done += n
            return {'deleted': done, 'series': per}
        finally:
            conn.close()

    def delete_series(self, series_ids: List[str], progress=None, extra_scopes=()) -> dict:
        """Remove all samples and the metadata of external series (and the given policy scopes)."""
        r = self.clear_range(series_ids, None, None, progress=progress)
        conn = self.connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            for sid in series_ids:
                # Samples a live sensor pushed after the chunked clear: few, and
                # without this they'd outlive their metadata as an orphan series.
                late = conn.execute('DELETE FROM timeseries_data WHERE timeseries_id = ?', (sid,)).rowcount
                r['deleted'] += late
                r['series'][sid] = r['series'].get(sid, 0) + late
                conn.execute('DELETE FROM external_timeseries WHERE id = ?', (sid,))
                conn.execute('DELETE FROM retention_policies WHERE scope = ?', (f'series:{sid}',))
            for scope in extra_scopes:
                conn.execute('DELETE FROM retention_policies WHERE scope = ?', (scope,))
            conn.execute('COMMIT')
        except Exception:
            if conn.in_transaction:
                conn.execute('ROLLBACK')
            raise
        finally:
            conn.close()
        return r

    # ------------------------------------------------------------ delete node
    def plan_delete_node(self, name) -> dict:
        """Everything deleting node `name` would remove (no changes made)."""
        if not isinstance(name, str) or not name:
            raise DataError('Name a node to delete')
        conn = self.connect()
        try:
            metas = self.external_series(conn)
            ids = sorted(sid for sid, m in metas.items() if self.node_of(m) == name)
            if not ids:
                raise DataError(f'No node named “{name}”')
            series = []
            for sid in ids:
                n, first, last = conn.execute('SELECT COUNT(*), MIN(timestamp), MAX(timestamp) FROM timeseries_data WHERE timeseries_id = ?',
                                              (sid,)).fetchone()
                series.append({'id': sid, 'name': metas[sid]['name'], 'units': metas[sid]['units'],
                               'samples': n, 'first': first, 'last': last})
        finally:
            conn.close()
        firsts = [s['first'] for s in series if s['first'] is not None]
        lasts = [s['last'] for s in series if s['last'] is not None]
        return {'name': name, 'series_ids': ids, 'series': series, 'samples': sum(s['samples'] for s in series),
                'first': min(firsts) if firsts else None, 'last': max(lasts) if lasts else None}

    def delete_node(self, name: str, series_ids: List[str], progress=None) -> dict:
        """Delete a node's series (samples + metadata) and its retention override.
        Idempotent: series already gone are simply no-ops on a re-run."""
        r = self.delete_series(series_ids, progress=progress, extra_scopes=(f'node:{name}',))
        return dict(r, node=name)

    # ------------------------------------------------------------ retention
    def get_policies(self) -> Dict[str, Optional[float]]:
        conn = self.connect()
        try:
            return {r['scope']: r['max_age_days'] for r in conn.execute('SELECT scope, max_age_days FROM retention_policies')}
        finally:
            conn.close()

    def set_policies(self, policies: Dict[str, Optional[float]]):
        """Replace all policies. Validated first, applied in one transaction."""
        clean = {}
        for scope, days in policies.items():
            if scope != '*' and not re.match(r'^(node|series):.{1,200}$', scope or ''):
                raise DataError(f'Bad policy scope: {scope!r}')
            if days is not None:
                if isinstance(days, bool) or not isinstance(days, (int, float)) or not (1 <= days <= 36500):
                    raise DataError(f'Retention for {scope} must be 1-36500 days or keep-forever')
            clean[scope] = days
        conn = self.connect()
        try:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute('DELETE FROM retention_policies')
            for scope, days in clean.items():
                if scope == '*' and days is None:
                    continue  # the default IS keep-forever
                conn.execute('INSERT INTO retention_policies (scope, max_age_days) VALUES (?, ?)', (scope, days))
            conn.execute('COMMIT')
        finally:
            conn.close()

    def _rename_policy(self, conn, old_scope: str, new_scope: str, in_txn: bool = False):
        if not in_txn:
            conn.execute('BEGIN IMMEDIATE')
        row = conn.execute('SELECT max_age_days FROM retention_policies WHERE scope = ?', (old_scope,)).fetchone()
        if row is not None:
            conn.execute('INSERT OR IGNORE INTO retention_policies (scope, max_age_days) VALUES (?, ?)', (new_scope, row[0]))
            conn.execute('DELETE FROM retention_policies WHERE scope = ?', (old_scope,))
        if not in_txn:
            conn.execute('COMMIT')

    def effective_retention(self, policies: Optional[dict] = None, series_ids: Optional[List[str]] = None) -> Dict[str, Optional[float]]:
        """{series_id: max_age_days | None}: series override > node override > default."""
        policies = self.get_policies() if policies is None else policies
        metas = self.external_series()
        ids = series_ids if series_ids is not None else self.series_ids()
        out = {}
        for sid in ids:
            node = self.node_of(metas[sid]) if sid in metas else None
            if f'series:{sid}' in policies:
                out[sid] = policies[f'series:{sid}']
            elif node and f'node:{node}' in policies:
                out[sid] = policies[f'node:{node}']
            else:
                out[sid] = policies.get('*')
        return out

    def plan_prune(self, now: Optional[float] = None, policies: Optional[dict] = None) -> List[dict]:
        """Per series, what pruning now would delete. Cheap when there's little to do
        (the nightly case): only index lookups until a series actually has old rows."""
        now = now or time.time()
        conn = self.connect()
        try:
            eff = self.effective_retention(policies=policies, series_ids=self.series_ids(conn))
            plan = []
            for sid, days in eff.items():
                if days is None:
                    continue
                cutoff = now - days * DAY
                first = conn.execute('SELECT MIN(timestamp) FROM timeseries_data WHERE timeseries_id = ?', (sid,)).fetchone()[0]
                if first is None or first >= cutoff:
                    continue
                n = conn.execute('SELECT COUNT(*) FROM timeseries_data WHERE timeseries_id = ? AND timestamp < ?',
                                 (sid, cutoff)).fetchone()[0]
                if n:
                    plan.append({'series_id': sid, 'max_age_days': days, 'cutoff': cutoff, 'samples': n})
            return plan
        finally:
            conn.close()

    def prune(self, now: Optional[float] = None, progress=None, plan: Optional[List[dict]] = None) -> dict:
        plan = plan if plan is not None else self.plan_prune(now)
        conn = self.connect()
        try:
            total = max(1, sum(p['samples'] for p in plan))
            done, per = 0, {}
            for p in plan:
                base = done
                # strictly older than the cutoff: delete [-inf, cutoff) as [-inf, cutoff - tiny]
                n = self._delete_range(conn, p['series_id'], None, p['cutoff'] - 1e-6,
                                       progress=(lambda k, b=base: progress and progress(min(1.0, (b + k) / total))))
                per[p['series_id']] = n
                done += n
            return {'deleted': done, 'series': per}
        finally:
            conn.close()

    # ------------------------------------------------------------ backups
    def backup_info(self) -> Optional[dict]:
        try:
            st = os.stat(self.backup_path)
        except FileNotFoundError:
            return None
        meta = {}
        try:
            with open(self.backup_path + '.json') as f:
                meta = json.load(f)
        except (OSError, ValueError):
            pass
        return {'path': self.backup_path, 'size': st.st_size, 'created': meta.get('created', st.st_mtime),
                'reason': meta.get('reason'), 'op_id': meta.get('op_id')}

    def disk_status(self) -> dict:
        db_size = os.path.getsize(self.db_path)
        for suffix in ('-wal',):
            try:
                db_size += os.path.getsize(self.db_path + suffix)
            except OSError:
                pass
        usage = shutil.disk_usage(os.path.dirname(os.path.abspath(self.db_path)))
        needed = int(db_size * BACKUP_MARGIN + BACKUP_SLACK)
        return {'db_size': db_size, 'free': usage.free, 'total': usage.total, 'backup_needs': needed,
                'can_backup': usage.free >= needed}

    def backup(self, reason: str = '', op_id: Optional[str] = None, progress=None) -> dict:
        """Consistent copy of the live DB to the single backup file (see module docstring)."""
        disk = self.disk_status()
        if not disk['can_backup']:
            raise DataError(f'Not enough disk space for a backup: need {disk["backup_needs"] / 1e9:.1f} GB free, '
                            f'have {disk["free"] / 1e9:.1f} GB')
        tmp = self.backup_path + '.tmp'
        if os.path.exists(tmp):
            os.remove(tmp)  # a previous attempt that died midway
        started = time.time()
        src = sqlite3.connect(self.db_path, timeout=30)
        try:
            dst = sqlite3.connect(tmp)
            try:
                def step(status, remaining, total):
                    if progress and total:
                        progress(min(0.95, (total - remaining) / total))
                # pages=-1 copies everything in one read transaction: a consistent
                # snapshot that a concurrent writer can't force to restart (WAL).
                src.backup(dst, pages=-1, progress=step)
                ok = dst.execute('PRAGMA quick_check').fetchone()[0]
                if ok != 'ok':
                    raise DataError(f'The new backup failed its integrity check ({ok}); kept the previous one')
            finally:
                dst.close()
        except BaseException:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
        finally:
            src.close()
        with open(tmp, 'rb+') as f:
            os.fsync(f.fileno())
        os.replace(tmp, self.backup_path)  # atomic: there is never more than one backup
        meta = {'created': time.time(), 'reason': reason, 'op_id': op_id, 'seconds': round(time.time() - started, 1)}
        with open(self.backup_path + '.json', 'w') as f:
            json.dump(meta, f)
        if progress:
            progress(1.0)
        return {**self.backup_info(), 'seconds': meta['seconds']}


def new_op_id() -> str:
    return time.strftime('%Y%m%d-%H%M%S') + '-' + uuid.uuid4().hex[:6]
