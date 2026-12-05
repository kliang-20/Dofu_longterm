#!/usr/bin/env python
"""
analyze_tension.py
------------------
A diagnostic tool to determine which breathing phase (Inhale, Hold, Exhale)
provides the best signal-to-noise ratio for detecting user grip tension.
"""

import asyncio
import logging
import sys
import time
from collections import defaultdict
from dataclasses import dataclass, field
from typing import List, Dict

# Adjust path to find lantern_common
from pathlib import Path
sys.path.insert(0, str(Path.home() / "lantern/src"))

from lantern_common.mqtt import mqtt_publish, mqtt_subscribe

# --- Configuration ---
SERVO_TOPIC = "lantern/cmd/servo"
SENSOR_TOPIC = "lantern/sensor/current"
BREATH_TIME = 4000  # 4 seconds inhale/exhale
HOLD_TIME = 2000    # Extended hold to get good readings
CYCLES_PER_TEST = 3

@dataclass
class PhaseStats:
    """Stores readings for the currently active phase."""
    active: bool = False
    phase_name: str = ""
    condition: str = ""
    readings: List[float] = field(default_factory=list)

    def start(self, name: str, condition: str):
        self.active = True
        self.phase_name = name
        self.condition = condition
        self.readings = []

    def stop(self) -> float:
        self.active = False
        if not self.readings:
            return 0.0
        return sum(self.readings) / len(self.readings)

# Global collectors
current_phase = PhaseStats()
history: Dict[str, List[float]] = defaultdict(list)

async def monitor_current():
    """Background task to listen for current readings."""
    print(f"   [System] Listening to {SENSOR_TOPIC}...")
    async for topic, msg in mqtt_subscribe(SENSOR_TOPIC):
        # Only record if we are inside an active test phase
        if current_phase.active:
            amps = abs(msg.get("a", 0.0))
            current_phase.readings.append(amps)

async def execute_phase(phase_name: str, angle: int, duration_ms: int):
    """Executes a movement/pause, records data, and prints immediate stats."""
    
    # 1. Start Recording
    current_phase.start(phase_name, current_phase.condition)
    
    # 2. Send Command (if angle is None, it's just a wait/hold)
    if angle is not None:
        await mqtt_publish(SERVO_TOPIC, {"pos": angle, "t": duration_ms}, qos=1)
    
    # 3. Wait for the duration
    # We ignore network latency here for simplicity, assuming duration >> latency
    await asyncio.sleep(duration_ms / 1000)
    
    # 4. Stop Recording & Calculate Average
    avg_amps = current_phase.stop()
    
    # 5. Store in History (e.g., 'relaxed_inhale')
    history_key = f"{current_phase.condition}_{phase_name}"
    history[history_key].append(avg_amps)
    
    # 6. Real-time Printout
    # Format: "  > inhale: 0.150 A (12 samples)"
    count = len(current_phase.readings)
    print(f"    > {phase_name:<9}: \033[33m{avg_amps:.3f} A\033[0m ({count} samples)")

async def run_breath_cycle(cycle_num: int):
    """Performs one full breath cycle."""
    print(f"  Cycle {cycle_num}:")
    
    # --- INHALE (Expansion) ---
    await execute_phase("inhale", 100, BREATH_TIME)
    
    # --- HOLD IN (Open Pause) ---
    # Angle None means 'hold position'
    # Note: We send no command, just wait. The servo holds last pos.
    await execute_phase("hold_in", None, HOLD_TIME)

    # --- EXHALE (Contraction) ---
    await execute_phase("exhale", 0, BREATH_TIME)

    # --- HOLD OUT (Closed Pause) ---
    await execute_phase("hold_out", None, HOLD_TIME)
    print("") # Newline separator

