from __future__ import annotations
import asyncio, logging, math, time, sqlite3, getpass
from dataclasses import dataclass
from typing import Any, List
from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from .daily_rotation import DailyRotationMixin

log = logging.getLogger("lantern_logging.loudness_sqlite")

@dataclass
class LoudnessSample:
    ts: float
    mono_ts: float
    db: float

class LoudnessSink(DailyRotationMixin):
    """Loudness/microphone sink backed by SQLite in WAL mode, downsampled to 1 Hz.
    
    Receives ~15 Hz data but only logs 1 sample per second to reduce storage.
    Batches rows and commits every `loudness_flush_rows` or `loudness_flush_interval_ms`.
    """
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        DailyRotationMixin.__init__(self)
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self.device_id = getpass.getuser()
        self.buf: List[LoudnessSample] = []
        self.open_ts = time.time()
        self.last_flush = self.open_ts
        self.last_sample_ts = 0.0  # Track last sample time for 1Hz downsampling
        # Initialize first database
        self._check_and_rotate_db(lambda: self.cfg.loudness_db_path)

    def _init_db(self):
        cur = self.conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS loudness_sample(
            ts        REAL,
            mono_ts   REAL,
            device_id TEXT,
            session_id TEXT,
            db        REAL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_loudness_ts ON loudness_sample(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_loudness_session ON loudness_sample(session_id)")
        self.conn.commit()

    async def run(self):
        async for topic, payload in mqtt_subscribe("lantern/sensor/loudness"):
            try:
                # Downsample to 1Hz - only log one sample per second
                now = time.time()
                if now - self.last_sample_ts < 1.0:
                    continue
                self.last_sample_ts = now
                self._on_sample(payload)
                await self._maybe_flush()
            except Exception:
                log.exception("LoudnessSink error")

    def _on_sample(self, p: dict[str, Any]):
        s = LoudnessSample(
            ts=float(p.get("ts", time.time())),
            mono_ts=time.monotonic(),
            db=float(p.get("db", math.nan)),
        )
        self.buf.append(s)

    async def _maybe_flush(self):
        # Check if we need to rotate to a new day's database
        self._check_and_rotate_db(lambda: self.cfg.loudness_db_path)
        
        now = time.time()
        if len(self.buf) >= self.cfg.loudness_flush_rows or (now - self.last_flush) * 1000 >= self.cfg.loudness_flush_interval_ms:
            self._flush()
            self.last_flush = now

    def _flush(self):
        if not self.buf:
            return
        sid = self.session_id_getter() or ""
        rows = [(s.ts, s.mono_ts, self.device_id, sid, s.db) for s in self.buf]
        cur = self.conn.cursor()
        cur.executemany("""INSERT INTO loudness_sample(ts, mono_ts, device_id, session_id, db)
                          VALUES(?,?,?,?,?)""", rows)
        self.conn.commit()
        self.buf.clear()

    def close(self):
        self._flush()
        self.conn.close()
