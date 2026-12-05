import asyncio, random, time
import logging
from datetime import datetime
from lantern_common.mqtt import mqtt_publish

try:  # cloud session records; never let this break a session
    from lantern_cloud import session_journal
except Exception:  # pragma: no cover
    session_journal = None

log = logging.getLogger("lantern.meditation_session")

# ──────────────────────────── Audio Helpers ────────────────────────────
# Default durations (seconds) for guidance/kirsten audio files.
# Override per-guide in config: guidance.audio_durations.<guide_id>.<file>
_KIRSTEN_DURATIONS: dict[str, float] = {
    "welcome.wav": 13.6,
    "stage-1.wav": 15.8,
    "stage-1-mid.wav": 7.1,
    "stage-2.wav": 12.6,
    "stage-3.wav": 13.3,
    "stage-3-return-reminder-1.wav": 23.6,
    "stage-3-return-reminder-2.wav": 15.7,
    "stage-4.wav": 14.2,
    "end.wav": 23.7,
    "zen_gong.wav": 5.0,
}


def _get_guide_id() -> str:
    """Get guide ID from config (default: kirsten)."""
    try:
        from lantern_common.config import get_config
        return get_config().get("guidance", {}).get("guide_id", "kirsten")
    except Exception:
        return "kirsten"


def _get_audio_durations() -> dict[str, float]:
    """Return per-file durations for the current guide.

    Config path: guidance.audio_durations.<guide_id> — keys are filenames,
    values are seconds. Merged on top of kirsten defaults so only changed
    files need entries.
    """
    try:
        from lantern_common.config import get_config
        guide_id = _get_guide_id()
        overrides = get_config().get("guidance", {}).get("audio_durations", {}).get(guide_id, {})
        return {**_KIRSTEN_DURATIONS, **overrides}
    except Exception:
        return _KIRSTEN_DURATIONS


def _get_flow_flag(flag: str) -> bool:
    """Return a per-guide boolean flow override (default False).

    Config path: guidance.flow_overrides.<guide_id>.<flag>

    Example — skip stage-1-mid for a guide whose stage-1.wav already
    contains that content:
        guidance:
          flow_overrides:
            dominic:
              skip_stage1_mid: true
    """
    try:
        from lantern_common.config import get_config
        guide_id = _get_guide_id()
        return bool(get_config().get("guidance", {}).get("flow_overrides", {}).get(guide_id, {}).get(flag, False))
    except Exception:
        return False


async def play_gong():
    """Play zen gong sound."""
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": "zen_gong.wav"}, qos=1)


async def play_guidance(filename: str) -> float:
    """Play guidance audio file and return its duration."""
    guide_id = _get_guide_id()
    path = f"guidance/{guide_id}/{filename}"
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": path}, qos=1)
    return _get_audio_durations().get(filename, 10.0)


def _get_bg_music() -> str:
    """Pick a random background music file from config."""
    try:
        from lantern_common.config import get_config
        choices = get_config().get("guidance", {}).get("bg_music", ["relax"])
    except Exception:
        choices = ["relax"]
    pick = random.choice(choices)
    return f"{pick}.wav" if not pick.endswith(".wav") else pick


async def start_bg_music(filename: str = "relax.wav"):
    """Start background music loop."""
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "play", "file": filename, "loop": True}, qos=1)


async def stop_bg_music():
    """Stop background music loop."""
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "stop"}, qos=1)


async def stop_all_audio():
    """Stop looping audio."""
    await mqtt_publish("lantern/cmd/speaker", {"cmd": "stop"}, qos=1)


# ──────────────────────────── Actuator Helpers ────────────────────────────
async def send_servo(angle: int, dur_ms: int):
    """Move to absolute servo angle (0‑180°) over dur_ms."""
    await mqtt_publish("lantern/cmd/servo", {"pos": angle, "t": dur_ms}, qos=1)


async def vibe(pattern: str, power=1.0, duration=10):
    """Vibration patterns: 'soothe' (sweep), 'transition' (pulses), or 'off'."""
    if pattern == "soothe":
        await mqtt_publish("lantern/cmd/vibe",
                           {"mode": "sweep", "on_ms": 300, "off_ms": 800,
                            "power": 0.5, "duration": duration}, qos=1)
    elif pattern == "transition":
        await mqtt_publish("lantern/cmd/vibe",
                           {"mode": "pulse", "on_ms": 150, "off_ms": 750,
                            "power": power, "repeats": 3}, qos=1)
    else:
        await mqtt_publish("lantern/cmd/vibe", {"mode": "off"}, qos=1)


