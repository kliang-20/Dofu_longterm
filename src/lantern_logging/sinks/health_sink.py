from __future__ import annotations
import asyncio, logging, getpass, time, psutil, shutil
from datetime import date
from ..config import LoggingConfig
from ..wal_writer import JSONLWal
from ..schemas import make_event

log = logging.getLogger("lantern_logging.health")

VERSION = "1.0.0"


class HealthSink:
    """System health: boot event, hourly health checks, daily summary."""
    
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self.device_id = getpass.getuser()
        self.wal = JSONLWal(cfg.events_path, cfg.events_rotate_mb, cfg.events_rotate_seconds)
        self.interval = cfg.health_interval_s
        self.start_monotonic = time.monotonic()
        
        # Daily counters (reset at midnight)
        self._date = date.today()
        self._macro = 0
        self._micro = 0
        self._nudges = 0

    def _disk_free_mb(self) -> int:
        try:
            return shutil.disk_usage(self.cfg.base_dir).free // (1024 * 1024)
        except Exception:
            return 0

    async def _mqtt_ok(self) -> bool:
        try:
            from lantern_common.mqtt import _pub_queue
            return _pub_queue is not None
        except Exception:
            return False

    def _write(self, event_type: str, data: dict) -> None:
        evt = make_event(event_type, {"dev": self.device_id, **data}, time.time(), self.session_id_getter())
        self.wal.append(evt)

    def _check_date_rollover(self) -> None:
        """Generate daily summary and reset counters at midnight."""
        today = date.today()
        if today != self._date:
            uptime_s = time.monotonic() - self.start_monotonic
            self._write("day_summary", {
                "date": self._date.isoformat(),
                "macro": self._macro,
                "micro": self._micro, 
                "nudges": self._nudges,
                "uptime_pct": round(min(100.0, uptime_s / 86400.0), 1),  # % of day
            })
            log.info("Daily summary: macro=%d micro=%d nudges=%d", self._macro, self._micro, self._nudges)
            self._date = today
            self._macro = self._micro = self._nudges = 0

    def record_macro(self): self._macro += 1
    def record_micro(self): self._micro += 1
    def record_nudge(self): self._nudges += 1

    async def run(self):
        # Boot event
        self._write("boot", {"disk_mb": self._disk_free_mb(), "version": VERSION})
        log.info("HealthSink started (interval=%ds)", self.interval)
        
        while True:
            try:
                self._check_date_rollover()
                
                # Hourly health
                self._write("health", {
                    "cpu": round(psutil.cpu_percent(interval=0.1), 1),
                    "mem_pct": round(psutil.virtual_memory().percent, 1),
                    "disk_mb": self._disk_free_mb(),
                    "mqtt": await self._mqtt_ok(),
                })
            except Exception:
                log.exception("HealthSink error")
            
            await asyncio.sleep(self.interval)

    def close(self):
        self._check_date_rollover()  # Final summary
        self.wal.close()
