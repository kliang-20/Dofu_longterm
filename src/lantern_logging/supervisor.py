from __future__ import annotations
import asyncio, logging, time, json
from typing import Optional
from lantern_common.mqtt import mqtt_subscribe, mqtt_publish

from .config import LoggingConfig
from .sinks import (
    EventSink,
    IMUSink,
    CurrentSink,
    LoudnessSink,
    RadarSink,
    HealthSink,
)
from .session_index import SessionIndex

log = logging.getLogger("lantern_logging.supervisor")

_current_session_id: Optional[str] = None
_current_kind: Optional[str] = None
_current_phase: Optional[str] = None
_index: SessionIndex | None = None
_health_sink: HealthSink | None = None
_tasks: list[asyncio.Task] = []

def get_session_id() -> Optional[str]:
    return _current_session_id

def get_phase() -> Optional[str]:
    return _current_phase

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
                cfg_json = json.dumps(payload.get("cfg") or {}, separators=(',', ':'))
                _index.upsert_session_start(_current_session_id or "", _current_kind or "", payload.get("ts", time.time()), cfg_json)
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
                elif kind == "micro":
                    _health_sink.record_micro()
            
            log.info("Session finished: %s status=%s", sid, status)
            _current_session_id = None
            _current_kind = None

async def _phase_watcher():
    """Track current breathing phase for phase-aware sinks."""
    global _current_phase
    async for _, payload in mqtt_subscribe("lantern/state/meditation"):
        _current_phase = payload.get("phase")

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
    imu_sink = IMUSink(cfg, get_session_id)
    current_sink = CurrentSink(cfg, get_session_id)
    loudness_sink = LoudnessSink(cfg, get_session_id)
    radar_sink = RadarSink(cfg, get_session_id)
    _health_sink = HealthSink(cfg, get_session_id)
    # Start all sink tasks
    _tasks.append(asyncio.create_task(event_sink.run()))
    _tasks.append(asyncio.create_task(imu_sink.run()))
    _tasks.append(asyncio.create_task(current_sink.run(get_phase)))
    _tasks.append(asyncio.create_task(loudness_sink.run()))
    _tasks.append(asyncio.create_task(radar_sink.run()))
    _tasks.append(asyncio.create_task(_health_sink.run()))
    _tasks.append(asyncio.create_task(_session_watcher(cfg)))
    _tasks.append(asyncio.create_task(_phase_watcher()))
    _tasks.append(asyncio.create_task(_fsm_watcher()))

    log.info("lantern_logging started: IMU(session), Current(session+phase), "
             "Loudness(1Hz), Radar(presence), Events(discrete), Health(hourly)")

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
