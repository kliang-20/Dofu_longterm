"""
lantern_brain.modulator
-----------------------
Phase-aware adaptive meditation modulator.
Refactored to monitor INHALE/HOLD phases for tension (Expansion resistance).
Includes 'Guard Bands' to ignore motor inrush current spikes.
"""

import time
import logging
import asyncio
from collections import deque
from typing import Dict, Any, Optional
from dataclasses import dataclass, field

from lantern_common.mqtt import mqtt_publish, mqtt_subscribe
from lantern_common.config import load

log = logging.getLogger("lantern.modulator")

@dataclass
class BreathCycle:
    """Data from one complete expansion cycle (Inhale + Hold)."""
    inhale_avg: float = 0.0
    hold_avg: float = 0.0
    peak_current: float = 0.0
    timestamp: float = 0.0

@dataclass
class ModulationState:
    """Current modulation parameters"""
    breath_scale: float = 1.0
    stress_level: str = "normal"
    last_update: float = 0.0
    cycles_completed: int = 0
    
    def to_dict(self) -> Dict[str, Any]:
        return {
            "breath_scale": round(self.breath_scale, 2),
            "stress_level": self.stress_level,
            "cycles_completed": self.cycles_completed,
            "ts": self.last_update
        }

class BreathingModulator:
    """
    Adapts breathing speed based on user resistance during expansion (Inhale).
    """
    
    def __init__(self):
        cfg = load("modulator") or {}
        
        # --- Tuning Parameters ---
        self.min_cycles_for_baseline = cfg.get("min_cycles_for_baseline", 3)
        self.cooldown_cycles = cfg.get("cooldown_cycles", 1) # Lowered to make it more responsive
        
        # We now rely primarily on RELATIVE changes (%) rather than absolute amps
        # as absolute amps vary wildly with battery level.
        self.min_change_pct = cfg.get("min_change_pct", 0.15)       # 15% change triggers adaptation
        self.absolute_min_amps = cfg.get("absolute_min_amps", 0.05) # Ignore noise below 50mA
        
        # --- Output Scaling ---
        self.scale_step = cfg.get("scale_step", 0.05)  
        self.min_scale = cfg.get("min_scale", 0.80)    # Faster breathing (more energized)
        self.max_scale = cfg.get("max_scale", 1.40)    # Slower breathing (calming)
        
        # --- Data Collection Buffers ---
        self.inhale_readings = []
        self.hold_readings = []
        self.current_phase = None
        self.phase_start_time = 0.0
        
        # Guard Band: Ignore data for X seconds after phase start (Inrush masking)
        self.guard_band_s = 0.5 
        
        # --- State ---
        self.cycle_history = deque(maxlen=5) # Keep last 5 cycles for rolling average
        self.cycles_since_adaptation = 0
        self.modulation = ModulationState()

    def _on_phase_change(self, new_phase: str):
        """Handle phase transitions."""
        old_phase = self.current_phase
        self.current_phase = new_phase
        self.phase_start_time = time.time()
        
        # TRIGGER LOGIC:
        # We analyze the cycle when we finish the 'Hold In' phase and start 'Exhale'.
        # Cycle flow: Inhale -> Hold In -> [ANALYZE] -> Exhale -> Hold Out
        if old_phase == "hold_in" and new_phase == "exhale":
            self._process_completed_cycle()
            
        # Clear buffers if we are starting a new expansion
        if new_phase == "inhale":
            self.inhale_readings = []
            self.hold_readings = []

    def _process_completed_cycle(self):
        """Calculate averages and run adaptation logic."""
        if not self.inhale_readings:
            log.debug("Skipping analysis: No inhale data collected.")
            return

        # 1. Compute Cycle Stats
        avg_inhale = sum(self.inhale_readings) / len(self.inhale_readings)
        avg_hold = sum(self.hold_readings) / len(self.hold_readings) if self.hold_readings else 0.0
        
        # Simple noise filter
        if avg_inhale < self.absolute_min_amps:
            log.debug(f"Signal too low ({avg_inhale:.3f}A), ignoring cycle.")
            return

        cycle = BreathCycle(
            inhale_avg=avg_inhale,
            hold_avg=avg_hold,
            timestamp=time.time()
        )
        
        self.modulation.cycles_completed += 1
        self.cycles_since_adaptation += 1
        self.cycle_history.append(cycle)
        
        log.info(f"Cycle [{self.modulation.cycles_completed}] Stats: Inhale={avg_inhale:.3f}A, Hold={avg_hold:.3f}A")
        
        # 2. Check Constraints
        if len(self.cycle_history) < self.min_cycles_for_baseline:
            return # Building baseline
            
        if self.cycles_since_adaptation < self.cooldown_cycles:
            return # In cooldown
            
        # 3. Run Adaptation
        self._adapt_to_cycle(cycle)

    def _adapt_to_cycle(self, current: BreathCycle):
        """Compare current cycle against baseline and adjust scale."""
        # Baseline = Average of previous cycles (excluding the one we just finished)
        # We use a moving average of the last few cycles to smooth out jitters.
        history_list = list(self.cycle_history)[:-1]
        baseline_inhale = sum(c.inhale_avg for c in history_list) / len(history_list)
        
        if baseline_inhale == 0: return

        # Calculate deviation (%)
        # Positive % = Tighter Grip (Higher Current)
        pct_change = (current.inhale_avg - baseline_inhale) / baseline_inhale
        
        old_scale = self.modulation.breath_scale
        new_scale = old_scale
        
        log.info(f"Analysis: Baseline={baseline_inhale:.3f}A vs Current={current.inhale_avg:.3f}A (Delta: {pct_change*100:+.1f}%)")

        # --- LOGIC: TENSION DETECTED (Squeeze) ---
        if pct_change > self.min_change_pct:
            # User is fighting the expansion -> Slow down to calm them
            new_scale = min(self.max_scale, old_scale + self.scale_step)
            self.modulation.stress_level = "tense"
            log.info(f"🌊 TENSION DETECTED. Slowing breath ({old_scale:.2f} -> {new_scale:.2f})")
            
        # --- LOGIC: RELAXATION DETECTED (Loose) ---
        elif pct_change < -self.min_change_pct:
            # User let go -> Speed up slightly to re-engage, or return to normal
            new_scale = max(self.min_scale, old_scale - self.scale_step)
            self.modulation.stress_level = "relaxed"
            log.info(f"🍃 RELAXATION DETECTED. Accelerating breath ({old_scale:.2f} -> {new_scale:.2f})")
            
        else:
            # Within margin of error
            self.modulation.stress_level = "normal"
            
        # Apply changes
        if new_scale != old_scale or self.modulation.stress_level != "normal":
            self.modulation.breath_scale = new_scale
            self.modulation.last_update = time.time()
            self.cycles_since_adaptation = 0 # Reset cooldown
            
            # Publish state update
            asyncio.create_task(
                mqtt_publish("lantern/state/modulation", self.modulation.to_dict(), qos=1)
            )

    async def start_monitoring(self):
        """Main asyncio task loop."""
        log.info("Starting Inhale-Aware Modulator...")
        
        async def monitor_current():
            async for topic, msg in mqtt_subscribe("lantern/sensor/current"):
                # GUARD BAND CHECK
                # If we are in the first 0.5s of a phase, ignore data (Inrush Spike)
                if (time.time() - self.phase_start_time) < self.guard_band_s:
                    continue

                amps = abs(msg.get("a", 0.0))
                
                # Only collect during expansion phases
                if self.current_phase == "inhale":
                    self.inhale_readings.append(amps)
                elif self.current_phase == "hold_in":
                    self.hold_readings.append(amps)

        async def monitor_phase():
            async for topic, msg in mqtt_subscribe("lantern/state/meditation"):
                phase = msg.get("phase")
                if phase and phase != self.current_phase:
                    self._on_phase_change(phase)

        await asyncio.gather(monitor_current(), monitor_phase())

# Singleton Accessor
_modulator = None
def get_modulator():
    global _modulator
    if _modulator is None:
        _modulator = BreathingModulator()
    return _modulator