def _load_breath_cfg():
    """Best‑effort loader. Looks for a config provider in lantern_common, then JSON/YAML files.
    Expected shape:
    {
        "breathing": {
            "deep":   {"inhale_ms": 4000, "exhale_ms": 4500, "angle": 120},
            "normal": {"inhale_ms": 3000, "exhale_ms": 3500, "angle": 90},
            "macro": {
                "anchor_duration_s": 15,
                "deep_breath_count": 3,
                "cyclic_duration_s": 120,
                "closing_breath_count": 3
            }
        }
    }
    """
    # 1) try a helper in lantern_common
    try:
        from lantern_common.config import get_config  # type: ignore
        cfg = get_config()
        return cfg.get("breathing", {})
    except Exception:
        pass

    import os, json
    for fname in ("config.json", "config.yaml", "config.yml"):
        if os.path.exists(fname):
            try:
                if fname.endswith(".json"):
                    with open(fname) as f:
                        return json.load(f).get("breathing", {})
                else:
                    import yaml  # type: ignore
                    with open(fname) as f:
                        return yaml.safe_load(f).get("breathing", {})
            except Exception:
                break
    # Fallback defaults
    return {
        "deep":   {"inhale_ms": 4000, "exhale_ms": 4500, "angle": 120},
        "normal": {"inhale_ms": 3000, "exhale_ms": 3500, "angle": 90},
    }


