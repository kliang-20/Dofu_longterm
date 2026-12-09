from __future__ import annotations
import asyncio, logging, time
from typing import Optional
from lantern_common.mqtt import mqtt_subscribe, mqtt_publish

from .config import LoggingConfig
from .sinks import (
    EventSink,
    RadarSink,
    TouchSink,
    HealthSink,
)
from .session_index import SessionIndex

log = logging.getLogger("lantern_logging.supervisor")

_current_session_id: Optional[str] = None
_current_kind: Optional[str] = None
_index: SessionIndex | None = None
_health_sink: HealthSink | None = None
_closables: list = []   # sinks with buffered data to write on shutdown
_tasks: list[asyncio.Task] = []

def get_session_id() -> Optional[str]:
    return _current_session_id

async def _session_state_watcher():
    """Watch the retained session state topic for session_id changes."""
    global _current_session_id, _current_kind
    async for topic, payload in mqtt_subscribe("lantern/state/session"):
        new_sid = payload.get("session_id")
        new_kind = payload.get("kind")
        if new_sid != _current_session_id:
            if new_sid:
                log.info("Session active: %s kind=%s", new_sid, new_kind)
            else:
                log.info("Session cleared")
            _current_session_id = new_sid
            _current_kind = new_kind

async def _session_watcher(cfg: LoggingConfig):
    """Watch session events to update index and track stats."""
    global _current_session_id, _current_kind, _index, _health_sink
    async for topic, payload in mqtt_subscribe("lantern/event/#"):
        topic_str = str(topic) if not isinstance(topic, str) else topic
        
        if topic_str.endswith("meditation_session_started"):
            _current_session_id = payload.get("session_id") or payload.get("id") or payload.get("uuid")
            _current_kind = payload.get("kind")
            if _index:
                _index.upsert_session_start(_current_session_id or "", _current_kind or "", payload.get("ts", time.time()))
            log.info("Session started: %s kind=%s", _current_session_id, _current_kind)
            
        elif topic_str.endswith("meditation_session_finished"):
            sid = payload.get("session_id") or _current_session_id
            kind = payload.get("kind") or _current_kind
            status = payload.get("result", "ok")
            
            if _index and sid:
                _index.finish_session(sid, payload.get("ts", time.time()), status)
            
            # Track stats for daily summary
            if _health_sink and status == "ok":
                if kind == "macro":
                    _health_sink.record_macro()
            
            log.info("Session finished: %s status=%s", sid, status)
            _current_session_id = None
            _current_kind = None

async def _fsm_watcher():
    """Watch FSM transitions to track nudges."""
    global _health_sink
    async for topic, payload in mqtt_subscribe("lantern/state/fsm"):
        state = payload.get("state", "")
        if state == "NUDGING" and _health_sink:
            _health_sink.record_nudge()

async def start_logging(cfg: Optional[LoggingConfig] = None):
    global _index, _health_sink
    cfg = cfg or LoggingConfig.from_external()
    cfg.base_dir.mkdir(parents=True, exist_ok=True)
    _index = SessionIndex(cfg.sqlite_path)

    # Start session state watcher first (listens to retained topic)
    _tasks.append(asyncio.create_task(_session_state_watcher()))
    # Give it a moment to receive retained message if any
    await asyncio.sleep(0.1)

    # Initialize all sinks
    event_sink = EventSink(cfg, get_session_id)
    radar_sink = RadarSink(cfg, get_session_id)
    touch_sink = TouchSink(cfg, get_session_id)
    _health_sink = HealthSink(cfg, get_session_id)
    _closables[:] = [radar_sink, touch_sink, event_sink]
    # Start all sink tasks
    _tasks.append(asyncio.create_task(event_sink.run()))
    _tasks.append(asyncio.create_task(radar_sink.run()))
    _tasks.append(asyncio.create_task(touch_sink.run()))
    _tasks.append(asyncio.create_task(_health_sink.run()))
    _tasks.append(asyncio.create_task(_session_watcher(cfg)))
    _tasks.append(asyncio.create_task(_fsm_watcher()))

    log.info("lantern_logging started: Radar(presence), Touch(session + touched), "
             "Events(discrete), Health(hourly)")

async def stop_logging():
    global _health_sink
    # Log final daily summary before stopping
    if _health_sink:
        _health_sink.close()
    
    for t in _tasks:
        t.cancel()
    for t in _tasks:
        try:
            await t
        except asyncio.CancelledError:
            pass
    _tasks.clear()

    for sink in _closables:
        try:
            sink.close()
        except Exception:
            log.exception("Failed to close %s", type(sink).__name__)
    _closables.clear()
    if _index:
        _index.close()
    log.info("lantern_logging stopped")

async def main():
    import signal
    cfg = LoggingConfig.from_external()
    await start_logging(cfg)
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop_event.set)
    await stop_event.wait()
    await stop_logging()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
