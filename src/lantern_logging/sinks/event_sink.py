from __future__ import annotations
import asyncio, time, logging, getpass
from typing import Any, Optional

from lantern_common.mqtt import mqtt_subscribe
from ..config import LoggingConfig
from ..wal_writer import JSONLWal
from ..schemas import make_event

log = logging.getLogger("lantern_logging.events")


def _topic_str(t: Any) -> str:
    """Coerce broker-specific topic objects to a plain str."""
    if isinstance(t, str):
        return t
    for attr in ("name", "topic", "value"):
        v = getattr(t, attr, None)
        if isinstance(v, str):
            return v
    return str(t)


class EventSink:
    """Selective event sink that logs important discrete events.

    Logs: touch button state and gestures, held/released changes from the
          MPR121 (only while a session is running), FSM transitions,
          breathing-phase transitions, and session lifecycle.
    """
    
    def __init__(self, cfg: LoggingConfig, session_id_getter):
        self.cfg = cfg
        self.session_id_getter = session_id_getter
        self.device_id = getpass.getuser()
        self.wal = JSONLWal(cfg.events_path, cfg.events_rotate_mb, cfg.events_rotate_seconds)
        self._last_touch_state: Optional[bool] = None
        self._last_held: Optional[bool] = None

    def _log(self, event_type: str, data: dict, session_id: Optional[str] = None) -> None:
        """Write event to WAL."""
        sid = session_id or self.session_id_getter()
        evt = make_event(event_type, {"dev": self.device_id, **data}, time.time(), sid)
        self.wal.append(evt)

    async def run(self):
        log.info("EventSink starting")
        async for topic, payload in mqtt_subscribe("lantern/#"):
            try:
                t = _topic_str(topic)
                
                if t == "lantern/sensor/touch":
                    self._on_touch(payload)
                elif t == "lantern/sensor/touch/gesture":
                    self._on_gesture(payload)
                elif t == "lantern/sensor/hold":
                    self._on_hold(payload)
                elif t == "lantern/state/fsm":
                    self._on_fsm(payload)
                elif t == "lantern/state/meditation":
                    self._on_phase(payload)
                elif t == "lantern/event/meditation_session_started":
                    self._on_session_start(payload)
                elif t == "lantern/event/meditation_session_finished":
                    self._on_session_end(payload)
                    
            except Exception:
                log.exception("EventSink error on %r", topic)

    def _on_touch(self, p: dict) -> None:
        """Log touch state changes only."""
        touched = p.get("touched", False)
        if touched != self._last_touch_state:
            self._last_touch_state = touched
            self._log("touch", {"touched": touched})

    def _on_gesture(self, p: dict) -> None:
        """Log touch gestures."""
        self._log("touch", {"gesture": p.get("gesture", "unknown")})

    def _on_hold(self, p: dict) -> None:
        """Log held/released changes, but only while a session is running."""
        held = bool(p.get("held", False))
        changed = held != self._last_held
        self._last_held = held
        if changed and self.session_id_getter():
            self._log("hold", {"held": held})

    def _on_fsm(self, p: dict) -> None:
        """Log FSM state transitions."""
        self._log("fsm", {
            "from": p.get("from", "unknown"),
            "to": p.get("state", "unknown"),
            "trigger": p.get("trigger", "unknown"),
        })

    def _on_phase(self, p: dict) -> None:
        """Log breathing-phase transitions (inhale / pause_in / exhale / pause_out)."""
        self._log("phase", {"phase": p.get("phase", "unknown")})

    def _on_session_start(self, p: dict) -> None:
        """Log session start, plus whether the lantern is already being held."""
        sid = p.get("session_id")
        self._log("session_start", {
            "id": sid or "unknown",
            "kind": p.get("kind", "unknown"),
            "trigger": p.get("trigger", "unknown"),
            "base_inflation": p.get("base_inflation"),
        }, session_id=sid)
        if self._last_held is not None:
            self._log("hold", {"held": self._last_held}, session_id=sid)

    def _on_session_end(self, p: dict) -> None:
        """Log session end."""
        data = {
            "id": p.get("session_id", "unknown"),
            "kind": p.get("kind", "unknown"),
            "status": p.get("result", "unknown"),
            "dur_s": round(p.get("duration_s", 0.0), 1),
        }
        if "final_scale" in p:
            data["final_scale"] = round(p["final_scale"], 2)
        if "final_stress" in p:
            data["final_stress"] = p["final_stress"]
        self._log("session_end", data)

    def close(self):
        self.wal.close()