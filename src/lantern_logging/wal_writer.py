from __future__ import annotations
import json, gzip, logging, os, time
from pathlib import Path
from typing import IO, Optional

log = logging.getLogger(__name__)

class JSONLWal:
    def __init__(self, directory: Path, rotate_mb: int, rotate_seconds: int):
        self.dir = directory
        self.dir.mkdir(parents=True, exist_ok=True)
        self.rotate_bytes = rotate_mb * 1024 * 1024
        self.rotate_seconds = rotate_seconds
        self._f: Optional[IO[str]] = None
        self._wal_path: Optional[Path] = None
        self._opened_ts: float = 0.0
        self._opened_date: str = ""  # Track the date when file was opened
        self._open_new()

    def _open_new(self):
        ts_str = time.strftime("%Y-%m-%d", time.localtime())
        wal = self.dir / f"events_{ts_str}.jsonl.wal"
        self._wal_path = wal
        self._f = open(wal, "a", buffering=1, encoding="utf-8")
        self._opened_ts = time.time()
        self._opened_date = ts_str  # Remember the date

    def _should_rotate(self) -> bool:
        if not self._f or not self._wal_path:
            return False
        # Check if date has changed (midnight rotation)
        current_date = time.strftime("%Y-%m-%d", time.localtime())
        if current_date != self._opened_date:
            log.info("Date changed from %s to %s, rotating WAL", self._opened_date, current_date)
            return True
        if self._f.tell() >= self.rotate_bytes:
            return True
        if time.time() - self._opened_ts >= self.rotate_seconds:
            return True
        return False

    def append(self, obj: dict):
        assert self._f is not None
        self._f.write(json.dumps(obj, separators=(',', ':')) + "\n")
        if self._should_rotate():
            self.rotate()

    def rotate(self):
        if not self._wal_path or not self._f:
            return
        self._f.flush()
        self._f.close()
        src = self._wal_path
        # Remove .wal extension and add .gz (keeping .jsonl)
        final = src.with_suffix("").with_suffix(".jsonl.gz")
        
        # Only compress if source exists; skip rotation if it doesn't
        if src.exists():
            try:
                with open(src, "rb") as fin, gzip.open(final, "wb") as gz:
                    gz.writelines(fin)
                try:
                    os.unlink(src)
                except Exception:
                    pass
            except Exception as e:
                log.warning("Failed to rotate WAL file %s: %s", src, e)
        else:
            log.warning("WAL file missing at rotation time: %s (skipping compression)", src)
        
        self._open_new()

    def close(self):
        if self._f:
            self._f.close()
            self._f = None

if __name__ == "__main__":
    from .supervisor import main
    import asyncio
    import logging
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())

