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
    user_present: bool = False
    last_presence_detected: Optional[datetime] = None
    last_micro_session: Optional[datetime] = None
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
    micro_fallback_minute: int = 55
    daily_micro_limit: int = 8
    nudge_hours: tuple = (15,)
    nudge_minute: int = 0
    sleep_start_hour: int = 21  # 9pm
    sleep_end_hour: int = 7     # 7am
    nudge_timeout_minutes: int = 5
    presence_clear_minutes: int = 5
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
            micro_fallback_minute=cfg.get("micro_fallback_minute", 55),
            daily_micro_limit=cfg.get("daily_micro_limit", 8),
            nudge_hours=tuple(cfg.get("nudge_hours", [15])),
            nudge_minute=cfg.get("nudge_minute", 0),
            sleep_start_hour=cfg.get("sleep_start_hour", 21),
            sleep_end_hour=cfg.get("sleep_end_hour", 7),
            nudge_timeout_minutes=cfg.get("nudge_timeout_minutes", 5),
            presence_clear_minutes=cfg.get("presence_clear_minutes", 5),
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
    
    states = ['SLEEPING', 'IDLE', 'NUDGING', 'MICRO_SESSION', 'FULL_SESSION']
    
    def __init__(self, config: Optional[Config] = None):
        self.config = config or Config.from_config()
        self.context = Context()
        self.deployment = get_deployment_tracker()
        
        # Task management - only one sequence task runs at a time
        self._sequence_task: Optional[asyncio.Task] = None
        self._current_session = None  # MeditationSession being run, if any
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
        
        # Sleep/Wake transitions
        self.machine.add_transition('go_sleep', '*', 'SLEEPING')
        self.machine.add_transition('wake_up', 'SLEEPING', 'IDLE')
        
        # Nudging transitions
        self.machine.add_transition(
            'start_nudge', 'IDLE', 'NUDGING',
            conditions='_can_nudge'
        )
        self.machine.add_transition('stop_nudge', 'NUDGING', 'IDLE')
        
        # Micro session transitions
        self.machine.add_transition(
            'start_micro', 'IDLE', 'MICRO_SESSION',
            conditions=['_can_micro_session', '_can_hourly_micro_session']
        )
        self.machine.add_transition('finish_micro', 'MICRO_SESSION', 'IDLE')
        
        # Full session transitions
        self.machine.add_transition(
            'start_full', ['IDLE', 'NUDGING', 'MICRO_SESSION'], 'FULL_SESSION'
        )
        self.machine.add_transition('finish_full', 'FULL_SESSION', 'IDLE')
        
        # Touch triggers full session (including from sleep for user override)
        self.machine.add_transition(
            'touch_detected', ['IDLE', 'NUDGING', 'MICRO_SESSION', 'SLEEPING'], 'FULL_SESSION'
        )
    
    def _on_state_changed(self, event):
        """Callback after any state transition - publishes state event."""
        trigger = event.event.name if event else 'unknown'
        from_state = event.transition.source if event and event.transition else 'unknown'
        # Use detailed trigger_reason if available, otherwise use FSM trigger name
        reason = self.context.trigger_reason if self.context.trigger_reason else trigger
        self.context.trigger_reason = ""  # Reset after use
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
        """Check if the meditation reminder is allowed (fires regardless of presence)."""
        now = datetime.now()

        if now.hour not in self.config.nudge_hours:
            return False
        if any(session.date() == now.date() for session in self.deployment.session_times):
            return False
        if (self.context.last_nudge and
            now - self.context.last_nudge < timedelta(hours=1)):
            return False

        return True
    
    def _can_micro_session(self, event=None) -> bool:
        """Check if micro session is allowed based on daily limit."""
        daily_count = self.deployment.get_daily_micro_count()
        if daily_count >= self.config.daily_micro_limit:
            log.debug("Micro session blocked: daily limit (%d/%d)", 
                     daily_count, self.config.daily_micro_limit)
            return False
        
        return True
    
    def _can_hourly_micro_session(self, event=None) -> bool:
        """Skip micro session if full session happened in current hour."""
        now = datetime.now()
        
        if (self.context.last_full_session and 
            self.context.last_full_session.hour == now.hour and
            self.context.last_full_session.date() == now.date()):
            log.debug("Micro session blocked: full session in current hour")
            return False
        
        return True
    
    # -------------------------------------------------------------------------
    # Task Lifecycle Management
    # -------------------------------------------------------------------------
    
    async def _cancel_sequence_task(self, cause: Optional[str] = None):
        """Cancel and await the current sequence task if running."""
        if self._sequence_task is not None and not self._sequence_task.done():
            if self._current_session is not None:
                # Recorded in the session's cloud record (e.g. "sleep_time", "touch_hold")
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
        
        if self.state == 'SLEEPING':
            log.info("State: SLEEPING")
            await self._servo(base, 2000)
            
        elif self.state == 'IDLE':
            log.info("State: IDLE (base=%d, missed=%d days)", 
                    base, self.deployment.get_missed_days())
            # Skip servo command if coming from a session - the session runner
            # already positioned the servo smoothly to the target base position
            if previous_state in ('MICRO_SESSION', 'FULL_SESSION'):
                log.debug("Skipping servo move (already positioned by session)")
            else:
                # Moving from other states (wake up, nudge timeout) - use smooth transition
                await self._servo(base, 2000)
            
        elif self.state == 'NUDGING':
            log.info("State: NUDGING")
            self.context.last_nudge = datetime.now()
            self.context.nudging_start = datetime.now()
            self._sequence_task = asyncio.create_task(
                self._run_nudging_sequence()
            )
            
        elif self.state == 'MICRO_SESSION':
            log.info("State: MICRO_SESSION")
            self.context.last_micro_session = datetime.now()
            self.deployment.record_micro_session()
            self._sequence_task = asyncio.create_task(
                self._run_micro_session(base)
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
        
        # Set initial state
        if self._is_sleep_time():
            await self._transition_to('go_sleep')
        else:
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
                elif topic_str.endswith("/presence"):
                    self._handle_presence(msg)
                elif topic_str.endswith("/radar"):
                    self._handle_radar(msg)
                    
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
            elif self.state == 'SLEEPING':
                # Allow user to initiate macro session during sleep hours
                log.info("User initiated session during sleep hours")
                self.context.trigger_reason = "touch_hold_override_sleep"
                await self._transition_to('touch_detected')
            else:
                # Start a new full session
                self.context.trigger_reason = "touch_hold"
                await self._transition_to('touch_detected')
    
    def _handle_presence(self, msg: dict):
        """Handle ambient presence sensor events."""
        present = bool(msg.get("present", False))
        
        if present:
            self.context.last_presence_detected = datetime.now()
            if not self.context.user_present:
                self.context.user_present = True
                log.info("User presence detected (ambient)")
        else:
            self._check_presence_timeout()
    
    def _handle_radar(self, msg: dict):
        """Handle radar presence events."""
        if msg.get("presence", False):
            self.context.last_presence_detected = datetime.now()
            if not self.context.user_present:
                self.context.user_present = True
                log.info("User presence detected (radar, distance=%s)", 
                        msg.get("distance", "N/A"))
    
    def _check_presence_timeout(self):
        """Clear presence flag if no activity for configured duration."""
        if not self.context.user_present:
            return
            
        now = datetime.now()
        timeout = timedelta(minutes=self.config.presence_clear_minutes)
        
        if (self.context.last_presence_detected and
            now - self.context.last_presence_detected > timeout):
            self.context.user_present = False
            log.info("User presence cleared (timeout)")
    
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
        
        # Sleep/wake transitions
        if self._is_sleep_time():
            if self.state == 'FULL_SESSION':
                # A participant started a full session by holding the lantern during
                # sleep hours. Let it finish; _run_full_session returns to sleep after.
                # (Previously this cancelled the session within ~60 s.)
                return
            if self.state != 'SLEEPING':
                log.info("Sleep time - going to sleep")
                self.context.trigger_reason = "sleep_time"
                await self._transition_to('go_sleep')
            return  # Skip other checks during sleep
        elif self.state == 'SLEEPING':
            log.info("Wake time - waking up")
            self.context.trigger_reason = "wake_time"
            await self._transition_to('wake_up')
        
        # Meditation-time reminder (minute-precise, 2-min window absorbs scheduler drift)
        m = self.config.nudge_minute
        if (now.hour in self.config.nudge_hours and
            m <= now.minute < m + 2 and
            self.state == 'IDLE'):
            log.info("Meditation reminder time")
            self.context.trigger_reason = "reminder"
            await self._transition_to('start_nudge')
        
        # Micro sessions: opportunistic (on presence) with hourly fallback
        if self.state == 'IDLE':
            # Check if we've already done a micro session this hour
            did_micro_this_hour = (
                self.context.last_micro_session and
                self.context.last_micro_session.hour == now.hour and
                self.context.last_micro_session.date() == now.date()
            )
            
            # Also ensure at least 5 minutes since last micro (safety gap)
            min_gap_ok = (
                self.context.last_micro_session is None or
                now - self.context.last_micro_session >= timedelta(minutes=5)
            )
            
            if not did_micro_this_hour and min_gap_ok:
                # Path 1: Opportunistic - user detected, trigger now
                if self.context.user_present:
                    log.info("Micro session: user present, triggering opportunistically")
                    self.context.trigger_reason = "presence"
                    await self._transition_to('start_micro')
                
                # Path 2: Fallback - late in hour, trigger regardless
                elif now.minute >= self.config.micro_fallback_minute:
                    log.info("Micro session: end of hour fallback (minute %d)", now.minute)
                    self.context.trigger_reason = "schedule_fallback"
                    await self._transition_to('start_micro')
        
        # Nudging timeout
        if self.state == 'NUDGING' and self.context.nudging_start:
            timeout = timedelta(minutes=self.config.nudge_timeout_minutes)
            if now - self.context.nudging_start > timeout:
                log.info("Nudging timeout")
                self.context.trigger_reason = "timeout"
                await self._transition_to('stop_nudge')
    
    def _is_sleep_time(self) -> bool:
        """Check if current time is within sleep hours."""
        hour = datetime.now().hour
        start = self.config.sleep_start_hour
        end = self.config.sleep_end_hour
        
        if start < end:
            return start <= hour < end
        else:
            return hour >= start or hour < end
    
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
    
    async def _run_micro_session(self, base_inflation: int):
        """3 slow breathing cycles using MeditationSession class."""
        cancelled = False
        try:
            log.info("Starting micro session (base=%d)", base_inflation)
            
            from lantern_brain.meditation_session import MeditationSession
            trigger = self.context.trigger_reason or "unknown"
            session = MeditationSession(kind="micro", base_inflation=base_inflation, trigger=trigger)
            self._current_session = session
            await session.run()
            
            log.info("Micro session complete")
            
        except asyncio.CancelledError:
            log.info("Micro session cancelled")
            cancelled = True
            # Don't re-raise - we need to clean up the FSM state
        finally:
            self._current_session = None
            # Only transition if we weren't cancelled (canceller handles transition)
            if not cancelled and self.state == 'MICRO_SESSION':
                await self._transition_to('finish_micro')
    
    async def _run_full_session(self):
        """Full meditation session using MeditationSession class."""
        cancelled = False
        try:
            log.info("Starting full meditation session")
            
            from lantern_brain.meditation_session import MeditationSession
            trigger = self.context.trigger_reason or "unknown"
            session = MeditationSession(kind="macro", trigger=trigger)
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
                # Return to sleep if we're in sleep hours
                if self._is_sleep_time() and self.state == 'IDLE':
                    log.info("Returning to sleep after session during sleep hours")
                    self.context.trigger_reason = "post_session_sleep"
                    await self._transition_to('go_sleep')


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
