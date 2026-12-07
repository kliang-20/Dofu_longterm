from __future__ import annotations
import asyncio, logging, time, sqlite3, getpass
from dataclasses import dataclass
from typing import Any, List
from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from .daily_rotation import DailyRotationMixin

log = logging.getLogger("lantern_logging.radar_sqlite")

@dataclass
class RadarSample:
    ts: float
    mono_ts: float
    presence: bool
    distance: int  # cm
    session_id: str  # session active when the sample arrived ("" if none)

class RadarSink(DailyRotationMixin):
    """Radar/mmWave presence detection sink backed by SQLite in WAL mode.

    Logs all presence=True samples plus one presence=False row on each
    departure transition, so arrival/departure pairs can be reconstructed.
    """
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        DailyRotationMixin.__init__(self)
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self.device_id = getpass.getuser()
        self.buf: List[RadarSample] = []
        self.open_ts = time.time()
        self.last_flush = self.open_ts
        self._last_presence: bool = False
        # Initialize first database
        self._check_and_rotate_db(lambda: self.cfg.radar_db_path)

    def _init_db(self):
        cur = self.conn.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS radar_sample(
            ts        REAL,
            mono_ts   REAL,
            device_id TEXT,
            session_id TEXT,
            presence  INTEGER,
            distance  INTEGER
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_ts ON radar_sample(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_radar_session ON radar_sample(session_id)")
        self.conn.commit()

    async def run(self):
        async for topic, payload in mqtt_subscribe("lantern/sensor/radar"):
            try:
                presence = bool(payload.get("presence", False))
                # Log when present, or on the single transition to absent.
                # Consecutive False readings are skipped; only the first one
                # (when _last_presence was True) is written as a departure row.
                if presence or self._last_presence:
                    self._on_sample(payload)
                    if presence:
                        await self._maybe_flush()
                    else:
                        # Departure: the radar may now stay silent for hours, so
                        # write everything immediately instead of waiting for the
                        # next presence reading.
                        self._check_and_rotate_db(lambda: self.cfg.radar_db_path)
                        self._flush()
                        self.last_flush = time.time()
                self._last_presence = presence
            except Exception:
                log.exception("RadarSink error")

    def _on_sample(self, p: dict[str, Any]):
        s = RadarSample(
            ts=float(p.get("ts", time.time())),
            mono_ts=time.monotonic(),
            presence=bool(p.get("presence", False)),
            distance=int(p.get("distance", 0)),
            session_id=self.session_id_getter() or "",
        )
        self.buf.append(s)

    async def _maybe_flush(self):
        # Check if we need to rotate to a new day's database
        self._check_and_rotate_db(lambda: self.cfg.radar_db_path)
        
        now = time.time()
        if len(self.buf) >= self.cfg.radar_flush_rows or (now - self.last_flush) * 1000 >= self.cfg.radar_flush_interval_ms:
            self._flush()
            self.last_flush = now

    def _flush(self):
        if not self.buf:
            return
        rows = [(s.ts, s.mono_ts, self.device_id, s.session_id, 1 if s.presence else 0, s.distance)
                for s in self.buf]
        cur = self.conn.cursor()
        cur.executemany("""INSERT INTO radar_sample(ts, mono_ts, device_id, session_id, presence, distance)
                          VALUES(?,?,?,?,?,?)""", rows)
        self.conn.commit()
        self.buf.clear()

    def close(self):
        if self.conn is not None:
            self._flush()
            self.conn.close()
            self.conn = None
