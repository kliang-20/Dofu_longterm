"""
FSM-based Lantern Orchestrator

Clean state machine implementation using transitions library for better reliability 
and maintainability. Uses asyncio.CancelledError for proper task lifecycle management.
"""
import asyncio
import logging
from datetime import datetime, timedelta
from dataclasses import dataclass
from typing import Optional

from transitions import Machine

from lantern_common.mqtt import mqtt_publish, mqtt_subscribe
from lantern_brain.deployment import get_deployment_tracker

log = logging.getLogger("lantern.orchestrator")


@dataclass
class Context:
    """Context tracking for FSM decisions."""
    last_nudge: Optional[datetime] = None
    last_full_session: Optional[datetime] = None
    nudging_start: Optional[datetime] = None
    # Trigger reason for more detailed logging
    trigger_reason: str = ""


@dataclass
class NudgeConfig:
    """Nudge behavior configuration."""
    target: int = 100           # position to inflate to
    pulse_low: int = 80         # lower bound of pulse
    pulse_high: int = 100       # upper bound of pulse
    move_ms: int = 800          # servo movement time
    hold_s: float = 1.5         # pause between movements
    pulse_count: int = 3        # pulses per burst
    cooldown_s: float = 30      # seconds between bursts


@dataclass 
class Config:
    """Orchestrator configuration."""
    nudge_hours: tuple = (15,)
    nudge_minute: int = 0
    nudge_timeout_minutes: int = 5
    nudge: NudgeConfig = None
    
    def __post_init__(self):
        if self.nudge is None:
            self.nudge = NudgeConfig()
    
    @classmethod
    def from_config(cls) -> 'Config':
        """Load config from config.yml."""
        from lantern_common.config import load
        cfg = load("orchestrator") or {}
        nudge_cfg = cfg.get("nudge", {})
        return cls(
            nudge_hours=tuple(cfg.get("nudge_hours", [15])),
            nudge_minute=cfg.get("nudge_minute", 0),
            nudge_timeout_minutes=cfg.get("nudge_timeout_minutes", 5),
            nudge=NudgeConfig(
                target=nudge_cfg.get("target", 100),
                pulse_low=nudge_cfg.get("pulse_low", 80),
                pulse_high=nudge_cfg.get("pulse_high", 100),
                move_ms=nudge_cfg.get("move_ms", 800),
                hold_s=nudge_cfg.get("hold_s", 1.5),
                pulse_count=nudge_cfg.get("pulse_count", 3),
                cooldown_s=nudge_cfg.get("cooldown_s", 30),
            ),
        )


