"""
Compact event schemas for lantern logging.

Event format uses short keys to minimize storage:
  - t: timestamp (unix float)
  - e: event type
  - sid: session_id (optional, only when in session)
  - ... additional fields vary by event type
"""
from __future__ import annotations
from typing import Any, Dict, Optional


def make_event(event_type: str, data: Dict[str, Any], ts: float, session_id: Optional[str] = None) -> Dict[str, Any]:
    """Create a compact event dict.
    
    Args:
        event_type: Short event type string (e.g., "health", "fsm", "touch")
        data: Event-specific payload fields (merged into top level)
        ts: Unix timestamp
        session_id: Optional session ID if event is session-scoped
    
    Returns:
        Compact event dict with short keys
    """
    evt = {
        "t": round(ts, 3),
        "e": event_type,
    }
    if session_id:
        evt["sid"] = session_id
    evt.update(data)
    return evt
