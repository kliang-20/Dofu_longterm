"""
Deployment state tracker for long-term studies.
Tracks deployment duration and session completion to drive escalating engagement.
"""

import json
import logging
from datetime import date, datetime
from pathlib import Path
from typing import Optional

from lantern_common.config import load

log = logging.getLogger("lantern.deployment")


class DeploymentTracker:
    """Tracks deployment state and calculates escalating base inflation."""

    def __init__(self, state_file: Optional[Path] = None):
        cfg = load("deployment") or {}
        self.base_inflation = cfg.get("base_inflation", 50)
        self.max_inflation = cfg.get("max_inflation", 100)
        self.escalation_per_day = cfg.get("escalation_per_day", 5)

        if state_file is None:
            logging_cfg = load("logging") or {}
            data_dir = logging_cfg.get("data_dir", None)
            if data_dir and data_dir.startswith("~/"):
                data_dir = str(Path.home() / data_dir[2:])
            base_dir = Path(data_dir) if data_dir else Path.home() / "lantern/data"
            state_file = base_dir / "deployment_state.json"

        self.state_file = state_file
        self._load_state()

    def _load_state(self):
        """Load or initialize deployment state."""
        if self.state_file.exists():
            try:
                with open(self.state_file) as f:
                    data = json.load(f)
                self.deployment_start = date.fromisoformat(data["deployment_start"])
                self.session_times = [
                    datetime.fromisoformat(dt) for dt in data.get("session_times", [])
                ]
                # Load micro session tracking
                micro_date_str = data.get("micro_count_date")
                if micro_date_str and date.fromisoformat(micro_date_str) == date.today():
                    self.daily_micro_count = data.get("daily_micro_count", 0)
                    self.micro_count_date = date.today()
                else:
                    # New day - reset count
                    self.daily_micro_count = 0
                    self.micro_count_date = date.today()
                log.info(
                    f"Loaded deployment state: started {self.deployment_start}, "
                    f"{len(self.session_times)} sessions, {self.daily_micro_count} micro today"
                )
            except Exception as e:
                log.warning(f"Failed to load state, initializing: {e}")
                self._init_new_deployment()
        else:
            self._init_new_deployment()

    def _init_new_deployment(self):
        """Initialize a new deployment."""
        # Allow deployment_start to be set from config if present
        cfg = load("deployment") or {}
        start_str = cfg.get("deployment_start")
        if start_str:
            try:
                self.deployment_start = date.fromisoformat(start_str)
            except Exception as e:
                log.warning(f"Invalid deployment_start in config: {e}")
                self.deployment_start = date.today()
        else:
            self.deployment_start = date.today()
        self.session_times = []
        self.daily_micro_count = 0
        self.micro_count_date = date.today()
        self._save_state()
        log.info(f"Initialized new deployment starting {self.deployment_start}")

    def _save_state(self):
        """Persist state to disk."""
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "deployment_start": self.deployment_start.isoformat(),
            "session_times": sorted(dt.isoformat() for dt in self.session_times),
            "daily_micro_count": self.daily_micro_count,
            "micro_count_date": self.micro_count_date.isoformat(),
        }
        with open(self.state_file, "w") as f:
            json.dump(data, f, indent=2)

    def record_session(self):
        """Record that a full session was completed with timestamp."""
        now = datetime.now()
        self.session_times.append(now)
        self._save_state()
        log.info(f"Recorded session at {now.isoformat()}")

    def record_micro_session(self):
        """Record that a micro session was completed, with daily reset."""
        today = date.today()
        # Reset count if it's a new day
        if self.micro_count_date != today:
            self.daily_micro_count = 0
            self.micro_count_date = today
        self.daily_micro_count += 1
        self._save_state()
        log.info(f"Recorded micro session ({self.daily_micro_count} today)")

    def get_daily_micro_count(self) -> int:
        """Get today's micro session count, resetting if it's a new day."""
        today = date.today()
        if self.micro_count_date != today:
            self.daily_micro_count = 0
            self.micro_count_date = today
            self._save_state()
        return self.daily_micro_count

    def get_missed_days(self) -> int:
        """Count consecutive days without a session (resets immediately on session completion)."""
        today = date.today()
        
        # Get set of dates that have sessions
        session_dates = set(dt.date() for dt in self.session_times)
        
        # If there's a session today, streak is broken - return 0 immediately
        if today in session_dates:
            return 0
        
        # Count backwards from yesterday until we find a session day or hit deployment start
        missed = 0
        check_date = today

        while check_date > self.deployment_start:
            check_date = date.fromordinal(check_date.toordinal() - 1)
            if check_date in session_dates:
                break
            missed += 1

        return missed

    def get_current_base_inflation(self) -> int:
        """Calculate current base inflation based on missed sessions."""
        missed = self.get_missed_days()
        inflation = self.base_inflation + (missed * self.escalation_per_day)
        return min(inflation, self.max_inflation)

    def get_default_base_inflation(self) -> int:
        """Return the default base inflation (not escalated)."""
        return self.base_inflation

    def get_deployment_info(self) -> dict:
        """Get deployment statistics for logging/debugging."""
        today = date.today()
        session_dates = set(dt.date() for dt in self.session_times)
        return {
            "deployment_start": self.deployment_start.isoformat(),
            "deployment_days": (today - self.deployment_start).days + 1,
            "total_sessions": len(self.session_times),
            "missed_streak": self.get_missed_days(),
            "current_base_inflation": self.get_current_base_inflation(),
            "session_today": today in session_dates,
            "micro_sessions_today": self.get_daily_micro_count(),
        }


_tracker: Optional[DeploymentTracker] = None


def get_deployment_tracker() -> DeploymentTracker:
    """Get or create the global deployment tracker."""
    global _tracker
    if _tracker is None:
        _tracker = DeploymentTracker()
    return _tracker