async def run_test_set(condition_name: str, instructions: str):
    """Runs a set of 3 breaths under specific user conditions."""
    print(f"\n\033[36m{'='*60}\033[0m")
    print(f"\033[36m PHASE: {condition_name.upper()} \033[0m")
    print(f"\033[33m INSTRUCTION: {instructions} \033[0m")
    print(f"\033[36m{'='*60}\033[0m")
    
    input("Press [Enter] to start this set > ")
    print("Starting in 3...")
    await asyncio.sleep(1)
    print("2...")
    await asyncio.sleep(1)
    print("1...")
    await asyncio.sleep(1)
    
    # Set global condition for the collector
    current_phase.condition = condition_name
    
    for i in range(CYCLES_PER_TEST):
        await run_breath_cycle(i + 1)
        
    print("   Set complete.")

def analyze_results():
    """Calculates and prints the detailed comparison table."""
    print("\n\n")
    print(f"\033[32m{'='*70}\033[0m")
    print(f"\033[32m FINAL ANALYSIS (Average Current) \033[0m")
    print(f"\033[32m{'='*70}\033[0m")
    
    phases = ["inhale", "hold_in", "exhale", "hold_out"]
    
    # Header
    print(f"{'PHASE':<10} | {'RELAXED':<10} | {'TENSE':<10} | {'DELTA':<10} | {'CHANGE %':<10}")
    print("-" * 75)
    
    best_phase = None
    max_delta = -1

    for p in phases:
        # Fetch the list of averages from history
        relaxed_runs = history.get(f"relaxed_{p}", [])
        tense_runs = history.get(f"tense_{p}", [])
        
        # Average of the averages (Grand Average)
        avg_relaxed = sum(relaxed_runs) / len(relaxed_runs) if relaxed_runs else 0.0
        avg_tense = sum(tense_runs) / len(tense_runs) if tense_runs else 0.0
        
        delta = avg_tense - avg_relaxed
        
        # Calculate Percent Change
        if avg_relaxed > 0.001: # Avoid div/0
            pct_change = (delta / avg_relaxed) * 100
        else:
            pct_change = 0.0
            
        # Color code the delta
        delta_str = f"{delta:+.3f}"
        if abs(pct_change) > 15:
            delta_str = f"\033[1m{delta_str}\033[0m" # Bold significant changes
            
        print(f"{p.upper():<10} | {avg_relaxed:.3f} A    | {avg_tense:.3f} A    | {delta_str} A   | {pct_change:+.1f}%")
        
        # Track winner (absolute change magnitude)
        if abs(delta) > max_delta:
            max_delta = abs(delta)
            best_phase = p

    print("-" * 75)
    
    if best_phase:
        print(f"\n\033[1mCONCLUSION:\033[0m The \033[33m{best_phase.upper()}\033[0m phase showed the strongest response ({max_delta:.3f}A).")
        
        # Interpretation Hints
        if best_phase == "inhale" and history[f"tense_{best_phase}"][0] > history[f"relaxed_{best_phase}"][0]:
            print("  -> Tension INCREASED current. (Normal resistance behavior)")
        elif best_phase == "exhale" and history[f"tense_{best_phase}"][0] < history[f"relaxed_{best_phase}"][0]:
            print("  -> Tension DECREASED current. (Squeezing assists the motor)")
        elif "hold" in best_phase:
            print("  -> Static holding current changed most. Check for stalling vs 'resting' on hand.")

async def main():
    # Start the background listener
    listener = asyncio.create_task(monitor_current())
    
    try:
        print("\n\033[1m--- TENSION SENSOR DIAGNOSTIC ---\033[0m")
        print("Ensure 'lantern_sensors' is running in another terminal!")
        
        # 1. Relaxed Baseline
        await run_test_set("relaxed", "Hold the device GENTLY. Let it rest in your hand.")
        
        # 2. Tense Test
        await run_test_set("tense", "SQUEEZE the device firmly (simulate stress/anger).")
        
        # 3. Report
        analyze_results()
        
    finally:
        listener.cancel()
        # Reset servo to closed
        await mqtt_publish(SERVO_TOPIC, {"pos": 0, "t": 1000}, qos=1)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass