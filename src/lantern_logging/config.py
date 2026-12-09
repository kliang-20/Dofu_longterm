from __future__ import annotations
from dataclasses import dataclass
from pathlib import Path
from datetime import datetime
from lantern_common.config import load

def _get_base_dir() -> Path:
    cfg = load("logging")
    base_dir = cfg.get("base_dir", None)
    if base_dir and base_dir.startswith("~/"):
        base_dir = str(Path.home() / base_dir[2:])
    return Path(base_dir) if base_dir else Path.home() / "lantern/data/logs"

@dataclass
class LoggingConfig:
    base_dir: Path = _get_base_dir()
    events_dirname: str = "events"
    sqlite_dirname: str = "sqlite"
    events_rotate_mb: int = 50  # Rotate at 50MB
    events_rotate_seconds: int = 86400  # Rotate daily
    free_space_min_mb: int = 200

    # Health monitoring
    health_interval_s: int = 3600      # Hourly health checks
    daily_summary_hour: int = 0        # Generate daily summary at midnight

    # Radar/mmWave via SQLite (presence-gated: only logs when presence detected)
    radar_db_filename: str = "radar.sqlite"
    radar_flush_rows: int = 200        # batch size before write
    radar_flush_interval_ms: int = 250     # time-based flush

    # MPR121 per-pad readings via SQLite (every reading in sessions, touched-only outside)
    touch_db_filename: str = "touch.sqlite"
    touch_flush_rows: int = 200        # ~10 s at 20 Hz
    touch_flush_interval_ms: int = 1000


    @classmethod
    def from_external(cls) -> "LoggingConfig":
        try:
            from lantern_common.config import get_config  # type: ignore
            cfg = get_config().get("logging", {})
        except Exception:
            cfg = {}
            
        inst = cls()
        for k, v in cfg.items():
            if hasattr(inst, k):
                setattr(inst, k, v)
                
        # --- NEW CODE: Enforce Path type for base_dir ---
        if isinstance(inst.base_dir, str):
            if inst.base_dir.startswith("~/"):
                inst.base_dir = Path.home() / inst.base_dir[2:]
            else:
                inst.base_dir = Path(inst.base_dir)
                
        return inst

    @property
    def events_path(self) -> Path:
        return self.base_dir / self.events_dirname

    @property
    def sqlite_path(self) -> Path:
        d = self.base_dir / self.sqlite_dirname
        d.mkdir(parents=True, exist_ok=True)
        return d

    def get_daily_db_path(self, base_filename: str, date: datetime | None = None) -> Path:
        """Get database path with YYYY-MM-DD suffix for daily rotation.
        
        Args:
            base_filename: Base name like "radar.sqlite"
            date: Date to use (defaults to today)
            
        Returns:
            Path like "sqlite/radar_2025-11-24.sqlite"
        """
        if date is None:
            date = datetime.now()
        date_str = date.strftime("%Y-%m-%d")
        name_without_ext = base_filename.rsplit(".", 1)[0]
        ext = base_filename.rsplit(".", 1)[1] if "." in base_filename else "sqlite"
        daily_filename = f"{name_without_ext}_{date_str}.{ext}"
        return self.sqlite_path / daily_filename

    @property
    def radar_db_path(self) -> Path:
        return self.get_daily_db_path(self.radar_db_filename)

    @property
    def touch_db_path(self) -> Path:
        return self.get_daily_db_path(self.touch_db_filename)
