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
            status TEXT
        )""")
        self.conn.commit()

    def upsert_session_start(self, session_id: str, kind: str, started_ts: float):
        # Robots with an older index.sqlite still have a cfg_json column; it is left NULL.
        self.conn.execute("""INSERT INTO session(id, kind, started_ts, ended_ts, status)
                             VALUES(?, ?, ?, NULL, 'running')
                             ON CONFLICT(id) DO UPDATE SET
                               kind=excluded.kind,
                               started_ts=excluded.started_ts,
                               status='running'""", (session_id, kind, started_ts))
        self.conn.commit()

    def finish_session(self, session_id: str, ended_ts: float, status: str):
        self.conn.execute("""UPDATE session SET ended_ts=?, status=? WHERE id=?""", (ended_ts, status, session_id))
        self.conn.commit()

    def close(self):
        self.conn.close()

if __name__ == "__main__":
    from .supervisor import main
    import asyncio
    import logging
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
