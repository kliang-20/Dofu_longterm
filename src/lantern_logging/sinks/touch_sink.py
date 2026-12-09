from __future__ import annotations
import logging, time, getpass
from dataclasses import dataclass
from typing import Any, List
from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from .daily_rotation import DailyRotationMixin

log = logging.getLogger("lantern_logging.touch_sqlite")

N_PADS = 12


@dataclass
class TouchSample:
    ts: float
    mono_ts: float
    session_id: str
    mask: int
    delta: List[int]


def pads_text(mask: int) -> str:
    """Touched pads as readable text, e.g. 0b1011 -> "0,1,3" ("" = none)."""
    return ",".join(str(i) for i in range(N_PADS) if mask & (1 << i))


class TouchSink(DailyRotationMixin):
    """MPR121 per-pad readings, SQLite in WAL mode (sqlite/touch_YYYY-MM-DD.sqlite).

    During a session: every reading (one row per poll, ~20 Hz).
    Outside sessions: only readings with at least one pad touched, plus one
    untouched row when the last pad is released, so each touch has an end.

    Columns: mask (bit i = pad i touched), pads ("0,3,4"), d0..d11
    (baseline - filtered per pad; bigger = stronger touch, below the
    touch threshold the pad does not count as touched).
    """

    def __init__(self, cfg: LoggingConfig, session_id_getter):
        DailyRotationMixin.__init__(self)
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self.device_id = getpass.getuser()
        self.buf: List[TouchSample] = []
        self.last_flush = time.time()
        self._last_mask = 0
        self._check_and_rotate_db(lambda: self.cfg.touch_db_path)

    def _init_db(self):
        cur = self.conn.cursor()
        pad_cols = ", ".join(f"d{i} INTEGER" for i in range(N_PADS))
        cur.execute(f"""CREATE TABLE IF NOT EXISTS touch_sample(
            ts         REAL,
            mono_ts    REAL,
            device_id  TEXT,
            session_id TEXT,
            mask       INTEGER,
            pads       TEXT,
            {pad_cols}
        )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_touch_ts ON touch_sample(ts)")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_touch_session ON touch_sample(session_id)")
        self.conn.commit()

    async def run(self):
        async for _topic, payload in mqtt_subscribe("lantern/sensor/hold/sample"):
            try:
                self._on_sample(payload)
            except Exception:
                log.exception("TouchSink error")

    def _on_sample(self, p: dict[str, Any]):
        mask = int(p.get("mask", 0))
        sid = self.session_id_getter() or ""
        released = self._last_mask != 0 and mask == 0
        self._last_mask = mask
        if not (sid or mask or released):
            return                      # idle and untouched outside a session
        delta = [int(x) for x in (p.get("delta") or [])][:N_PADS]
        delta += [0] * (N_PADS - len(delta))
        self.buf.append(TouchSample(float(p.get("ts", time.time())), time.monotonic(),
                                    sid, mask, delta))
        now = time.time()
        if (released and not sid) or len(self.buf) >= self.cfg.touch_flush_rows \
                or (now - self.last_flush) * 1000 >= self.cfg.touch_flush_interval_ms:
            # Release outside a session may be followed by hours of nothing: write now.
            self._check_and_rotate_db(lambda: self.cfg.touch_db_path)
            self._flush()
            self.last_flush = now

    def _flush(self):
        if not self.buf or self.conn is None:
            return
        rows = [(s.ts, s.mono_ts, self.device_id, s.session_id, s.mask, pads_text(s.mask), *s.delta)
                for s in self.buf]
        marks = ",".join("?" * (6 + N_PADS))
        cols = "ts, mono_ts, device_id, session_id, mask, pads, " + ", ".join(f"d{i}" for i in range(N_PADS))
        self.conn.executemany(f"INSERT INTO touch_sample({cols}) VALUES({marks})", rows)
        self.conn.commit()
        self.buf.clear()

    def close(self):
        if self.conn is not None:
            self._flush()
            self.conn.close()
            self.conn = None
