from __future__ import annotations
import sqlite3
from pathlib import Path

class SessionIndex:
    def __init__(self, sqlite_dir: Path):
        sqlite_dir.mkdir(parents=True, exist_ok=True)
        self.path = sqlite_dir / "index.sqlite"
        self.conn = sqlite3.connect(self.path)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init()

    def _init(self):
        cur = self.conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS session(
            id TEXT PRIMARY KEY,
            kind TEXT,
            started_ts REAL,
            ended_ts REAL,
            status TEXT,
            cfg_json TEXT
        )""")
        cur.execute("""CREATE TABLE IF NOT EXISTS chunk(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id TEXT NULL,
            kind TEXT NOT NULL,
            path TEXT NOT NULL,
            start_ts REAL,
            end_ts REAL,
            rows INTEGER,
            sha256 TEXT
        )""")
        self.conn.commit()

    def upsert_session_start(self, session_id: str, kind: str, started_ts: float, cfg_json: str):
        self.conn.execute("""INSERT INTO session(id, kind, started_ts, ended_ts, status, cfg_json)
                             VALUES(?, ?, ?, NULL, 'running', ?)
                             ON CONFLICT(id) DO UPDATE SET
                               kind=excluded.kind,
                               started_ts=excluded.started_ts,
                               status='running',
                               cfg_json=excluded.cfg_json""", (session_id, kind, started_ts, cfg_json))
        self.conn.commit()

    def finish_session(self, session_id: str, ended_ts: float, status: str):
        self.conn.execute("""UPDATE session SET ended_ts=?, status=? WHERE id=?""", (ended_ts, status, session_id))
        self.conn.commit()

    def add_chunk(self, session_id: str | None, kind: str, path: str, start_ts: float, end_ts: float, rows: int, sha256: str | None):
        self.conn.execute("""INSERT INTO chunk(session_id, kind, path, start_ts, end_ts, rows, sha256)
                            VALUES(?, ?, ?, ?, ?, ?, ?)""", (session_id, kind, path, start_ts, end_ts, rows, sha256))
        self.conn.commit()

    def close(self):
        self.conn.close()

if __name__ == "__main__":
    from .supervisor import main
    import asyncio
    import logging
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
