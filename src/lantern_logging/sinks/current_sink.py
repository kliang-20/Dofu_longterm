from __future__ import annotations
import asyncio, logging, time, sqlite3, getpass
from dataclasses import dataclass
from typing import Any, List
from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from .daily_rotation import DailyRotationMixin

log = logging.getLogger("lantern_logging.current_sqlite")

@dataclass
class CurrentSample:
    ts: float
    mono_ts: float
    amps: float
    phase: str

class CurrentSink(DailyRotationMixin):
    """Current sensor sink backed by SQLite in WAL mode, tuned for 20 Hz (50ms polling).

    Only logs data when a session is active (session_id is not None).
    Batches rows and commits every `current_flush_rows` or `current_flush_interval_ms`.
    """
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        DailyRotationMixin.__init__(self)
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self._phase_getter = lambda: None  # replaced by run(phase_getter)

        # Automatically fetch the Pi's hostname
        self.device_id = getpass.getuser()
        
        self.buf: List[CurrentSample] = []
        self.open_ts = time.time()
        self.last_flush = self.open_ts
        # Initialize first database
        self._check_and_rotate_db(lambda: self.cfg.current_db_path)

    def _init_db(self):
        cur = self.conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS current_sample(
            ts        REAL,
            mono_ts   REAL,
            device_id TEXT,
            session_id TEXT,
            phase     TEXT,
            amps      REAL
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_current_ts      ON current_sample(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_current_session ON current_sample(session_id)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_current_phase   ON current_sample(phase)")
        self.conn.commit()

    async def run(self, phase_getter=None):
        if phase_getter is not None:
            self._phase_getter = phase_getter
        async for topic, payload in mqtt_subscribe("lantern/sensor/current"):
            try:
                # Only log during active sessions
                if self.session_id_getter() is None:
                    continue
                self._on_sample(payload)
                await self._maybe_flush()
            except Exception:
                log.exception("CurrentSink error")

    def _on_sample(self, p: dict[str, Any]):
        s = CurrentSample(
            ts=float(p.get("ts", time.time())),
            mono_ts=time.monotonic(),
            amps=float(p.get("a", 0.0)),
            phase=self._phase_getter() or "",
        )
        self.buf.append(s)

    async def _maybe_flush(self):
        # Check if we need to rotate to a new day's database
        self._check_and_rotate_db(lambda: self.cfg.current_db_path)
        
        now = time.time()
        if len(self.buf) >= self.cfg.current_flush_rows or (now - self.last_flush) * 1000 >= self.cfg.current_flush_interval_ms:
            self._flush()
            self.last_flush = now

    def _flush(self):
        if not self.buf:
            return
        sid = self.session_id_getter() or ""
        
        rows = [(s.ts, s.mono_ts, self.device_id, sid, s.phase, s.amps) for s in self.buf]
        cur = self.conn.cursor()
        cur.executemany("""INSERT INTO current_sample(ts, mono_ts, device_id, session_id, phase, amps)
                          VALUES(?,?,?,?,?,?)""", rows)
        self.conn.commit()
        self.buf.clear()

    def close(self):
        self._flush()
        self.conn.close()