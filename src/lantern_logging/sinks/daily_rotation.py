from __future__ import annotations
import sqlite3, logging
from datetime import datetime
from pathlib import Path
from typing import Optional

log = logging.getLogger("lantern_logging.daily_rotation")

class DailyRotationMixin:
    """Mixin for SQLite sinks that provides daily database rotation.
    
    Automatically switches to a new database file when the date changes.
    """
    
    def __init__(self):
        self.conn: Optional[sqlite3.Connection] = None
        self.current_db_path: Optional[Path] = None
        self.current_date: Optional[str] = None
    
    def _get_current_date_str(self) -> str:
        """Get current date as YYYY-MM-DD string."""
        return datetime.now().strftime("%Y-%m-%d")
    
    def _check_and_rotate_db(self, get_db_path_func) -> bool:
        """Check if date changed and rotate database if needed.
        
        Args:
            get_db_path_func: Function that returns the current db path
            
        Returns:
            True if rotation occurred, False otherwise
        """
        current_date = self._get_current_date_str()
        new_db_path = get_db_path_func()
        
        # First time or date changed
        if self.current_date != current_date or self.current_db_path != new_db_path:
            if self.conn is not None:
                # Flush buffer before closing
                if hasattr(self, '_flush'):
                    self._flush()
                self.conn.close()
                log.info("Rotated database from %s to %s", self.current_db_path, new_db_path)
            
            # Open new database
            self.conn = sqlite3.connect(new_db_path)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA temp_store=MEMORY")
            self.current_db_path = new_db_path
            self.current_date = current_date
            
            # Initialize schema
            if hasattr(self, '_init_db'):
                self._init_db()
            
            return True
        return False