class MeditationSession:
    """Guided breathing for the Lantern.

    Two modes:
      * macro  – the original multi‑stage flow (anchor, cyclic, etc.)
      * micro  – just 3 slow deep breaths

    Breath durations/angles are read from config. All timing is fixed.
    """

    def __init__(self, kind: str = "macro", base_inflation: int = 0,
                 trigger: str = "unknown", escalation: int = 0, preview: bool = False):
        self.kind = kind
        self.base_inflation = base_inflation  # Position to return to at end of micro
        self.trigger = trigger  # What caused session start (e.g., "touch", "hold", "idle")
        self.escalation = escalation  # Number of nudges before session (0=voluntary)
        self.preview = preview  # If True, truncates after first Stage 3 reminder
        self.session_id = f"md-{kind}-{time.time()}"
        self._start_time = time.time()
        self.bg_music = None        # background track actually played (macro)
        self.cancel_cause = None    # set by the orchestrator before it cancels us
        self._journal_start = None
        breaths = _load_breath_cfg()
        deep = breaths.get("deep", {})
        normal = breaths.get("normal", {})
        
        # Breathing parameters from config
        self.base_deep_inhale_ms   = int(deep.get("inhale_ms", 4000))
        self.base_deep_exhale_ms   = int(deep.get("exhale_ms", 4500))
        self.base_deep_pause_in_ms = int(deep.get("in_pause_ms", 750))
        self.base_deep_pause_out_ms = int(deep.get("out_pause_ms", 500))
        self.deep_angle            = int(deep.get("angle", 120))
        self.base_norm_inhale_ms   = int(normal.get("inhale_ms", 3000))
        self.base_norm_exhale_ms   = int(normal.get("exhale_ms", 3500))
        self.base_norm_pause_in_ms = int(normal.get("in_pause_ms", 750))
        self.base_norm_pause_out_ms = int(normal.get("out_pause_ms", 500))
        self.norm_angle            = int(normal.get("angle", 90))

        # Macro session phase configuration
        macro = breaths.get("macro", {})
        self.anchor_duration_s    = int(macro.get("anchor_duration_s", 15))
        self.deep_breath_count    = int(macro.get("deep_breath_count", 3))
        self.cyclic_duration_s    = int(macro.get("cyclic_duration_s", 120))
        self.closing_breath_count = int(macro.get("closing_breath_count", 3))

        self._cancelled = asyncio.Event()

    def cancel(self):
        self._cancelled.set()

    async def _publish_phase(self, phase: str):
        """Publish current breathing phase to state topic."""
        await mqtt_publish("lantern/state/meditation", {
            "phase": phase,
            "session_id": self.session_id,
            "ts": time.time()
        }, qos=1)

    async def _deep_breath(self):
        await self._publish_phase("inhale")
        await send_servo(self.deep_angle, self.base_deep_inhale_ms)
        await asyncio.sleep(self.base_deep_inhale_ms / 1000)
        await self._publish_phase("pause_in")
        await asyncio.sleep(self.base_deep_pause_in_ms / 1000)
        await self._publish_phase("exhale")
        await send_servo(0, self.base_deep_exhale_ms)
        await asyncio.sleep(self.base_deep_exhale_ms / 1000)
        await self._publish_phase("pause_out")
        await asyncio.sleep(self.base_deep_pause_out_ms / 1000)

    async def _cyclic_breath(self):
        await self._publish_phase("inhale")
        await send_servo(self.norm_angle, self.base_norm_inhale_ms)
        await asyncio.sleep(self.base_norm_inhale_ms / 1000)
        await self._publish_phase("pause_in")
        await asyncio.sleep(self.base_norm_pause_in_ms / 1000)
        await self._publish_phase("exhale")
        await send_servo(0, self.base_norm_exhale_ms)
        await asyncio.sleep(self.base_norm_exhale_ms / 1000)
        await self._publish_phase("pause_out")
        await asyncio.sleep(self.base_norm_pause_out_ms / 1000)

    async def _macro_flow(self):
        """Guided meditation flow with voice guidance.
        
        Stage 1: Anchoring (~90s) - gong, welcome, stage-1, stage-1-mid
        Stage 2: Deep breaths - stage-2 audio, then 3 deep breaths
        Stage 3: Cyclic breathing - stage-3, relax loop, reminders at 1/3 and 2/3
        Stage 4: Closing - stage-4 audio, 3 deep breaths
        Ending: end audio with vibration, final gong
        """
        # ──────────────── STAGE 1: ANCHORING ────────────────
        log.info("Stage 1: Anchoring")
        await asyncio.gather(
            play_gong(),
            send_servo(0, 5000),  # slow, calm settle to neutral from wherever it is
            vibe("soothe", duration=self.anchor_duration_s + 60),
        )
        
        await asyncio.sleep(5)  # 5s after gong
        if self._cancelled.is_set(): return
        
        dur = await play_guidance("welcome.wav")  # 13.6s
        await asyncio.sleep(dur)
        if self._cancelled.is_set(): return
        
        dur = await play_guidance("stage-1.wav")
        await asyncio.sleep(30)  # stage-1-mid fires 30s after stage-1 starts
        if self._cancelled.is_set(): return

        if not _get_flow_flag("skip_stage1_mid"):
            dur = await play_guidance("stage-1-mid.wav")
            await asyncio.sleep(dur + 2)
            if self._cancelled.is_set(): return
        
        await play_gong()  # End of stage 1
        
        # ──────────────── STAGE 2: DEEP BREATHS ────────────────
        log.info("Stage 2: Deep breaths")
        await asyncio.sleep(3)
        if self._cancelled.is_set(): return
        
        dur = await play_guidance("stage-2.wav")  # 12.6s
        await asyncio.sleep(dur)
        if self._cancelled.is_set(): return
        
        await vibe("off")  # Stop anchoring vibration
        
        for i in range(self.deep_breath_count):
            if self._cancelled.is_set(): return
            log.info("Deep breath %d/%d", i + 1, self.deep_breath_count)
            await self._deep_breath()
        
        await play_gong()  # End of stage 2
        
        # ──────────────── STAGE 3: CYCLIC BREATHING ────────────────
        log.info("Stage 3: Cyclic breathing (%ds)", self.cyclic_duration_s)
        await asyncio.sleep(3)
        if self._cancelled.is_set(): return
        
        dur = await play_guidance("stage-3.wav")  # 13.3s
        await asyncio.sleep(dur)
        if self._cancelled.is_set(): return
        
        self.bg_music = _get_bg_music()
        await start_bg_music(self.bg_music)  # Start background loop
        
        # Cyclic breathing with reminders at 1/3 and 2/3
        third = self.cyclic_duration_s / 3
        start = time.monotonic()
        reminder1_played = False
        reminder2_played = False
        
        while time.monotonic() - start < self.cyclic_duration_s:
            if self._cancelled.is_set(): return
            
            elapsed = time.monotonic() - start
            
            # Play reminders at 1/3 and 2/3 through
            if not reminder1_played and elapsed >= third:
                log.info("Stage 3: Return reminder 1")
                await play_guidance("stage-3-return-reminder-1.wav")
                reminder1_played = True
                if self.preview:
                    break
            if not reminder2_played and elapsed >= 2 * third:
                log.info("Stage 3: Return reminder 2")
                await play_guidance("stage-3-return-reminder-2.wav")
                reminder2_played = True
            
            await self._cyclic_breath()
        
        await stop_bg_music()  # Stop relax.wav
        await play_gong()  # End of stage 3
        
        # ──────────────── STAGE 4: CLOSING ────────────────
        log.info("Stage 4: Closing")
        await asyncio.sleep(3)
        if self._cancelled.is_set(): return
        
        dur = await play_guidance("stage-4.wav")  # 14.2s
        await asyncio.sleep(dur)
        if self._cancelled.is_set(): return
        
        for i in range(self.closing_breath_count):
            if self._cancelled.is_set(): return
            log.info("Closing breath %d/%d", i + 1, self.closing_breath_count)
            await self._deep_breath()
        
        await play_gong()
        
        # ──────────────── ENDING ────────────────
        log.info("Ending")
        await vibe("soothe", duration=30)  # Vibration during end audio
        
        dur = await play_guidance("end.wav")  # 23.7s
        await asyncio.sleep(dur)
        
        await vibe("off")
        await play_gong()
        await asyncio.sleep(3)  # Let gong finish

    async def _micro_flow(self):
        """Quick 3-breath session with gong bookends."""
        await asyncio.gather(
            play_gong(),
            send_servo(0, 3000),
        )
        await asyncio.sleep(4)
        
        for i in range(3):
            if self._cancelled.is_set(): return
            log.info("Micro breath %d/3", i + 1)
            await self._deep_breath()
        
        await play_gong()
        await asyncio.sleep(4)
        await send_servo(self.base_inflation, 1000)

    def _journal_begin(self):
        if session_journal is None:
            return
        try:
            started = datetime.now().astimezone()
            kind = "preview" if self.preview else self.kind
            self._journal_start = session_journal.start_record(
                doc_id=session_journal.doc_id_for(started, kind),
                session_id=self.session_id, kind=kind, trigger=self.trigger,
                escalation=self.escalation, guide_id=_get_guide_id(), started=started)
            session_journal.append(self._journal_start)
        except Exception:
            log.exception("Session journal start failed")

    def _journal_end(self, end_reason: str):
        if session_journal is None or self._journal_start is None:
            return
        try:
            session_journal.append(session_journal.end_record(
                self._journal_start, datetime.now().astimezone(),
                status="completed" if end_reason == "finished" else "aborted",
                end_reason=end_reason,
                duration_s=round(time.time() - self._start_time, 1),
                cancel_cause=self.cancel_cause, bg_music=self.bg_music))
        except Exception:
            log.exception("Session journal end failed")

    async def run(self):
        end_reason = "finished"
        self._journal_begin()
        try:
            # Publish session_id to retained topic for logging sinks
            await mqtt_publish("lantern/state/session", {
                "session_id": self.session_id,
                "kind": self.kind,
                "ts": time.time()
            }, qos=1, retain=True)
            
            await mqtt_publish("lantern/event/meditation_session_started", {
                "ts": time.time(),
                "session_id": self.session_id,
                "kind": self.kind,
                "trigger": self.trigger,
                "escalation": self.escalation,
            }, qos=1)
            
            if self.kind == "micro":
                await self._micro_flow()
            else:
                await self._macro_flow()
            if self._cancelled.is_set():
                end_reason = "cancelled"
        except asyncio.CancelledError:
            # The orchestrator cancels the task (not session.cancel()), so mark it here;
            # previously these sessions were logged with result "ok".
            self._cancelled.set()
            end_reason = "cancelled"
            raise
        except Exception:
            end_reason = "error"
            raise
        finally:
            self._journal_end(end_reason)
            await stop_all_audio()
            await vibe("off")
            await mqtt_publish("lantern/cmd/led", {"mode": "off"}, qos=1)

            await mqtt_publish("lantern/event/meditation_session_finished", {
                "ts": time.time(),
                "session_id": self.session_id,
                "kind": self.kind,
                "duration_s": round(time.time() - self._start_time, 1),
                "result": "cancelled" if self._cancelled.is_set() else "ok",
            }, qos=1)
            
            # Clear session_id retained topic
            await mqtt_publish("lantern/state/session", {
                "session_id": None,
                "ts": time.time()
            }, qos=1, retain=True)
