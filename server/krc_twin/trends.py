"""Long-term condition data: per-bucket min/mean/max per signal, plus a health event log (SQLite).

Maintenance trends span weeks, so raw 20 Hz samples are aggregated into buckets (one minute by
default) as they arrive. Only Good, fresh, numeric values are stored; gaps stay gaps.
"""

from __future__ import annotations

import itertools
import json
import logging
import math
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

log = logging.getLogger(__name__)

SCHEMA = """
CREATE TABLE IF NOT EXISTS agg (
  signal TEXT NOT NULL, bucket INTEGER NOT NULL, n INTEGER NOT NULL,
  mean REAL NOT NULL, min REAL NOT NULL, max REAL NOT NULL,
  PRIMARY KEY (signal, bucket));
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, t REAL NOT NULL, level TEXT NOT NULL,
  scope TEXT NOT NULL, feature TEXT, message TEXT NOT NULL, data TEXT);
CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS events_t ON events(t);
"""


class TrendStore:
    def __init__(self, path: str | Path, bucket_s: float = 60.0, retention_days: int = 365) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.retention_days = retention_days
        # Writes happen on the event loop, so they may not wait long, and may never wait for a reader:
        # readers get their own connection (WAL lets both work at once).
        self._db = sqlite3.connect(self.path, check_same_thread=False, timeout=1.0)
        self._db.executescript(SCHEMA)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._lock = threading.Lock()
        self._rdb = sqlite3.connect(self.path, check_same_thread=False)
        self._rlock = threading.Lock()
        # Rows hold bucket numbers, so their time is only right with the bucket size they were written with.
        stored = self.get("bucket_s")
        if stored is None:
            self.put("bucket_s", bucket_s)
        elif stored != bucket_s:
            log.warning("%s was written with %s s buckets; keeping that instead of the configured %s s",
                        self.path, stored, bucket_s)
            bucket_s = stored
        self.bucket_s = bucket_s
        self._bucket: int | None = None
        self._acc: dict[str, list[float]] = {}   # signal -> [n, sum, min, max]
        self._last_prune = 0.0
        self.error: str | None = None            # why data is being lost; cleared by the next good write

    def close(self) -> None:
        try:
            self.flush()
        finally:
            self._rdb.close()
            self._db.close()

    # ---------------- writing ----------------

    def add(self, t: float, sample: dict[str, float]) -> None:
        b = int(t // self.bucket_s)
        if self._bucket is not None and b != self._bucket:
            try:
                self.flush()
            finally:   # if the disk refuses, this bucket becomes a gap; don't retry it on every sample
                self._acc, self._bucket = {}, b
        self._bucket = b
        for k, v in sample.items():
            a = self._acc.get(k)
            if a is None:
                self._acc[k] = [1, v, v, v]
            else:
                a[0] += 1
                a[1] += v
                a[2] = min(a[2], v)
                a[3] = max(a[3], v)

    def flush(self) -> None:
        if self._bucket is None or not self._acc:
            return
        rows = [(k, self._bucket, int(a[0]), a[1] / a[0], a[2], a[3]) for k, a in self._acc.items()]
        with self._lock, self._db:
            # upsert: a restart within the same bucket merges instead of failing
            self._db.executemany(
                """INSERT INTO agg(signal,bucket,n,mean,min,max) VALUES (?,?,?,?,?,?)
                   ON CONFLICT(signal,bucket) DO UPDATE SET
                     mean=(agg.mean*agg.n + excluded.mean*excluded.n)/(agg.n+excluded.n),
                     n=agg.n+excluded.n, min=MIN(agg.min,excluded.min), max=MAX(agg.max,excluded.max)""", rows)
        self._acc, self.error = {}, None
        if time.time() - self._last_prune > 3600:
            self.prune()

    def prune(self) -> None:
        cutoff = int((time.time() - self.retention_days * 86400) // self.bucket_s)
        names = self.signals()   # per signal, so the primary key finds the rows without a full scan
        with self._lock, self._db:
            self._db.executemany("DELETE FROM agg WHERE signal=? AND bucket<?", [(n, cutoff) for n in names])
            self._db.execute("DELETE FROM events WHERE t < ?", (time.time() - self.retention_days * 86400,))
        self._last_prune = time.time()

    def add_event(self, t: float, level: str, scope: str, feature: str | None, message: str,
                  data: dict[str, Any] | None = None) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO events(t,level,scope,feature,message,data) VALUES (?,?,?,?,?,?)",
                             (t, level, scope, feature, message, json.dumps(data or {})))

    def put(self, key: str, value: Any) -> None:
        with self._lock, self._db:
            self._db.execute("INSERT INTO kv(k,v) VALUES (?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                             (key, json.dumps(value)))

    def get(self, key: str) -> Any:
        with self._lock:
            row = self._db.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def delete(self, key: str) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM kv WHERE k=?", (key,))

    # ---------------- reading ----------------

    def signals(self) -> list[str]:
        # hops from name to name through the primary key; SELECT DISTINCT would read every row
        with self._rlock:
            return [r[0] for r in self._rdb.execute(
                """WITH RECURSIVE s(x) AS (SELECT MIN(signal) FROM agg
                   UNION ALL SELECT (SELECT MIN(signal) FROM agg WHERE signal > x) FROM s WHERE x IS NOT NULL)
                   SELECT x FROM s WHERE x IS NOT NULL""")]

    def _buckets_per_point(self, since: float, until: float, max_points: int) -> int:
        return max(1, math.ceil((until - since) / self.bucket_s / max_points))

    def point_s(self, since: float, until: float, max_points: int = 500) -> float:
        """Time covered by one point of ``series``; points further apart than this have a gap between them."""
        return self._buckets_per_point(since, until, max_points) * self.bucket_s

    def series(self, signal: str, since: float, until: float | None = None, max_points: int = 500) -> list[dict]:
        until = until or time.time()
        lo, hi = int(since // self.bucket_s), int(until // self.bucket_s)
        with self._rlock:
            rows = self._rdb.execute(
                "SELECT bucket,n,mean,min,max FROM agg WHERE signal=? AND bucket BETWEEN ? AND ? ORDER BY bucket",
                (signal, lo, hi)).fetchall()
        # include the bucket still being filled, so the newest point is visible
        a = self._acc.get(signal)
        if a and self._bucket is not None and lo <= self._bucket <= hi:
            rows = [r for r in rows if r[0] != self._bucket] + [(self._bucket, a[0], a[1] / a[0], a[2], a[3])]
        # group by time, not by row count: rows on either side of an outage must not be averaged together
        step = self._buckets_per_point(since, until, max_points)
        out = []
        for k, group in itertools.groupby(rows, key=lambda r: r[0] // step):
            chunk = list(group)
            n = sum(r[1] for r in chunk)
            out.append({"t": k * step * self.bucket_s, "mean": sum(r[2] * r[1] for r in chunk) / n,
                        "min": min(r[3] for r in chunk), "max": max(r[4] for r in chunk), "n": n})
        return out

    def events(self, since: float = 0, limit: int = 200) -> list[dict]:
        with self._rlock:
            rows = self._rdb.execute(
                "SELECT id,t,level,scope,feature,message,data FROM events WHERE t>=? ORDER BY t DESC LIMIT ?",
                (since, limit)).fetchall()
        return [{"id": r[0], "t": r[1], "level": r[2], "scope": r[3], "feature": r[4], "message": r[5],
                 "data": json.loads(r[6] or "{}")} for r in rows]
