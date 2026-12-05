#!/usr/bin/env python
"""
analyze_peaks.py
----------------
High-speed peak detector. 
1. Measures the effective sampling rate (Hz) of the incoming data.
2. Captures the absolute PEAK current (inrush/stall) during movements.
3. visualizes the raw stream to find spikes hidden by averages.
"""

import asyncio
import time
import sys
from pathlib import Path
from collections import deque

# Setup path
sys.path.insert(0, str(Path.home() / "lantern/src"))
from lantern_common.mqtt import mqtt_publish, mqtt_subscribe

# Configuration
SERVO_TOPIC = "lantern/cmd/servo"
SENSOR_TOPIC = "lantern/sensor/current"
DURATION_MS = 3000  # 3 second movements

class PeakMonitor:
    def __init__(self):
        self.reset()
        
    def reset(self):
        self.peak = 0.0
        self.count = 0
        self.start_time = time.time()
        self.readings = []
        
    def add(self, amps):
        self.count += 1
        self.readings.append(amps)
        if amps > self.peak:
            self.peak = amps
            
    def get_hz(self):
        elapsed = time.time() - self.start_time
        if elapsed == 0: return 0
        return self.count / elapsed

monitor = PeakMonitor()

async def stream_data():
    """Captures every single message to find true peaks."""
    print(f"   [System] High-speed monitoring on {SENSOR_TOPIC}...")
    
    async for topic, msg in mqtt_subscribe(SENSOR_TOPIC):
        amps = abs(msg.get("a", 0.0))
        monitor.add(amps)
        
        # ASCII Visualization of the spike (logarithmic-ish scale for visibility)
        # 0.1A = *, 0.5A = *****, 1.0A = **********
        bars = "*" * int(amps * 20) 
        if amps > 1.0:
            print(f"\033[31m{amps:.3f}A {bars} (PEAK ALERT)\033[0m")
        elif amps > 0.5:
            print(f"\033[33m{amps:.3f}A {bars}\033[0m")
        # else:
        #    pass # Don't spam console for low values, we just track them

async def run_spike_test():
    """Runs a movement specifically designed to cause current spikes."""
    
    # 1. Warm up / Measure Idle
    print("\n\033[36m--- PHASE 1: IDLE / SAMPLING RATE CHECK ---\033[0m")
    monitor.reset()
    await asyncio.sleep(2)
    hz = monitor.get_hz()
    print(f"   [Result] Sampling Rate: \033[1m{hz:.1f} Hz\033[0m")
    if hz < 15:
        print("   \033[31m[WARNING] Sampling rate is low. Short peaks may be missed.\033[0m")
    
    # 2. Inrush Current Test (Dead Stop -> Fast Move)
    print("\n\033[36m--- PHASE 2: INRUSH TEST (Fast Open) ---\033[0m")
    monitor.reset()
    # Fast move: 0 to 100 in 500ms (High torque demand)
    print("   Cmd: Fast Open (500ms)...")
    await mqtt_publish(SERVO_TOPIC, {"pos": 100, "t": 500}, qos=1)
    await asyncio.sleep(1.0)
    
    print(f"   [Result] Peak during fast open: \033[1m{monitor.peak:.3f} A\033[0m")
    
    # 3. Stall/Load Test (Slow Squeeze)
    print("\n\033[36m--- PHASE 3: LOAD TEST (Slow Close) ---\033[0m")
    print("   \033[33mINSTRUCTION: Squeeze the device firmly now!\033[0m")
    await asyncio.sleep(1)
    monitor.reset()
    
    print("   Cmd: Slow Close (3000ms)...")
    await mqtt_publish(SERVO_TOPIC, {"pos": 0, "t": 3000}, qos=1)
    
    # Sample during the move
    for i in range(30):
        await asyncio.sleep(0.1)
        sys.stdout.write(f"\r   Live Peak: {monitor.peak:.3f} A")
        sys.stdout.flush()
    print("")
    
    print(f"   [Result] Peak during squeezed close: \033[1m{monitor.peak:.3f} A\033[0m")

async def main():
    listener = asyncio.create_task(stream_data())
    
    try:
        await run_spike_test()
    finally:
        listener.cancel()
        await mqtt_publish(SERVO_TOPIC, {"pos": 0, "t": 1000}, qos=1)

if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    