class LanternOrchestrator:
    """
    FSM-based lantern controller using transitions library.
    
    Task Lifecycle:
    - Each state that runs a sequence has an associated asyncio.Task
    - Tasks are cancelled via asyncio.CancelledError (not boolean flags)
    - Cancellation is awaited to ensure clean shutdown before starting new tasks
    """
    
    states = ['IDLE', 'NUDGING', 'FULL_SESSION']

    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config.from_config()
        self.context = Context()
        self.deployment = get_deployment_tracker()
        
        # Task management - only one sequence task runs at a time
        self._sequence_task: Optional[asyncio.Task] = None
        self._current_session = None  # MeditationSession being run, if any
        self._entered_reason = ""     # trigger that led to the current state
        self._transition_lock = asyncio.Lock()
        
        # Initialize FSM
        self.machine = Machine(
            model=self,
            states=self.states,
            initial='IDLE',
            send_event=True,  # Pass EventData to callbacks
            after_state_change='_on_state_changed'
        )
        self._setup_transitions()
    
    def _setup_transitions(self):
        """Define all state transitions with guards."""
        
        # Nudging transitions
        self.machine.add_transition(
            'start_nudge', 'IDLE', 'NUDGING',
            conditions='_can_nudge'
        )
        self.machine.add_transition('stop_nudge', 'NUDGING', 'IDLE')
        
        # Full session transitions
        self.machine.add_transition(
            'start_full', ['IDLE', 'NUDGING'], 'FULL_SESSION'
        )
        self.machine.add_transition('finish_full', 'FULL_SESSION', 'IDLE')
        
        # Hold gesture triggers a full session
        self.machine.add_transition(
            'touch_detected', ['IDLE', 'NUDGING'], 'FULL_SESSION'
        )
    
    def _on_state_changed(self, event):
        """Callback after any state transition - publishes state event."""
        trigger = event.event.name if event else 'unknown'
        from_state = event.transition.source if event and event.transition else 'unknown'
        # Use detailed trigger_reason if available, otherwise use FSM trigger name
        reason = self.context.trigger_reason if self.context.trigger_reason else trigger
        self.context.trigger_reason = ""  # Reset after use
        # Keep why we entered this state: the session runner starts after this
        # callback and needs it for the session record (was always "unknown").
        self._entered_reason = reason
        asyncio.create_task(self._publish_state_change(from_state, reason))
    
    async def _publish_state_change(self, from_state: str, trigger: str):
        """Publish FSM state change to MQTT with from/to states."""
        await mqtt_publish(
            "lantern/state/fsm",
            {
                "from": from_state,
                "state": self.state,
                "trigger": trigger,
                "timestamp": datetime.now().isoformat()
            },
            qos=1
        )
    
    # -------------------------------------------------------------------------
    # Guard Conditions
    # -------------------------------------------------------------------------
    
    def _can_nudge(self, event=None) -> bool:
        """Check if the meditation reminder is allowed."""
        now = datetime.now()

        if now.hour not in self.config.nudge_hours:
            return False
        if any(session.date() == now.date() for session in self.deployment.session_times):
            return False
        if (self.context.last_nudge and
            now - self.context.last_nudge < timedelta(hours=1)):
            return False

        return True
    
    # -------------------------------------------------------------------------
    # Task Lifecycle Management
    # -------------------------------------------------------------------------
    
    async def _cancel_sequence_task(self, cause: Optional[str] = None):
        """Cancel and await the current sequence task if running."""
        if self._sequence_task is not None and not self._sequence_task.done():
            if self._current_session is not None:
                # Recorded in the session's cloud record (e.g. "touch_hold", "timeout")
                self._current_session.cancel_cause = cause
            log.debug("Cancelling current sequence task")
            self._sequence_task.cancel()
            try:
                await self._sequence_task
            except asyncio.CancelledError:
                pass
            log.debug("Sequence task cancelled")
        self._sequence_task = None
    
    async def _transition_to(self, trigger: str) -> bool:
        """
        Perform a state transition safely.
        
        This method:
        1. Acquires a lock to prevent concurrent transitions
        2. Cancels any running sequence task and waits for it to stop
        3. Triggers the FSM transition
        4. Starts the new state's sequence task if applicable
        
        Returns True if transition succeeded, False otherwise.
        """
        async with self._transition_lock:
            # Capture previous state before transition for context
            previous_state = self.state
            
            # Cancel current task and WAIT for it to finish before transitioning
            await self._cancel_sequence_task(cause=self.context.trigger_reason or trigger)
            
            # Get the trigger method from FSM
            trigger_method = getattr(self, trigger, None)
            if trigger_method is None:
                log.error("Unknown trigger: %s", trigger)
                return False
            
            # Attempt the transition (may fail if guard rejects)
            try:
                result = trigger_method()
                if result is False:
                    log.debug("Transition %s rejected by guard", trigger)
                    return False
            except Exception as e:
                log.debug("Transition %s failed: %s", trigger, e)
                return False
            
            # Start the appropriate sequence for the new state
            await self._start_state_sequence(previous_state=previous_state)
            return True
    
    async def _start_state_sequence(self, previous_state: str = None):
        """Start the sequence task for the current state.
        
        Args:
            previous_state: The state we're transitioning from, used to determine
                           if servo positioning was already handled by session runners.
        """
        base = self.deployment.get_current_base_inflation()
        
        if self.state == 'IDLE':
            log.info("State: IDLE (base=%d, missed=%d days)", 
                    base, self.deployment.get_missed_days())
            # Skip servo command if coming from a full session - the session runner
            # already positioned the servo smoothly to the target base position
            if previous_state == 'FULL_SESSION':
                log.debug("Skipping servo move (already positioned by session)")
            else:
                # Moving from other states (startup, nudge timeout) - use smooth transition
                await self._servo(base, 2000)
            
        elif self.state == 'NUDGING':
            log.info("State: NUDGING")
            self.context.last_nudge = datetime.now()
            self.context.nudging_start = datetime.now()
            self._sequence_task = asyncio.create_task(
                self._run_nudging_sequence()
            )
            
        elif self.state == 'FULL_SESSION':
            log.info("State: FULL_SESSION")
            self._sequence_task = asyncio.create_task(
                self._run_full_session()
            )
    
    # -------------------------------------------------------------------------
    # Main Loop
    # -------------------------------------------------------------------------
    
    async def run(self):
        """Main orchestrator loop."""
        log.info("Starting FSM-based lantern orchestrator")

        # Nothing can be mid-session at startup: close any session a crash,
        # restart or power cut left open so it isn't stuck "in_progress".
        try:
            from lantern_cloud import session_journal
            session_journal.reconcile_open("interrupted")
        except Exception:
            log.exception("Session journal reconcile failed")

        # Likewise clear the retained "current session" topic. A session that was
        # killed mid-run never cleared it, so logging would tag every radar row and
        # event with that dead session_id after the restart.
        await mqtt_publish("lantern/state/session",
                           {"session_id": None, "ts": datetime.now().timestamp()},
                           qos=1, retain=True)
        
        # Set initial state
        await self._start_state_sequence()  # Start IDLE sequence
        
        # Run concurrent event loops
        try:
            await asyncio.gather(
                self._sensor_loop(),
                self._scheduler_loop()
            )
        except asyncio.CancelledError:
            log.info("Orchestrator cancelled")
        finally:
            await self._cancel_sequence_task()
    
    async def _sensor_loop(self):
        """Process sensor events from MQTT."""
        try:
            async for topic, msg in mqtt_subscribe("lantern/sensor/#"):
                topic_str = (
                    getattr(topic, "topic", None) or 
                    getattr(topic, "name", None) or 
                    str(topic)
                )
                
                if topic_str.endswith("/touch/gesture"):
                    await self._handle_touch(msg)
                    
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Sensor loop failed")
    
    async def _handle_touch(self, msg: dict):
        """Handle touch gesture events."""
        if msg.get("gesture") == "hold":
            log.info("Hold gesture detected (current state: %s)", self.state)
            if self.state == 'FULL_SESSION':
                # During full (macro) session, hold gesture is ignored to prevent
                # accidental cancellation - let the session complete naturally
                log.debug("Ignoring hold gesture during full session")
                return
            else:
                # Start a new full session
                self.context.trigger_reason = "touch_hold"
                await self._transition_to('touch_detected')
    
    async def _scheduler_loop(self):
        """Time-based event scheduler."""
        while True:
            try:
                await self._scheduler_tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Scheduler error")
            
            await asyncio.sleep(60)
    
    async def _scheduler_tick(self):
        """Single scheduler iteration."""
        now = datetime.now()
        
        # Meditation-time reminder (minute-precise, 2-min window absorbs scheduler drift)
        m = self.config.nudge_minute
        if (now.hour in self.config.nudge_hours and
            m <= now.minute < m + 2 and
            self.state == 'IDLE'):
            log.info("Meditation reminder time")
            self.context.trigger_reason = "reminder"
            await self._transition_to('start_nudge')
        
        # Nudging timeout
        if self.state == 'NUDGING' and self.context.nudging_start:
            timeout = timedelta(minutes=self.config.nudge_timeout_minutes)
            if now - self.context.nudging_start > timeout:
                log.info("Nudging timeout")
                self.context.trigger_reason = "timeout"
                await self._transition_to('stop_nudge')
    
    # -------------------------------------------------------------------------
    # Hardware Commands
    # -------------------------------------------------------------------------
    
    async def _servo(self, pos: int, ms: int = 500):
        """Send servo command and wait for movement to complete."""
        pos = max(0, min(100, pos))
        await mqtt_publish("lantern/cmd/servo", {"pos": pos, "t": ms}, qos=1)
        if ms > 0:
            await asyncio.sleep(ms / 1000.0)
    
    async def _vibe(self, power: float, duration: float):
        """Send vibration command."""
        await mqtt_publish(
            "lantern/cmd/vibe",
            {"mode": "pulse", "on_ms": 120, "off_ms": 120,
             "power": power, "repeats": int(duration * 4)},
            qos=1
        )
        await asyncio.sleep(duration)

    async def _play_reminder_sound(self):
        """Play the meditation reminder tone (distinct from the session gong)."""
        await mqtt_publish(
            "lantern/cmd/speaker",
            {"cmd": "play", "file": "reminder.wav"},
            qos=1
        )
    
    # -------------------------------------------------------------------------
    # Sequence Implementations
    # -------------------------------------------------------------------------
    
    async def _run_nudging_sequence(self):
        """
        Meditation-time reminder - calm and clear, perceptible whether or not
        the user is present.

        Inflates fully and holds, plays the reminder sound at onset, then gently
        re-tings on a cooldown. Runs until answered (touch) or timeout (scheduler).
        """
        nc = self.config.nudge
        try:
            await self._servo(nc.target, 1000)       # inflate to max and hold
            await self._play_reminder_sound()         # reminder tone at onset

            while True:
                await asyncio.sleep(nc.cooldown_s)     # calm re-ting cadence
                await self._play_reminder_sound()

        except asyncio.CancelledError:
            log.info("Reminder sequence cancelled")
            # Don't re-raise - let the canceller handle the transition
    
    async def _run_full_session(self):
        """Full meditation session using MeditationSession class."""
        cancelled = False
        try:
            log.info("Starting full meditation session")
            
            from lantern_brain.meditation_session import MeditationSession
            trigger = self._entered_reason or "unknown"
            session = MeditationSession(kind="macro", trigger=trigger,
                                        base_inflation=self.deployment.get_current_base_inflation())
            self._current_session = session
            await session.run()
            
            # Track completion
            self.context.last_full_session = datetime.now()
            self.deployment.record_session()
            
            # Reset to default base (not escalated) with smooth transition
            # Servo is currently at exhale position (0), so use longer duration for smooth return
            default_base = self.deployment.get_default_base_inflation()
            await self._servo(default_base, 2500)
            log.info("Full session complete (base=%d)", default_base)
            
        except asyncio.CancelledError:
            log.info("Full session cancelled")
            cancelled = True
            # Don't re-raise - we need to clean up the FSM state
        except Exception:
            log.exception("Full session failed")
        finally:
            self._current_session = None
            # Only transition if we weren't cancelled (canceller handles transition)
            if not cancelled and self.state == 'FULL_SESSION':
                await self._transition_to('finish_full')


async def main():
    """Entry point."""
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    )
    
    orchestrator = LanternOrchestrator()
    
    try:
        await orchestrator.run()
    except KeyboardInterrupt:
        log.info("Shutting down...")

if __name__ == "__main__":
    asyncio.run(main())
