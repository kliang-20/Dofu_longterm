from __future__ import annotations
import asyncio, logging, time, sqlite3, math, getpass
from dataclasses import dataclass
from typing import Any, List
from pathlib import Path

from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from .daily_rotation import DailyRotationMixin

log = logging.getLogger("lantern_logging.imu_sqlite")

@dataclass
class IMUSample:
    ts: float
    mono_ts: float
    ax: float; ay: float; az: float
    gx: float; gy: float; gz: float

class IMUSink(DailyRotationMixin):
    """IMU sink backed by SQLite in WAL mode, tuned for <= 50 Hz.

    Only logs data when a session is active (session_id is not None).
    Batches rows and commits every `imu_flush_rows` or `imu_flush_interval_ms`.
    """
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        DailyRotationMixin.__init__(self)
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        
        # Automatically fetch the Pi's hostname (e.g., 'lantern-mindfulness-5')
        self.device_id = getpass.getuser()
        
        self.buf: List[IMUSample] = []
        self.open_ts = time.time()
        self.last_flush = self.open_ts
        # Initialize first database
        self._check_and_rotate_db(lambda: self.cfg.imu_db_path)

    def _init_db(self):
        cur = self.conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS imu_sample(
            ts REAL,
            mono_ts REAL,
            device_id TEXT,
            session_id TEXT,
            ax REAL, ay REAL, az REAL,
            gx REAL, gy REAL, gz REAL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_imu_ts ON imu_sample(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_imu_session ON imu_sample(session_id)")
        self.conn.commit()

    async def run(self):
        async for topic, payload in mqtt_subscribe("lantern/sensor/imu"):
            try:
                # Only log during active sessions
                if self.session_id_getter() is None:
                    continue
                self._on_sample(payload)
                await self._maybe_flush()
            except Exception:
                log.exception("IMUSink error")

    def _on_sample(self, p: dict[str, Any]):
        s = IMUSample(
            ts=float(p.get("ts", time.time())),
            mono_ts=time.monotonic(),
            ax=float(p.get("ax", math.nan)),
            ay=float(p.get("ay", math.nan)),
            az=float(p.get("az", math.nan)),
            gx=float(p.get("gx", math.nan)),
            gy=float(p.get("gy", math.nan)),
            gz=float(p.get("gz", math.nan))
        )
        self.buf.append(s)

    async def _maybe_flush(self):
        # Check if we need to rotate to a new day's database
        self._check_and_rotate_db(lambda: self.cfg.imu_db_path)
        
        now = time.time()
        if len(self.buf) >= self.cfg.imu_flush_rows or (now - self.last_flush) * 1000 >= self.cfg.imu_flush_interval_ms:
            self._flush()
            self.last_flush = now

    def _flush(self):
        if not self.buf:
            return
        sid = self.session_id_getter() or ""
        
        # Inject device_id here
        rows = [(s.ts, s.mono_ts, self.device_id, sid, s.ax, s.ay, s.az, s.gx, s.gy, s.gz) for s in self.buf]
        cur = self.conn.cursor()
        cur.executemany("""INSERT INTO imu_sample(ts, mono_ts, device_id, session_id, ax, ay, az, gx, gy, gz)
                          VALUES(?,?,?,?,?,?,?,?,?,?)""", rows)
        self.conn.commit()
        self.buf.clear()

    def close(self):
        try:
            self._flush()
        finally:
            self.conn.close()