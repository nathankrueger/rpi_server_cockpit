#!/usr/bin/env python3
"""Benchmark data-maintenance operations on a COPY of the timeseries DB.

    .venv/bin/python scripts/bench_maintenance.py /path/to/copy.db [chunk_rows]

Never point this at the live database: it really renames and deletes. It
reports total time and the longest single write transaction (= the longest a
concurrent ingest write could wait), measured by a writer thread inserting
every 20ms the way the gateway does.
"""
import os
import sqlite3
import sys
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from timeseries.maintenance import Maintenance  # noqa: E402

db = sys.argv[1]
if os.path.abspath(db) == os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'timeseries.db')):
    sys.exit('refusing to benchmark the live database')
from timeseries.maintenance import CHUNK_ROWS  # noqa: E402
chunk = int(sys.argv[2]) if len(sys.argv) > 2 else CHUNK_ROWS
m = Maintenance(db, journal_path=db + '.journal', backup_path=db + '.bench-bak', chunk_rows=chunk)


class Writer(threading.Thread):
    """Stand-in for gateway ingest: one insert every 20ms; records each insert's latency."""
    def __init__(self):
        super().__init__(daemon=True)
        self.stop = False
        self.lat = []

    def run(self):
        conn = sqlite3.connect(db, timeout=30)
        i = 0
        while not self.stop:
            t = time.perf_counter()
            conn.execute('INSERT OR REPLACE INTO timeseries_data (timeseries_id, timestamp, value) VALUES (?, ?, ?)',
                         ('bench_writer', time.time() + i * 1e-6, 1.0))
            conn.commit()
            self.lat.append(time.perf_counter() - t)
            i += 1
            time.sleep(0.02)


def timed(label, fn):
    w = Writer()
    w.start()
    t = time.perf_counter()
    r = fn()
    dt = time.perf_counter() - t
    w.stop = True
    w.join()
    lat = sorted(w.lat)
    p99 = lat[int(len(lat) * 0.99)] if lat else 0
    print(f'{label:<42} {dt:7.2f}s   ingest wait: max {max(lat) * 1000:6.0f}ms  p99 {p99 * 1000:5.0f}ms  ({len(lat)} writes)')
    return r


print(f'chunk_rows={chunk}  db={os.path.getsize(db) / 1e9:.2f} GB')
stats = timed('series stats (all series)', m.series_stats)
plan = timed('plan rename ab01-4 -> Shop', lambda: m.plan_rename('ab01-4', 'Shop'))
print(f'   {plan["samples"]:,} samples, {plan["overlap"]:,} overlapping, moves: {[mv["kind"] for mv in plan["moves"]]}')
res = timed('execute rename/merge ab01-4 -> Shop', lambda: m.execute_rename(plan, 'bench'))
print(f'   moved {res["moved"]:,}, dropped duplicates {res["dropped_duplicates"]:,}')
m.set_policies({'*': 180})
pp = timed('plan prune (default 180 days)', m.plan_prune)
print(f'   would delete {sum(p["samples"] for p in pp):,} samples across {len(pp)} series')
pr = timed('prune (default 180 days)', lambda: m.prune(plan=pp))
print(f'   deleted {pr["deleted"]:,}')
again = timed('prune again (nothing to do: the nightly case)', m.prune)
print(f'   deleted {again["deleted"]:,}')
