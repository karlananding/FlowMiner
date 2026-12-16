"""SQLite storage with privacy guard and 14-day rolling retention.

Every write goes through :func:`privacy.sanitize_event` first, so nothing
sensitive ever lands on disk. One connection per :class:`Database`, guarded
by a lock so the collector threads can share it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

import appconfig
from privacy import sanitize_event

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp     REAL    NOT NULL,          -- unix epoch seconds
    ts_iso        TEXT    NOT NULL,          -- local ISO-8601, for humans
    source        TEXT    NOT NULL,          -- os | uia | clipboard | fs | chrome
    event_type    TEXT    NOT NULL,          -- FOCUS_CHANGE, UI_CLICK, CLIPBOARD_COPY, ...
    app_name      TEXT,
    window_title  TEXT,
    url           TEXT,
    control_type  TEXT,
    element_name  TEXT,
    text          TEXT,
    detail        TEXT,                      -- JSON blob for extra context
    redacted      INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_ts ON events(timestamp);
CREATE INDEX IF NOT EXISTS idx_events_type ON events(event_type);
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);
"""

COLUMNS = (
    "timestamp", "ts_iso", "source", "event_type", "app_name", "window_title",
    "url", "control_type", "element_name", "text", "detail", "redacted",
)

MAX_TEXT = 20_000  # hard cap per field to keep the DB sane
DAY = 86_400


class Database:
    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else appconfig.db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        with self._lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(SCHEMA)
            self.conn.commit()

    # ------------------------------------------------------------ lifecycle
    def close(self) -> None:
        with self._lock:
            self.conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # --------------------------------------------------------------- writes
    @staticmethod
    def _prepare(event: dict) -> tuple:
        ev = sanitize_event(event)
        ts = float(ev.get("timestamp") or time.time())
        detail = ev.get("detail")
        if detail is not None and not isinstance(detail, str):
            detail = json.dumps(detail, ensure_ascii=False)
        row = {
            "timestamp": ts,
            "ts_iso": datetime.fromtimestamp(ts).isoformat(timespec="seconds"),
            "source": ev.get("source") or "os",
            "event_type": ev.get("event_type") or "UNKNOWN",
            "app_name": ev.get("app_name"),
            "window_title": ev.get("window_title"),
            "url": ev.get("url"),
            "control_type": ev.get("control_type"),
            "element_name": ev.get("element_name"),
            "text": ev.get("text"),
            "detail": detail,
            "redacted": int(ev.get("redacted") or 0),
        }
        for k in ("window_title", "url", "element_name", "text", "detail"):
            if isinstance(row[k], str) and len(row[k]) > MAX_TEXT:
                row[k] = row[k][:MAX_TEXT] + "…[truncated]"
        return tuple(row[c] for c in COLUMNS)

    def insert_event(self, event: dict) -> int:
        values = self._prepare(event)
        with self._lock:
            cur = self.conn.execute(
                f"INSERT INTO events ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                values,
            )
            self.conn.commit()
            return int(cur.lastrowid)

    def insert_many(self, events: Iterable[dict]) -> int:
        rows = [self._prepare(e) for e in events]
        with self._lock:
            self.conn.executemany(
                f"INSERT INTO events ({','.join(COLUMNS)}) VALUES ({','.join('?' * len(COLUMNS))})",
                rows,
            )
            self.conn.commit()
        return len(rows)

    # ----------------------------------------------------------- retention
    def purge_older_than(self, days: int = appconfig.RETENTION_DAYS, now: float | None = None) -> int:
        cutoff = (now or time.time()) - days * DAY
        with self._lock:
            cur = self.conn.execute("DELETE FROM events WHERE timestamp < ?", (cutoff,))
            self.conn.commit()
            self._set_meta("last_purge", str(now or time.time()))
            return cur.rowcount

    def vacuum(self) -> None:
        with self._lock:
            self.conn.commit()
            self.conn.execute("VACUUM")
            self._set_meta("last_vacuum", str(time.time()))

    def maintenance(self, now: float | None = None, vacuum_every_days: int = 7) -> dict:
        """Purge old rows; VACUUM when the last one is older than N days."""
        now = now or time.time()
        deleted = self.purge_older_than(now=now)
        last_vac = float(self.get_meta("last_vacuum") or 0)
        vacuumed = False
        if now - last_vac >= vacuum_every_days * DAY:
            self.vacuum()
            vacuumed = True
        return {"deleted": deleted, "vacuumed": vacuumed}

    # ---------------------------------------------------------------- meta
    def _set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self.conn.execute(
                "INSERT INTO meta(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
            self.conn.commit()

    def get_meta(self, key: str) -> str | None:
        with self._lock:
            row = self.conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    # --------------------------------------------------------------- reads
    def fetch_events(self, since: float | None = None, until: float | None = None) -> list[dict[str, Any]]:
        q = "SELECT * FROM events WHERE 1=1"
        args: list[Any] = []
        if since is not None:
            q += " AND timestamp >= ?"
            args.append(since)
        if until is not None:
            q += " AND timestamp <= ?"
            args.append(until)
        q += " ORDER BY timestamp, id"
        with self._lock:
            return [dict(r) for r in self.conn.execute(q, args).fetchall()]

    def count(self) -> int:
        with self._lock:
            return int(self.conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])

    def stats(self, days: int = appconfig.RETENTION_DAYS, now: float | None = None,
              idle_gap_s: int = 300) -> dict:
        """KPI numbers for the dashboard.

        Logged hours = sum of gaps between consecutive events, each gap capped
        at ``idle_gap_s`` so idle time is not counted.
        """
        now = now or time.time()
        since = now - days * DAY
        with self._lock:
            ts = [r[0] for r in self.conn.execute(
                "SELECT timestamp FROM events WHERE timestamp >= ? ORDER BY timestamp", (since,))]
            apps = self.conn.execute(
                "SELECT COUNT(DISTINCT app_name) FROM events WHERE timestamp >= ? "
                "AND app_name IS NOT NULL AND app_name != ''", (since,)).fetchone()[0]
            total = len(ts)
        seconds = sum(min(b - a, idle_gap_s) for a, b in zip(ts, ts[1:]))
        return {"events": total, "logged_hours": round(seconds / 3600, 1), "active_apps": int(apps)}
